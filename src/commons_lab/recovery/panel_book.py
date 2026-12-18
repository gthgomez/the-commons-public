"""Interpret closed operator actions as evidence, allocation, and accounting events."""
from datetime import datetime
from hashlib import sha256

from . import kernel, panels as p
from .schema import PIN, digest, encode, parse, require, validate

COMMAND = "panel-action/1"
MAX_STEPS = 60
FIELDS = {
    "start": "spec", "propose": "author rank prediction rival reason", "reveal": "",
    "select": "method reason", "measure": "", "verify": "", "correct": "weights reason",
    "review": "reason reconsider", "restrict": "method reason", "dispute": "method reason",
    "pause": "reason", "resume": "reason", "close": "reason",
}


def _action(action):
    kind = action.get("action") if type(action) is dict else None
    require(type(kind) is str and kind in FIELDS, "Unknown research action.")
    expected = set(FIELDS[kind].split()) | {"action"}
    optional = {"reported"} if kind == "measure" else {"source_sha256"} if kind == "propose" else set()
    require(expected <= action.keys() <= expected | optional, "Unexpected or missing action fields.")
    for field in expected & {"author", "prediction", "rival", "reason"}:
        require(p.label(action[field], 500), "Give a short, nonempty explanation.")
    if "source_sha256" in action:
        source = action["source_sha256"]
        require(type(source) is str and PIN.fullmatch(source), "Invalid proposal digest.")
    if "method" in action:
        require(type(action["method"]) is str, "Choose a method.")
    if "reported" in action:
        require(type(action["reported"]) is int and abs(action["reported"]) <= 10**12,
                "Use an integer reported score.")
    if "reconsider" in action:
        require(type(action["reconsider"]) is bool, "Specify a review disposition.")
    return kind


class Book:
    """A reconstruction uses the operator actions alone, then checks every derived event."""

    def __init__(self):
        self.events = []
        self.steps = []
        self.proposals = []
        self.decisions = []
        self.dispositions = []
        self.measurements = {}
        self.selection = None
        self.revision = 0
        self.sealed = False
        self.state = None
        self.reopen = []

    def emit(self, kind, name, **terms):
        event = dict(kind=kind, id=name, **terms)
        validate(event)
        if kind == "start":
            self.state = kernel.State(event, tick=1)
        else:
            self.state.apply(event)
        self.events.append(event)
        return event

    def artifact(self, name, value, method, *, source="Operator", parent=None,
                 verified=False, authorized=True, ticket=None):
        text = encode(value).decode()
        return self.emit("artifact", name, source=source, scope=p.SCOPE, content=text,
                         sha256=sha256(text.encode()).hexdigest(), method=method, lineage=name,
                         parent=parent, verified=verified, authorized=authorized, origin_ticket=ticket)

    def claim(self, name, text, support):
        self.emit("claim", name, statement=text, scope=p.SCOPE, value=None, units="observation",
                  support=[support], rebuttal=[], citations=[], universal=False,
                  assumptions="Supplied samples use comparable rewards and equal stratum sizes.")

    def run(self, action, timestamp):
        kind = _action(action)
        index, first = len(self.steps), len(self.events)
        # The ordinary-action limit never strands work or prevents withdrawal.
        # These one-way transitions are bounded by the 8 methods and pending state.
        terminal = {"measure", "close", "verify", "resume", "review", "restrict", "dispute", "reveal"}
        require(kind in terminal or index + int(kind == "select") < MAX_STEPS,
                "Export this journal before opening a new investigation.")
        require(p.label(timestamp, 40) and datetime.fromisoformat(timestamp).tzinfo is not None,
                "Missing capture time.")
        require((kind == "start") == (index == 0), "Only the first action may start a study.")
        if kind == "start":
            self.spec = p.validate(action["spec"])
            n = self.spec["allowance"]
            self.emit("start", "root", objective=self.spec["objective"], scope=p.SCOPE, historical=[],
                      search=n, check=n, target=1)
        else:
            state = self.state
            require(kind in ("restrict", "dispute") or state.paused == (kind == "resume"),
                    "Resume the paused study before continuing.")
            if state.pending:
                require(kind in ("pause", "resume", "verify", "close", "restrict", "dispute"),
                        "Finish or close the pending measurement first.")
        record = dict(action=action, captured=timestamp)
        self.artifact(f"action-{index}", record, COMMAND)
        self.steps.append(record)
        if kind in ("pause", "resume"):
            self.emit(kind, f"{kind}-{index}", reason=action["reason"])
        elif kind in ("restrict", "dispute"):
            self._change(action)
        elif kind == "start":
            self._start()
        elif kind == "correct":
            self._correct(action)
        elif kind == "review":
            self._review(action)
        elif kind == "propose":
            self._propose(action)
        elif kind == "reveal":
            require(self.proposals and not self.sealed, "No sealed proposals to reveal.")
            self.sealed = True
        elif kind == "select":
            self._select(action)
        elif kind == "measure":
            self._measure(action)
        elif kind == "verify":
            self._verify()
        else:
            self._close(action)
        return self.events[first:]

    def _mix(self, weights, parent=None):
        self.revision += 1
        self.weights = weights
        self.mix = f"mix-{self.revision}"
        self.artifact(self.mix, weights, "stratum-weights/1", verified=True, parent=parent)
        self.claim("basis-"+self.mix, f"The active weights are {weights}.", [self.mix])

    def _start(self):
        self._mix(self.spec["weights"])
        self.methods = {f"m{i}": m for i, m in enumerate(self.spec["methods"])}
        self.initial = self.ranking(list(self.methods))
        for key, method in self.methods.items():
            name = p.sample_id(key)
            self.artifact(name, method, "supplied-panel/1", source=self.spec["source"],
                          verified=True, authorized=method["authorized"])
            label = method["label"]
            self.emit("opportunity", key, scope=p.SCOPE, question=f"Does {label} lead on this sample?",
                      prediction="The screening order persists.", rival="The ordering changes on validation.",
                      test="Measure both strata and check the sums with a second implementation.",
                      falsifier="A competing measured method has a larger weighted total.",
                      consequence="Update the best measured reward.", reason="Screen at original weights.",
                      needs=[name], blockers=[], cost=dict(search=1, check=1),
                      priority=len(self.methods)-self.initial.index(key), expires=1_000_000,
                      authorized=method["authorized"])

    def ranking(self, methods):
        return sorted(methods, key=lambda k: (-p.combine(self.methods[k]["screen"], self.weights), k))

    def _propose(self, action):
        ranking = action["rank"]
        require(not self.sealed and len(self.proposals) < 8, "Proposals have been closed.")
        require(type(ranking) is list and all(type(x) is str for x in ranking)
                and sorted(ranking) == self.state.eligible and ranking, "Rank every eligible method once.")
        require(all(old["author"].strip().casefold() != action["author"].strip().casefold() for old in self.proposals),
                "A proposal already exists for this investigator.")
        self.proposals.append(dict(action, revision=self.revision))

    def _rank_sum(self):
        """A descriptive comparison for revealed proposals on the same, intact initial slate."""
        if not self.sealed or self.decisions or len(self.proposals) < 2:
            return None
        eligible = self.state.eligible
        if any(p["revision"] != self.revision or sorted(p["rank"]) != eligible
               for p in self.proposals):
            return None
        return min(self.ranking(eligible),
                   key=lambda k: sum(p["rank"].index(k) for p in self.proposals))

    def _select(self, action):
        state, method = self.state, action["method"]
        require(not state.reviews and self.selection is None, "Resolve outstanding decisions first.")
        require(method in state.eligible, "The selected method is not eligible.")
        # Record only information visible just before the operator's choice.
        leader = self._rank_sum()
        ranking = self.ranking(state.eligible)
        self.sealed = True
        self.selection = method
        basis = "basis-"+self.mix
        # The portable kernel stores memberships in permanent opportunity order.
        # The decision view and retention comparison use the screen at this step.
        members = [k for k in self.initial if k != method and k in ranking]
        name = f"decision-{len(self.steps)}"
        self.emit("decision", name, basis=[basis], available=sorted(self.methods), eligible=state.eligible,
                  selected=method, cutoff=1, remaining=dict(state.remaining),
                  rule="priority-desc-id-asc/1", tie_seed=0, slate_sha256=digest(state.options),
                  trigger=action["reason"],
                  deferred=[dict(option=k, reason="capacity", blocked_by=[basis]) for k in members])
        self.decisions.append(dict(id=name, selected=method, basis=basis, weights=self.weights,
                                   ranking=ranking, reason=action["reason"], rank_sum=leader,
                                   deferred=[k for k in ranking if k in members],
                                   remaining=dict(state.remaining)))
        self.reopen = []

    def _measure(self, action):
        state, method = self.state, self.selection
        require(method in state.eligible and not state.reviews, "Select an eligible method first.")
        ticket = f"t-{len(self.steps)}"
        key = p.sample_id(method)
        self.emit("reserve", "reserve-"+ticket, ticket=ticket, option=method,
                  cost=state.options[method]["cost"], inputs=[key])
        raw = p.measurements(state.artifacts[key], method)
        self.artifact("draft-"+ticket, raw, "sum/1")
        self.draft = dict(method=method, ticket=ticket, result=raw,
                          reported=action.get("reported"), measured_at=self.revision)
        self.selection = None

    def _verify(self):
        state = self.state
        ticket = state.pending
        require(ticket and not state.attempts[ticket]["stale"], "No current measurement to verify.")
        method = self.draft["method"]
        original = self.draft["result"]
        sample = state.artifacts[p.sample_id(method)]
        reference, total = p.check(sample, method, self.weights)
        require(reference == original and p.combine(original["sums"], self.weights) == total,
                "The two calculations disagree. Keep this result on hold.")
        result = encode(original).decode()
        self.emit("settle", "settle-"+ticket, ticket=ticket, outcome="completed", result=result,
                  spent=state.attempts[ticket]["cost"])
        receipt = self.emit("verification", "receipt-"+ticket, ticket=ticket, verdict="pass",
                            method=p.CHECKER, implementation="SQLite SUM/1", data="same supplied panel",
                            model=None, answer_visible=False, subject_sha256=digest(result),
                            detail="SQLite recomputed both sums without the proposed answer.")
        evidence = self.artifact("sums-"+ticket, original, "qualified-sums/1", ticket=ticket, verified=True)
        anchor = "observation-"+ticket
        self.claim(anchor, f"Measured stratum sums for {method} are {original['sums']}.",
                   [evidence["id"], sample["id"]])
        stated = self.draft["reported"]
        self.measurements[method] = dict(
            method=method, anchor=anchor, ticket=ticket, receipt=receipt["id"],
            sums=original["sums"], reported=stated, measured_total=total, measured_at=self.revision,
            agrees=None if stated is None else stated == total)
        self._weight(method)

    def _weight(self, method):
        previous = self.measurements[method]
        if previous["anchor"] not in self.state.usable:
            return
        name = f"weighted-{method}-{self.revision}"
        amount = p.combine(previous["sums"], self.weights)
        if previous["measured_at"] != self.revision:
            reference, total = p.check(self.state.artifacts[p.sample_id(method)], method, self.weights)
            require(reference["sums"] == previous["sums"] and amount == total,
                    "The revised calculation does not agree with the independent check.")
        self.claim(name, f"Conditional weighted reward for {method} is {amount} at {self.weights}.",
                   [previous["anchor"], self.mix])
        previous.update(claim=name, total=amount, revision=self.revision)

    def _correct(self, action):
        require(not self.state.reviews, "Finish the current review before correcting the weights again.")
        old = self.mix
        p.weights(action["weights"])
        different = self.weights != action["weights"]
        if different:
            self._mix(action["weights"], old)
            self.selection = None
            self.sealed = True
        self.emit("change", f"correction-{len(self.steps)}", target=old,
                  reason=action["reason"], effect="withdraw" if different else "metadata",
                  replacement=self.mix if different else None)
        if different:
            for method in self.measurements:
                self._weight(method)

    def _change(self, action):
        key = action["method"]
        require(key in self.methods, "Unknown method.")
        target = p.sample_id(key)
        require(target not in self.state.revoked, "This source is already restricted.")
        effect = "revoke" if action["action"] == "restrict" else "challenge"
        require(effect == "revoke" or target not in self.state.challenges, "Already disputed.")
        self.emit("change", f"change-{len(self.steps)}", target=target, effect=effect,
                  reason=action["reason"], replacement=None)
        self.sealed = True
        self.selection = None

    def _close(self, action):
        ticket = self.state.pending
        require(ticket, "There is no open measurement.")
        self.emit("settle", "closed-"+ticket, ticket=ticket, outcome="inconclusive",
                  result=None, spent=dict(search=1, check=0))

    def reviews(self):
        return [dict(subject=name, change=change, disposition=action)
                for name, items in sorted(self.state.reviews.items())
                for change, action in sorted(items.items())]

    def _review(self, action):
        outstanding = self.reviews()
        require(outstanding, "There is nothing awaiting review.")
        options = set()
        for i, item in enumerate(outstanding):
            if item["disposition"] == "reconsider":
                if action["reconsider"]:
                    items = self.state.decisions[item["subject"]]["deferred"]
                    options.update(x["option"] for x in items)
                else:
                    item["disposition"] = "decline"
            event = self.emit("review", f"review-{len(self.steps)}-{i}", **item,
                              reason=f"See action-{len(self.steps)-1} for the review rationale.")
            self.dispositions.append(dict(event, reason=action["reason"]))
        self.reopen = self.ranking(options.intersection(self.state.eligible))

    def view(self, program, head):
        state = self.state
        eligible = self.ranking(state.eligible)
        active, suspended = [], []
        for measurement in self.measurements.values():
            if measurement["claim"] in state.usable:
                active.append(measurement)
            else:
                suspended.append(measurement["method"])
        active.sort(key=lambda item: (-item["total"], item["method"]))
        stale = bool(state.pending and state.attempts[state.pending]["stale"])
        history = []
        for n, step in enumerate(self.steps):
            command = step["action"]
            history.append(dict(step=n+1, captured=step["captured"], action=command["action"],
                                reason=command.get("reason") if command["action"] != "propose" else None,
                                method=command.get("method"), weights=command.get("weights")))
        deferred = self.decisions[0]["deferred"] if self.decisions else []
        retained = self.ranking(set(deferred[:3]) & set(eligible))
        options = [dict(id=k, label=v["label"], screen=v["screen"],
                        score=p.combine(v["screen"], self.weights), reason=state.reason(k),
                        disputed=p.sample_id(k) in state.challenges,
                        authorized=v["authorized"] and p.sample_id(k) not in state.revoked)
                   for k, v in self.methods.items()]
        return dict(id=program, head=head, objective=self.spec["objective"], source=self.spec["source"],
                    strata=self.spec["strata"], weights=self.weights, revision=self.revision,
                    allowance=self.spec["allowance"], remaining=state.remaining, status=state.status,
                    methods=options, proposals=self.proposals if self.sealed else [],
                    proposed=len(self.proposals), sealed=self.sealed, rank_sum=self._rank_sum(), decisions=self.decisions,
                    eligible=eligible, recommended=eligible[0] if eligible else None,
                    retained=retained[0] if retained else None, reconsidered=[k for k in self.reopen if k in eligible],
                    selected=self.selection, verified=active, suspended=suspended,
                    leader=active[0]["method"] if active else None, paused=state.paused,
                    reviews=self.reviews(), dispositions=self.dispositions,
                    pending=self.draft["method"] if state.pending else None,
                    draft=self.draft["result"]["sums"] if state.pending and not stale else None,
                    stale=stale, history=history, steps_left=max(0, MAX_STEPS-len(self.steps)),
                    provider_requests=0)
