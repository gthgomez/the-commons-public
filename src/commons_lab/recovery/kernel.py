"""Replay immutable local evidence. Policy selection never dispatches work."""
from __future__ import annotations

from dataclasses import dataclass, field
from graphlib import CycleError, TopologicalSorter

from . import proof
from .schema import UNITS, digest, parse, encode, require, validate


def _edges(claim):
    return {item for group in claim["support"] + claim["rebuttal"] for item in group}


@dataclass
class State:
    start: dict
    tick: int = 0
    artifacts: dict = field(default_factory=dict)
    claims: dict = field(default_factory=dict)
    options: dict = field(default_factory=dict)
    decisions: dict = field(default_factory=dict)
    changes: dict = field(default_factory=dict)
    reviews: dict = field(default_factory=dict)
    dispositions: list = field(default_factory=list)
    attempts: dict = field(default_factory=dict)
    verifications: dict = field(default_factory=dict)
    status: dict = field(default_factory=dict)
    supports: dict = field(default_factory=dict)
    usable: set = field(default_factory=set)
    restricted: set = field(default_factory=set)
    withdrawn: set = field(default_factory=set)
    revoked: set = field(default_factory=set)
    challenges: set = field(default_factory=set)
    remaining: dict = field(default_factory=dict)
    pending: str | None = None
    paused: bool = False

    def __post_init__(self):
        self.remaining = {unit: self.start[unit] for unit in UNITS}

    @property
    def blocked(self):
        return self.pending is not None or self.paused

    @property
    def achieved(self):
        return any(name in self.usable and claim["value"] is not None
                   and claim["value"] >= self.start["target"]
                   for name, claim in self.claims.items())

    def reason(self, name):
        option = self.options[name]
        if self.blocked:
            return "paused" if self.paused else "unsettled"
        if not option["authorized"] or name in self.revoked:
            return "unapproved"
        if option["scope"] != self.start["scope"]:
            return "out_of_scope"
        if name in self.withdrawn or name in self.challenges or option["expires"] < self.tick:
            return "inactive"
        if any(attempt["option"] == name for attempt in self.attempts.values()):
            return "attempted"
        if not self.usable.issuperset(option["needs"]):
            return "missing_support"
        if any(not self._cleared(c) for c in option["blockers"]):
            return "blocked"
        if any(self.remaining[u] < option["cost"][u] for u in UNITS):
            return "unaffordable"
        return "eligible"

    @property
    def eligible(self):
        return sorted(k for k in self.options if self.reason(k) == "eligible")

    def _cleared(self, name):
        return (self.status.get(name) in {"refuted", "unsupported"} and name not in self.restricted
                and self.claims[name]["scope"] == self.start["scope"])

    def _restrictions(self):
        """Deny equivalent or derived releases. Scientific status remains historical."""
        disabled = self.revoked | self.withdrawn | self.challenges
        held = {digest(v) for v in self.verifications.values() if v["verdict"] == "pass"
                and self.attempts[v["ticket"]]["option"] in disabled}
        private = {k for k, a in self.artifacts.items() if k in self.revoked or not a["authorized"]
                   or (a["origin_ticket"] and self.attempts[a["origin_ticket"]]["stale"])
                   or (a["method"] in proof.VERIFIERS and a["content"] in held)}
        while private:
            hashes = {self.artifacts[k]["sha256"] for k in private}
            roots = {self.artifacts[k]["lineage"] for k in private}
            others = {k for k, a in self.artifacts.items() if a["parent"] in private
                      or a["sha256"] in hashes or a["lineage"] in roots} - private
            if not others:
                break
            private.update(others)
        # A blocked action cannot be opened by reading a restricted refutation.
        while private:
            more = {k for k, c in self.claims.items() if _edges(c) & private} - private
            if not more:
                break
            private.update(more)
        return private

    def recompute(self):
        """Topological, alternative sufficient sets of jointly necessary premises."""
        self.usable.clear()
        self.supports.clear()
        self.status.clear()
        self.restricted = self._restrictions()
        nodes = self.artifacts | self.claims
        for name, item in self.artifacts.items():
            if (item["verified"] and item["authorized"] and item["scope"] == self.start["scope"]
                    and name not in self.withdrawn | self.restricted | self.challenges):
                self.usable.add(name)
        graph = TopologicalSorter({
            k: set() if k in self.withdrawn else _edges(v) & self.claims.keys()
            for k, v in self.claims.items()
        })
        try:
            graph.prepare()
        except CycleError:
            # Kahn's algorithm can still release all unaffected components.
            pass
        while graph.is_active():
            ready = graph.get_ready()
            for name in ready:
                item = self.claims[name]
                edges = _edges(item)
                if name in self.withdrawn:
                    self.status[name] = "unsupported"
                    continue
                if (name in self.challenges or not nodes.keys() >= edges
                        or any((dep in self.challenges and dep not in self.withdrawn)
                               or self.status.get(dep) == "review"
                               for dep in edges)):
                    self.status[name] = "review"
                    continue

                def complete(group):
                    return all(dep not in self.withdrawn and nodes[dep]["scope"] == item["scope"]
                               and (self.status.get(dep) == "supported"
                                    or self.artifacts.get(dep, {}).get("verified")) for dep in group)

                positive = [g for g in item["support"] if complete(g)]
                negative = any(complete(g) for g in item["rebuttal"])
                if negative:
                    self.status[name] = "refuted" if item["universal"] or not positive else "contested"
                elif positive:
                    self.status[name] = "supported"
                    live = [g for g in positive if self.usable.issuperset(g)]
                    if live and item["scope"] == self.start["scope"] and name not in self.revoked:
                        self.usable.add(name)
                        self.supports[name] = live
                else:
                    self.status[name] = "unsupported"
            graph.done(*ready)
        for name in self.claims.keys() - self.status.keys():
            self.status[name] = "review"

    def _scientific_snapshot(self):
        return {k: (v, self.supports.get(k, [])) for k, v in self.status.items()}

    def _oblige(self, subject, cause, action):
        self.reviews.setdefault(subject, {})[cause] = action

    def refresh(self, event):
        before = self._scientific_snapshot()
        prior = self.usable.copy()
        cleared = {k for k in self.status if self._cleared(k)}
        while True:
            self.recompute()
            after = self._scientific_snapshot()
            affected = {k for k in before if before[k] != after[k]}
            changed = affected | (prior ^ self.usable)
            changed |= cleared ^ {k for k in self.status if self._cleared(k)}
            if event["kind"] == "change" and event["effect"] != "metadata":
                changed.add(event["target"])
            added = False
            for attempt in self.attempts.values():
                option = self.options[attempt["option"]]
                relevant = attempt["inputs"] + option["blockers"] + [attempt["option"]]
                if not attempt["stale"] and changed.intersection(relevant):
                    # A result cannot regain authorization by a later status reversal.
                    attempt["stale"] = added = True
                    if attempt["outcome"] == "completed":
                        self._oblige(attempt["id"], event["id"], "hold")
            if not added:
                break
        for subject in affected:
            self._oblige(subject, event["id"], "retain" if subject in self.usable else "hold")
        for name, decision in self.decisions.items():
            links = {item for d in decision["deferred"] for item in d["blocked_by"]}
            links.update(decision["basis"])
            links.update(d["option"] for d in decision["deferred"])
            if changed & links or decision["selected"] in changed:
                self._oblige(name, event["id"], "reconsider")
        for option_id, option in self.options.items():
            if changed.intersection(option["blockers"] + option["needs"]):
                for name, decision in self.decisions.items():
                    if option_id in decision["available"]:
                        self._oblige(name, event["id"], "reconsider")

    def snapshot(self):
        return dict(status=dict(self.status), usable=sorted(self.usable), blocked=self.blocked,
                    remaining=dict(self.remaining), eligible=self.eligible)

    def _decision(self, row):
        require(row["rule"] == "priority-desc-id-asc/1", "unknown rule")
        require(row["cutoff"] == self.start["target"], "decision threshold mismatch")
        require(row["remaining"] == self.remaining, "decision budget mismatch")
        require(row["available"] == sorted(self.options), "incomplete slate")
        require(row["slate_sha256"] == digest(self.options), "changed slate")
        require(row["eligible"] == self.eligible, "incorrect eligibility")
        require(row["selected"] is None or row["selected"] in self.eligible
                or row["selected"] in self.usable & self.claims.keys(), "ineligible selection")
        if row["selected"] in self.claims:
            incumbent = self.claims[row["selected"]]["value"]
            require(incumbent is not None and incumbent >= row["cutoff"]
                    and row["selected"] in row["basis"], "insufficient incumbent")
        require(self.usable.issuperset(row["basis"]), "unsupported decision basis")
        deferred = [d["option"] for d in row["deferred"]]
        require(len(deferred) == len(set(deferred)) and set(deferred) <= self.options.keys()
                and row["selected"] not in deferred, "invalid deferrals")
        require(deferred == sorted(deferred, key=lambda k: (-self.options[k]["priority"], k)),
                "deferral order differs from rule")
        for d in row["deferred"]:
            if d["reason"] in {"incumbent", "capacity", "redundant"}:
                require(d["option"] in row["eligible"], "ineligible deferred option")
            require(self.usable.issuperset(d["blocked_by"]), "unsupported blocker")
        self.decisions[row["id"]] = row

    def _reserve(self, row):
        ticket, name = row["ticket"], row["option"]
        require(ticket not in self.attempts and name in self.options
                and self.reason(name) == "eligible", "ineligible reservation")
        option = self.options[name]
        require(option["cost"] == row["cost"], "reservation does not cover planned costs")
        require(set(option["needs"]) <= set(row["inputs"]) <= self.usable, "unusable inputs")
        self.attempts[ticket] = dict(row, stale=False, outcome="reserved")
        self.pending = ticket
        for unit in UNITS:
            self.remaining[unit] -= row["cost"][unit]

    def _settle(self, row):
        ticket = row["ticket"]
        require(self.pending == ticket, "no matching outstanding reservation")
        attempt = self.attempts[ticket]
        require(attempt["outcome"] != "unknown" or row["outcome"] != "unknown",
                "uncertain reservation already recorded")
        attempt.update(outcome=row["outcome"], spent=row["spent"], result=row["result"])
        if row["spent"] is None:
            return
        for unit in UNITS:
            refund = attempt["cost"][unit] - row["spent"][unit]
            require(refund >= 0, "spend exceeds reservation")
            self.remaining[unit] += refund
        self.pending = None
        if attempt["stale"]:
            self._oblige(attempt["id"], row["id"], "hold")

    def apply(self, event):
        kind, name = event["kind"], event["id"]
        if kind == "artifact":
            previous = event["parent"]
            require(previous is None or previous in self.artifacts, "missing parent artifact")
            origin = event["origin_ticket"]
            if origin is not None:
                require(origin in self.attempts and self.attempts[origin]["outcome"] == "completed",
                        "unbound source ticket")
                if event["verified"]:
                    require(any(v["ticket"] == origin and v["verdict"] == "pass"
                                for v in self.verifications.values()), "unverified source ticket")
            require(event["method"] != "terminal-position/1" or origin, "missing derivation")
            self.artifacts[name] = event
            self.refresh(event)
        elif kind == "claim":
            proof.validate_promotion(self, event)
            self.claims[name] = event
            self.refresh(event)
        elif kind == "opportunity":
            self.options[name] = event
        elif kind == "decision":
            self._decision(event)
        elif kind == "change":
            target, replacement = event["target"], event["replacement"]
            require(target in self.artifacts.keys() | self.claims.keys() | self.options.keys(),
                    "unknown correction target")
            require(event["effect"] != "revoke" or target not in self.claims,
                    "revoke access to a source or opportunity")
            if replacement:
                require(target in self.artifacts and replacement in self.artifacts
                        and self.artifacts[replacement]["parent"] == target,
                        "replacement must be a linked artifact")
            if event["effect"] != "metadata":
                {"withdraw": self.withdrawn, "revoke": self.revoked,
                 "challenge": self.challenges}[event["effect"]].add(target)
            self.changes[name] = event
            self.refresh(event)
        elif kind == "review":
            subject, origin = event["subject"], event["change"]
            action = self.reviews.get(subject, {}).get(origin)
            require(action and (event["disposition"] == action or
                                (action == "reconsider" and event["disposition"] == "decline")),
                    "no matching review obligation")
            self.dispositions.append(event)
            del self.reviews[subject][origin]
            if not self.reviews[subject]:
                del self.reviews[subject]
        elif kind == "reserve":
            self._reserve(event)
        elif kind == "settle":
            self._settle(event)
        elif kind == "verification":
            attempt = self.attempts.get(event["ticket"])
            require(attempt and attempt["outcome"] == "completed"
                    and digest(attempt["result"]) == event["subject_sha256"], "unbound check")
            require(not attempt["stale"] or event["verdict"] != "pass", "stale result")
            require(all(v["ticket"] != event["ticket"] for v in self.verifications.values()),
                    "duplicate verdict")
            require(attempt["spent"]["check"] >= 1, "unpaid check")
            if event["verdict"] == "pass":
                proof.certificate(self, attempt, event)
            self.verifications[name] = event
        elif kind in {"pause", "resume"}:
            require(self.paused == (kind == "resume"), "redundant pause or resume")
            self.paused = not self.paused
        else:
            raise ValueError("cannot restart an existing history")
        self.tick += 1


def project(records):
    """Exact duplicate IDs have one effect. A conflicting retry is a hard error."""
    require(isinstance(records, list) and records, "empty program")
    seen = {}
    state = None
    for row in records:
        validate(row)
        name = row["id"]
        if name in seen:
            require(seen[name] == row, "conflicting event identity")
            continue
        seen[name] = parse(encode(row))
        if state is None:
            require(row["kind"] == "start", "first event must start a program")
            state = State(seen[name], tick=1)
        else:
            state.apply(seen[name])
    return state
