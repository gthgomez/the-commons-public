"""Project state and dispatch fences on the existing external-worker study ledger."""

from __future__ import annotations

from contextlib import contextmanager
import json
from uuid import uuid4

from .accounting import summarize

from .qualification import (
    EXPLORATORY_POLICY_SCHEMA, parse_policy, policy_sha256, policy_sources,
)
from .research_sources import parse_sources, validate_source_record
from .study import StudyStore, _hash, _id, _now, _parse_plan


SCHEMA = """
CREATE TABLE IF NOT EXISTS research_project (
    singleton INTEGER PRIMARY KEY CHECK (singleton=1),
    charter BLOB NOT NULL, digest TEXT NOT NULL, policy_digest TEXT NOT NULL,
    state TEXT NOT NULL, reason TEXT
);
CREATE TABLE IF NOT EXISTS research_assignments (
    seq INTEGER PRIMARY KEY, id TEXT NOT NULL UNIQUE, spec TEXT NOT NULL,
    decision TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS research_sources (
    id TEXT PRIMARY KEY, record TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS research_execution (
    ticket TEXT PRIMARY KEY REFERENCES attempts(ticket), phase TEXT NOT NULL,
    prompt TEXT NOT NULL, prompt_sha256 TEXT NOT NULL, thread_id TEXT, turn_id TEXT,
    admission TEXT NOT NULL, outcome TEXT, retry_at REAL
);
CREATE TABLE IF NOT EXISTS research_qualification (
    round INTEGER PRIMARY KEY, report_ticket TEXT NOT NULL REFERENCES attempts(ticket),
    review_ticket TEXT NOT NULL REFERENCES attempts(ticket), result TEXT NOT NULL
);
"""


_RETRIEVAL = """
CREATE TABLE IF NOT EXISTS research_retrieval (
    action_id TEXT PRIMARY KEY, source TEXT NOT NULL, descriptor_sha256 TEXT NOT NULL,
    url TEXT NOT NULL, ordinal INTEGER NOT NULL, started_at TEXT NOT NULL, finished_at TEXT,
    result TEXT, content TEXT, UNIQUE(source,ordinal)
)"""


def project_usage(report, planning=None):
    """Account for reservations and retrieval operations across a full investigation."""
    if planning is None:
        planning = report.get("charter", {}).get("planning", [])
    names = {a["ticket"]: a["assignment"] for a in report["study"]["attempts"]}
    turns = [{"action_id": row["ticket"], "stage": names[row["ticket"]].split("-")[0],
              "charge": 1, "usage": (row["outcome"] or {}).get("usage"), "outcome": row["phase"]}
             for row in report["execution"]]
    usage = summarize([*planning, *turns])
    requests = report.get("retrieval")
    if requests is None:
        requests = [a for source in report["sources"].values() for a in source.get("attempts", [])
                    if a.get("status") != "retry_deferred"]
    usage["source_requests"] = {
        "attempts": len(requests),
        "unresolved": sum(a.get("status") == "unknown" for a in requests),
        "provenance": "journal" if "retrieval" in report else "completed source records only",
    }
    return usage


def dump(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, allow_nan=False, separators=(",", ":"))


def parse_charter(data):
    charter = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_object,
                         parse_constant=_invalid_constant)
    if not isinstance(charter, dict) or charter.get("schema") != "commons-project/1" or not _id(charter.get("id")):
        raise ValueError("invalid project charter identity")
    if not isinstance(charter.get("charter"), str) or not 1 <= len(charter["charter"].strip()) <= 12_000:
        raise ValueError("project requires a research charter up to 12,000 characters")
    if "supplied_material" in charter:
        from .gui.intake import material_manifest
        if material_manifest(charter["supplied_material"]) != charter["supplied_material"]:
            raise ValueError("supplied material does not match its frozen manifest")
    if charter.get("memory", "verified") not in ("verified", "none"):
        raise ValueError("unsupported memory policy")
    if "continuation" in charter and charter["continuation"] != "discriminating-test/1":
        raise ValueError("unsupported continuation policy")
    if charter.get("strategy", "fixed-solo") not in ("adaptive", "fixed-solo"):
        raise ValueError("unsupported project strategy")
    profile = charter.get("profile", "verified")
    if profile not in ("verified", "exploratory"):
        raise ValueError("unsupported project profile")
    mode = charter.get("mode", "live")
    if mode not in ("live", "demo"):
        raise ValueError("unsupported project mode")
    for field, limit in (("title", 200), ("question", 4000), ("parent", 128)):
        if field in charter and (not isinstance(charter[field], str)
                                 or not 1 <= len(charter[field].strip()) <= limit):
            raise ValueError(f"invalid project {field}")
    settings = charter.get("workers")
    if not isinstance(settings, dict) or set(settings) != {"investigator", "reviewer"}:
        raise ValueError("register investigator and reviewer model settings")
    for row in settings.values():
        if not isinstance(row, dict) or set(row) != {"model", "effort"} or not all(map(_id, row.values())):
            raise ValueError("invalid model or reasoning effort")
    limits = charter.get("allowance")
    if not isinstance(limits, dict) or set(limits) != {"turns", "rounds", "attempts_per_assignment"}:
        raise ValueError("allowance must declare turns, rounds, and attempts_per_assignment")
    for key, minimum, maximum in (("turns", 3, 50), ("rounds", 1, 12), ("attempts_per_assignment", 1, 4)):
        if type(limits[key]) is not int or not minimum <= limits[key] <= maximum:
            raise ValueError(f"allowance {key} must be between {minimum} and {maximum}")
    sources = parse_sources(charter.get("sources"))
    policy = parse_policy(charter.get("qualification"))
    if profile == "exploratory" and policy.get("schema") != EXPLORATORY_POLICY_SCHEMA:
        raise ValueError("an exploratory project requires the exploratory qualification profile")
    if profile == "verified" and not policy.get("claims"):
        raise ValueError("a verified project requires at least one registered claim")
    if not policy_sources(policy) <= {source["id"] for source in sources}:
        raise ValueError("qualification policy references an unregistered source")
    return {**charter, "sources": sources, "qualification": policy}


def _unique_object(pairs):
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("duplicate JSON keys in research charter")
    return value


def _invalid_constant(_value):
    raise ValueError("research charter contains a non-JSON constant")


def assignment(charter, name, stage, instructions, *, requires=(), reveal=()):
    role = "reviewer" if stage == "review" else "investigator"
    return {
        "id": name, "task": stage, "treatment": charter.get("strategy", "fixed-solo"),
        **charter["workers"][role], "instructions": instructions, "requires": list(requires),
        "reveal": list(reveal), "response_contract": "json-object",
        "max_attempts": charter["allowance"]["attempts_per_assignment"],
    }


def agenda_assignment(charter):
    return assignment(charter, "agenda", "agenda",
                      "Develop a testable research agenda from the charter and frozen materials.")


def round_assignments(charter, number, question, prior):
    investigation, review = (f"investigate-{number}", f"review-{number}")
    return [
        assignment(charter, investigation, "investigate", question, requires=[prior],
                   reveal=["agenda"] if number == 1 else []),
        assignment(charter, review, "review", "Independently assess the investigation against the frozen policy.",
                   requires=[investigation], reveal=[investigation]),
    ]


class ProjectStore(StudyStore):
    def __init__(self, path, *, initialize=False, read_only=False):
        super().__init__(path, initialize=initialize, read_only=read_only)
        if initialize:
            try:
                self.db.executescript(SCHEMA)
            except BaseException:
                self.close()
                raise

    @contextmanager
    def _write(self):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            yield

    def initialize(self, data, initial):
        charter = parse_charter(data)
        plan = dump({"schema": "commons-study-plan/1", "id": charter["id"], "assignments": [initial]}).encode()
        _parse_plan(plan)
        digest = _hash(data)
        with self._write():
            existing = self.db.execute("SELECT digest FROM research_project").fetchone()
            if existing and existing["digest"] != digest:
                raise ValueError("database already contains a different research charter")
            if not existing:
                if self.db.execute("SELECT 1 FROM study").fetchone():
                    raise ValueError("use a different database from the existing study")
                self._register(plan)
                self.db.execute("INSERT INTO research_project VALUES (1, ?, ?, ?, 'ready', NULL)",
                                (data, digest, policy_sha256(charter["qualification"])))
                self._event("project_registered")
        return digest

    def project(self):
        row = self.db.execute("SELECT * FROM research_project").fetchone()
        if not row or _hash(row["charter"]) != row["digest"]:
            raise ValueError("missing or damaged research charter")
        charter = parse_charter(row["charter"])
        if policy_sha256(charter["qualification"]) != row["policy_digest"]:
            raise ValueError("qualification policy differs from registration")
        return row, charter

    def change_state(self, state, reason=None):
        row, _ = self.project()
        if (row["state"], row["reason"]) != (state, reason):
            self.db.execute("UPDATE research_project SET state=?, reason=?", (state, reason))
            self._event("project_" + state)

    def control(self, action, reason):
        with self._write():
            project, _ = self.project()
            if project["state"] in {"stopped", "completed", "exhausted"}:
                raise ValueError("project is closed")
            self.change_state(action, reason)

    def sources(self):
        _, charter = self.project()
        descriptors = {row["id"]: row for row in charter["sources"]}
        sources = {}
        for row in self.db.execute("SELECT * FROM research_sources ORDER BY id"):
            if row["id"] not in descriptors:
                raise ValueError("unregistered captured source")
            record = json.loads(row["record"])
            validate_source_record(descriptors[row["id"]], record)
            sources[row["id"]] = record
        return sources

    def retrieve(self, descriptor, url, ordinal, fetch):
        """Fence every approved URL and retry. A lost result remains unavailable."""
        source = descriptor["id"]
        digest = _hash(dump(descriptor).encode())
        with self._write():
            project, charter = self.project()
            if (descriptor not in charter["sources"] or "text" in descriptor
                    or url not in descriptor["urls"] or not 0 <= ordinal < 2 * len(descriptor["urls"])):
                raise ValueError("unregistered source request")
            if project["state"] != "ready":
                return {"url": url, "status": "paused", "sha256": None}, None
            self.db.execute(_RETRIEVAL)
            prior = self.db.execute("SELECT * FROM research_retrieval WHERE source=? AND ordinal=?",
                                    (source, ordinal)).fetchone()
            if prior:
                if prior["descriptor_sha256"] != digest or prior["url"] != url:
                    raise ValueError("source request differs from its registration")
                if prior["result"] is None:
                    return {"action_id": prior["action_id"], "url": url,
                            "status": "unknown", "sha256": None}, None
                return json.loads(prior["result"]), prior["content"]
            if self.db.execute("SELECT count(*) FROM research_retrieval WHERE source=? AND url=?",
                               (source, url)).fetchone()[0] >= 2:
                raise ValueError("source request allowance exhausted")
            aid = uuid4().hex
            self.db.execute("INSERT INTO research_retrieval VALUES (?,?,?,?,?,?,NULL,NULL,NULL)",
                            (aid, source, digest, url, ordinal, _now()))
        attempt, content = fetch(url, descriptor["sha256"])
        attempt = {**attempt, "action_id": aid}
        with self._write():
            changed = self.db.execute(
                """UPDATE research_retrieval SET finished_at=?, result=?, content=?
                   WHERE action_id=? AND result IS NULL""", (_now(), dump(attempt), content, aid)).rowcount
            if changed != 1:
                raise ValueError("missing or settled source action")
        return attempt, content

    def _retrieval(self):
        if not self.db.execute("SELECT 1 FROM sqlite_schema WHERE name='research_retrieval'").fetchone():
            return None
        rows = []
        for row in self.db.execute("SELECT * FROM research_retrieval ORDER BY rowid"):
            result = json.loads(row["result"]) if row["result"] else {"status": "unknown"}
            rows.append({**{k: row[k] for k in row.keys() if k not in {"content", "result"}}, **result})
        return rows

    def record_source(self, source_id, record):
        with self._write():
            _, charter = self.project()
            descriptor = next((item for item in charter["sources"] if item["id"] == source_id), None)
            if descriptor is None:
                raise ValueError("unregistered captured source")
            validate_source_record(descriptor, record)
            self.db.execute("INSERT INTO research_sources VALUES (?, ?)", (source_id, dump(record)))
            self._event("source_recorded", source_id)

    def decisions(self):
        return [{"assignment": json.loads(row["spec"]), "decision": json.loads(row["decision"])}
                for row in self.db.execute("SELECT * FROM research_assignments ORDER BY seq")]

    def _plan(self):
        record, plan = super()._plan()
        _, charter = self.project()
        # Study plan and charter have separate hashes. Only the charter grants
        # provider routes, allowance and the release of peer material.
        if plan["id"] != charter["id"] or plan["assignments"] != [agenda_assignment(charter)]:
            raise ValueError("Project agenda differs from the registered charter")
        decisions = self.decisions()
        if len(decisions) % 2 or len(decisions) > 2 * charter["allowance"]["rounds"]:
            raise ValueError("Project assignments exceed the registered round allowance")
        for i in range(0, len(decisions), 2):
            number = i // 2 + 1
            first, second = decisions[i:i+2]
            decision = first["decision"]
            if not isinstance(decision, dict) or not isinstance(first["assignment"], dict):
                raise ValueError("Malformed project scheduling decision")
            fallback = decision.get("strategy") == "independent_fallback"
            prior = "agenda"
            if number > 1 and not fallback:
                # A previously uncertain branch can settle after a fallback,
                # so a follow-up may require any earlier review.
                dependencies = first["assignment"].get("requires")
                if dependencies not in ([f"review-{n}"] for n in range(1, number)):
                    raise ValueError("Project dependency differs from the registered charter")
                prior = dependencies[0]
            # A follow-up question is research material. Rebuild all control
            # fields rather than taking them from the imported assignment.
            question = first["assignment"].get("instructions")
            pair = round_assignments(charter, number, question, prior)
            if decision != second["decision"] or pair != [first["assignment"], second["assignment"]]:
                raise ValueError("Project assignments differ from the registered charter")
            plan["assignments"].extend(pair)
        return record, _parse_plan(dump(plan).encode()) if decisions else plan

    def _export(self):
        # In the legacy export contract plan_original and plan must represent the same bytes.
        export = super()._export()
        export["plan"] = json.loads(export["plan_original"])
        return export

    def schedule(self, specs, decision, *, qualification=None):
        with self._write():
            if self.project()[0]["state"] != "ready":
                return
            _, plan = self._plan()
            _parse_plan(dump({**plan, "assignments": plan["assignments"] + specs}).encode())
            if qualification:
                number, report, review, result = qualification
                self.db.execute("INSERT INTO research_qualification VALUES (?, ?, ?, ?)",
                                (number, report["ticket"], review["ticket"], dump(result)))
                self._event("qualification_recorded", report["assignment"], review["ticket"])
            for row in specs:
                self.db.execute("INSERT INTO research_assignments(id,spec,decision) VALUES (?, ?, ?)",
                                (row["id"], dump(row), dump(decision)))
                self._event("assignment_scheduled", row["id"])

    def qualified_rounds(self):
        return [{"round": row["round"], "report_ticket": row["report_ticket"],
                 "review_ticket": row["review_ticket"], "result": json.loads(row["result"])}
                for row in self.db.execute("SELECT * FROM research_qualification ORDER BY round")]

    def accepted(self, name):
        row = self._active(name)
        if row and row["state"] == "accepted":
            if _hash(row["output"]) != row["output_digest"]:
                raise ValueError("damaged worker output")
            return row
        return None

    def latest_execution(self, name):
        return self.db.execute(
            """SELECT execution.*, attempt.state AS ledger_state FROM research_execution execution
            JOIN attempts attempt USING (ticket) WHERE attempt.assignment=? ORDER BY attempt.rowid DESC LIMIT 1""",
            (name,),
        ).fetchone()

    def reserve(self, name, prompt, admission):
        with self._write():
            row, charter = self.project()
            if row["state"] != "ready":
                return None
            if self.count_attempts() >= charter["allowance"]["turns"]:
                raise ValueError("project turn allowance exhausted")
            if self._active(name):
                raise ValueError("assignment is already reserved or accepted")
            _, assignment = self._assignment(name)
            if any(admission.get(key, assignment[key]) != assignment[key] for key in ("model", "effort")):
                raise ValueError("admission does not match the assigned worker")
            prior = self.latest_execution(name)
            admission = {**admission, "grant": {
                "schema": "commons-project-grant/1", "purpose": assignment["task"],
                "model": assignment["model"], "effort": assignment["effort"], "tools": [],
                "charter_sha256": row["digest"], "policy_sha256": row["policy_digest"],
                "allowance": charter["allowance"], "retry_of": prior["ticket"] if prior else None,
            }}
            ticket = self._dispatch(name)["ticket"]
            self.db.execute(
                """INSERT INTO research_execution(ticket,phase,prompt,prompt_sha256,admission)
                   VALUES (?, 'reserved', ?, ?, ?)""", (ticket, prompt, _hash(prompt.encode()), dump(admission)),
            )
            return ticket

    def count_attempts(self, name=None):
        if name is not None:
            return self.db.execute("SELECT count(*) FROM attempts WHERE assignment=?", (name,)).fetchone()[0]
        return self.db.execute("SELECT count(*) FROM attempts").fetchone()[0]

    def _pending(self, name, ticket, phases):
        row = self.latest_execution(name)
        if (not row or row["ticket"] != ticket or row["ledger_state"] != "issued"
                or row["phase"] not in phases):
            raise ValueError("missing, superseded or already settled execution")
        if _hash(row["prompt"].encode()) != row["prompt_sha256"]:
            raise ValueError("damaged recorded prompt")
        return row

    def bind_thread(self, name, ticket, thread_id):
        if not _id(thread_id):
            raise ValueError("invalid provider thread identity")
        with self._write():
            self._pending(name, ticket, {"reserved", "thread_created"})
            self.db.execute("UPDATE research_execution SET phase='thread_created',thread_id=? WHERE ticket=?",
                            (thread_id, ticket))
            self._event("thread_created", name, ticket)

    def fence(self, name, ticket, *, thread_id=None):
        with self._write():
            if self.project()[0]["state"] != "ready":
                return False
            current = self._pending(name, ticket, {"thread_created"})
            if thread_id is not None and current["thread_id"] != thread_id:
                raise ValueError("provider thread changed before dispatch")
            changed = self.db.execute(
                "UPDATE research_execution SET phase='start_fenced' WHERE ticket=? AND phase='thread_created'",
                (ticket,),
            ).rowcount
            if changed != 1:
                raise ValueError("turn start is already fenced")
            self._event("turn_start_fenced", name, ticket)
            return True

    def mark_running(self, name, ticket, turn_id):
        if not _id(turn_id):
            raise ValueError("invalid provider turn identity")
        with self._write():
            self._pending(name, ticket, {"start_fenced"})
            self.db.execute("UPDATE research_execution SET phase='running',turn_id=? WHERE ticket=?",
                            (turn_id, ticket))
            self._event("turn_running", name, ticket)

    def mark_unknown(self, name, ticket, reason):
        with self._write():
            current = self._pending(name, ticket, {"start_fenced", "running", "unknown"})
            if current["phase"] == "unknown":
                return
            self.db.execute("UPDATE research_execution SET phase='unknown',outcome=? WHERE ticket=?",
                            (dump({"reason": reason}), ticket))
            self._event("unknown_outcome", name, ticket)

    def finish(self, name, ticket, phase, outcome, *, retry_at=None):
        with self._write():
            current = self._pending(name, ticket, {"start_fenced", "running", "unknown"})
            if (current["thread_id"] != outcome.get("thread_id")
                    or current["turn_id"] and current["turn_id"] != outcome.get("turn_id")):
                raise ValueError("outcome does not match the assigned execution")
            if phase == "accepted":
                self._submit(name, ticket, outcome["thread_id"], outcome["output"].encode(),
                             outcome["usage"] or {})
            else:
                reason = {
                    "retryable_failure": "worker_failed", "permanent_failure": "worker_failed",
                    "capture_failed": "capture_failed", "cancelled": "cancelled",
                }[phase]
                self._fail(name, ticket, reason)
            self.db.execute(
                """UPDATE research_execution SET phase=?,outcome=?,retry_at=?,turn_id=coalesce(?,turn_id)
                   WHERE ticket=?""", (phase, dump(outcome), retry_at, outcome.get("turn_id"), ticket),
            )

    def export(self):
        with self.db:
            self.db.execute("BEGIN")
            row, charter = self.project()
            execution = []
            for raw in self.db.execute("SELECT * FROM research_execution ORDER BY rowid"):
                item = dict(raw)
                if _hash(item["prompt"].encode()) != item["prompt_sha256"]:
                    raise ValueError("damaged recorded prompt")
                item["admission"] = json.loads(item["admission"])
                item["outcome"] = json.loads(item["outcome"]) if item["outcome"] else None
                execution.append(item)
            retrieval = self._retrieval()
            return {
                **({"retrieval": retrieval} if retrieval is not None else {}),
                "schema": "commons-project-export/1", "charter": charter, "charter_original": row["charter"].decode(),
                "charter_sha256": row["digest"], "policy_sha256": row["policy_digest"],
                "state": row["state"], "reason": row["reason"], "study": self._export(),
                "decisions": self.decisions(), "sources": self.sources(), "execution": execution,
                "qualification": self.qualified_rounds(),
            }
