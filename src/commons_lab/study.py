"""Durable assignments for explicitly authorized external research workers."""

from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import sys
from uuid import uuid4

from .accounting import summarize

MAX_RECORD_BYTES = 131_072
IDENTIFIER = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.:/-]{0,127}")
FAILURES = {"worker_failed", "capture_failed", "cancelled", "unknown_outcome"}
TELEMETRY = {"input_tokens", "output_tokens", "reasoning_tokens", "inference_ms", "tool_calls", "cost_usd"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS study (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    plan BLOB NOT NULL, digest TEXT NOT NULL, registered_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS attempts (
    ticket TEXT PRIMARY KEY, assignment TEXT NOT NULL, started_at TEXT NOT NULL,
    finished_at TEXT, state TEXT NOT NULL CHECK (state IN ('issued', 'accepted', 'failed')),
    worker TEXT, output BLOB, output_digest TEXT, failure TEXT, telemetry TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS active_assignment ON attempts(assignment)
    WHERE state IN ('issued', 'accepted');
CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY, action TEXT NOT NULL, assignment TEXT, ticket TEXT, at TEXT NOT NULL
);
"""


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _hash(data):
    return hashlib.sha256(data).hexdigest()


def _id(value):
    return isinstance(value, str) and IDENTIFIER.fullmatch(value) is not None


def _read(path, limit=MAX_RECORD_BYTES):
    with Path(path).open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError("record exceeds byte limit")
    return data


def _parse_plan(data):
    plan = json.loads(data.decode("utf-8"))
    if not isinstance(plan, dict) or plan.get("schema") != "commons-study-plan/1" or not _id(plan.get("id")):
        raise ValueError("invalid study plan identity")
    if not isinstance(plan.get("assignments"), list) or not plan["assignments"]:
        raise ValueError("study plan needs assignments")
    seen = set()
    for row in plan["assignments"]:
        if not isinstance(row, dict) or not all(
            _id(row.get(field)) for field in ("id", "task", "treatment", "model", "effort")
        ):
            raise ValueError("invalid assignment identity")
        assignment = row["id"]
        if assignment in seen or not isinstance(row.get("instructions"), str) or not row["instructions"].strip():
            raise ValueError("duplicate assignment or empty instructions")
        required = row.get("requires", [])
        revealed = row.get("reveal", [])
        if not all(isinstance(group, list) and all(_id(item) for item in group) and len(set(group)) == len(group)
                   for group in (required, revealed)) or not set(revealed) <= set(required) <= seen:
            raise ValueError("dependencies must precede assignments and include every revealed record")
        if row.get("reuse_from") is not None and row["reuse_from"] not in required:
            raise ValueError("context reuse requires a committed source assignment")
        if row.get("response_contract", "text") not in ("text", "json-object"):
            raise ValueError("unknown assignment response contract")
        limit = row.get("max_attempts", 1)
        if type(limit) is not int or not 1 <= limit <= 20:
            raise ValueError("invalid attempt limit")
        seen.add(assignment)
    return plan


def _parse_telemetry(value):
    if not isinstance(value, dict) or value.keys() - TELEMETRY:
        raise ValueError("unrecognized telemetry fields")
    for name, amount in value.items():
        expected = (int, float) if name == "cost_usd" else (int,)
        if amount is not None and (type(amount) not in expected or not 0 <= amount <= 2**63 - 1):
            raise ValueError("invalid telemetry value")
    return json.dumps(value, sort_keys=True)


def summarize_usage(attempts):
    """Roll up *all* attempts. A partial observed subtotal is never a total."""
    entries, elapsed = [], []
    for row in attempts:
        values = row["telemetry"] if row.get("telemetry") is not None else {}
        _parse_telemetry(values)
        # An issued slot has no terminal result yet. A manual operator can
        # close an attempt as unknown, but that closure cannot resolve its cost.
        outcome = ("unknown" if row.get("state") == "issued"
                   or row.get("failure") == "unknown_outcome" else row.get("state"))
        entries.append({"action_id": row.get("ticket"), "stage": row.get("assignment", "historical"),
                        "charge": 1, "usage": values, "outcome": outcome})
        elapsed.append(values.get("inference_ms"))
    total = summarize(entries)["total"]
    for mapping in (total, total["known"], total["missing"]):
        mapping["cost_usd"] = mapping.pop("cost")
    measured = [x for x in elapsed if x is not None]
    total["known"]["inference_ms"] = sum(measured) if measured else None
    total["missing"]["inference_ms"] = elapsed.count(None)
    total["inference_ms"] = sum(measured) if len(measured) == len(elapsed) else None
    return total


class StudyStore:
    def __init__(self, path, *, initialize=False, read_only=False):
        self.path = Path(path).resolve()
        if initialize:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        elif not self.path.is_file():
            raise ValueError("study database does not exist")
        mode = "rwc" if initialize else "ro" if read_only else "rw"
        self.db = sqlite3.connect(f"{self.path.as_uri()}?mode={mode}", uri=True, timeout=5)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("PRAGMA trusted_schema=OFF")
        if initialize:
            try:
                if self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='rounds'").fetchone():
                    raise ValueError("use a different database from the collective cycle")
                self.db.executescript(SCHEMA)
            except BaseException:
                self.db.close()
                raise

    def close(self):
        self.db.close()

    def _event(self, action, assignment=None, ticket=None):
        self.db.execute("INSERT INTO events(action, assignment, ticket, at) VALUES (?, ?, ?, ?)",
                        (action, assignment, ticket, _now()))

    def register(self, data):
        _parse_plan(data)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            digest = self._register(data)
        return {"plan_sha256": digest}

    def _register(self, data):
        digest = _hash(data)
        present = self.db.execute("SELECT digest FROM study").fetchone()
        if present and present["digest"] != digest:
            raise ValueError("database already contains a different study plan")
        if not present:
            self.db.execute("INSERT INTO study VALUES (1, ?, ?, ?)", (data, digest, _now()))
            self._event("registered")
        return digest

    def _plan(self):
        row = self.db.execute("SELECT * FROM study").fetchone()
        if not row or _hash(row["plan"]) != row["digest"]:
            raise ValueError("missing or damaged study plan")
        return row, _parse_plan(row["plan"])

    def _assignment(self, name):
        record, plan = self._plan()
        for row in plan["assignments"]:
            if row["id"] == name:
                return record["digest"], row
        raise ValueError("unknown assignment")

    def _active(self, name):
        return self.db.execute(
            "SELECT * FROM attempts WHERE assignment = ? AND state IN ('issued', 'accepted')", (name,)
        ).fetchone()

    def dispatch(self, name):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            return self._dispatch(name)

    def _dispatch(self, name):
        digest, row = self._assignment(name)
        active = self._active(name)
        if active and active["state"] == "accepted":
            return {"assignment": name, "state": "accepted", "ticket": active["ticket"]}
        committed = {}
        for prior in row.get("requires", []):
            record = self._active(prior)
            if not record or record["state"] != "accepted":
                raise ValueError("assignment blocked by an uncommitted dependency")
            if _hash(record["output"]) != record["output_digest"]:
                raise ValueError("damaged worker output")
            committed[prior] = record
        if not active:
            attempted = self.db.execute("SELECT COUNT(*) FROM attempts WHERE assignment = ?", (name,)).fetchone()[0]
            if attempted >= row.get("max_attempts", 1):
                raise ValueError("assignment attempt allowance exhausted")
            ticket = uuid4().hex
            self.db.execute(
                "INSERT INTO attempts(ticket, assignment, started_at, state) VALUES (?, ?, ?, 'issued')",
                (ticket, name, _now()),
            )
            self._event("issued", name, ticket)
        else:
            ticket = active["ticket"]
        return {
            "schema": "commons-worker-assignment/1", "assignment": name,
            "state": "issued", "ticket": ticket, "plan_sha256": digest,
            "model": row["model"], "effort": row["effort"], "instructions": row["instructions"],
            "released": [{"assignment": item, "output": committed[item]["output"].decode(),
                          "sha256": committed[item]["output_digest"]} for item in row.get("reveal", [])],
        }

    def _attempt(self, name, ticket):
        record = self.db.execute("SELECT * FROM attempts WHERE assignment = ? AND ticket = ?",
                                 (name, ticket)).fetchone()
        if not record:
            raise ValueError("unknown assignment ticket")
        return record

    def submit(self, name, ticket, worker, output, telemetry):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            return self._submit(name, ticket, worker, output, telemetry)

    def _submit(self, name, ticket, worker, output, telemetry):
        if not _id(worker) or len(output) > MAX_RECORD_BYTES or not output.decode().strip():
            raise ValueError("invalid worker identity or response size")
        observation = _parse_telemetry(telemetry)
        digest = _hash(output)
        _, row = self._assignment(name)
        prior = self._attempt(name, ticket)
        if row.get("response_contract") == "json-object":
            try:
                valid = isinstance(json.loads(output.decode()), dict)
            except ValueError:
                valid = False
            if not valid:
                raise ValueError("response does not satisfy the JSON object contract")
        if prior["state"] == "accepted":
            if prior["worker"] != worker or prior["output_digest"] != digest or prior["telemetry"] != observation:
                raise ValueError("conflicting duplicate submission")
        elif prior["state"] == "issued":
            reused = row.get("reuse_from")
            if reused:
                if worker != self._active(reused)["worker"]:
                    raise ValueError("assignment requires the earlier worker context")
            elif self.db.execute("SELECT 1 FROM attempts WHERE worker = ? AND state = 'accepted'",
                                 (worker,)).fetchone():
                raise ValueError("assignment requires a fresh worker context")
            self.db.execute(
                """UPDATE attempts SET state='accepted', finished_at=?, worker=?, output=?,
                   output_digest=?, telemetry=? WHERE ticket=?""",
                (_now(), worker, output, digest, observation, ticket),
            )
            self._event("accepted", name, ticket)
        else:
            raise ValueError("cannot accept a closed attempt")
        return {"assignment": name, "ticket": ticket, "state": "accepted", "output_sha256": digest}

    def fail(self, name, ticket, reason):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            self._fail(name, ticket, reason)

    def _fail(self, name, ticket, reason):
        if reason not in FAILURES:
            raise ValueError("unregistered failure category")
        record = self._attempt(name, ticket)
        if record["state"] == "failed" and record["failure"] == reason:
            return
        if record["state"] != "issued":
            raise ValueError("attempt is already closed")
        self.db.execute("UPDATE attempts SET state='failed', finished_at=?, failure=? WHERE ticket=?",
                        (_now(), reason, ticket))
        self._event("failed", name, ticket)

    def export(self):
        with self.db:
            self.db.execute("BEGIN")
            return self._export()

    def _export(self):
        registration, plan = self._plan()
        attempts = []
        for raw in self.db.execute("SELECT * FROM attempts ORDER BY rowid"):
            row = dict(raw)
            if row["output"] is not None:
                if _hash(row["output"]) != row["output_digest"]:
                    raise ValueError("damaged worker output")
                row["output"] = row["output"].decode()
                row["telemetry"] = json.loads(row["telemetry"])
            attempts.append(row)
        return {
            "schema": "commons-study-export/1", "plan": plan,
            "plan_original": registration["plan"].decode(), "plan_sha256": registration["digest"],
            "registered_at": registration["registered_at"], "attempts": attempts,
            "events": [dict(row) for row in self.db.execute("SELECT * FROM events ORDER BY seq")],
        }


def main(argv):
    parser = argparse.ArgumentParser(prog="commons study")
    parser.add_argument("--db", required=True)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("register").add_argument("plan")
    commands.add_parser("dispatch").add_argument("assignment")
    submit = commands.add_parser("submit")
    submit.add_argument("assignment")
    submit.add_argument("ticket")
    submit.add_argument("worker")
    submit.add_argument("output")
    submit.add_argument("--telemetry")
    failed = commands.add_parser("fail")
    failed.add_argument("assignment")
    failed.add_argument("ticket")
    failed.add_argument("reason", choices=sorted(FAILURES))
    commands.add_parser("export")
    args = parser.parse_args(argv)
    try:
        with closing(StudyStore(args.db, initialize=args.action == "register")) as store:
            if store.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='research_project'").fetchone():
                raise ValueError("use commons project for an autonomously managed study")
            if args.action == "register":
                result = store.register(_read(args.plan, 4_194_304))
            elif args.action == "dispatch":
                result = store.dispatch(args.assignment)
            elif args.action == "submit":
                telemetry = json.loads(_read(args.telemetry)) if args.telemetry else {}
                result = store.submit(args.assignment, args.ticket, args.worker, _read(args.output), telemetry)
            elif args.action == "fail":
                store.fail(args.assignment, args.ticket, args.reason)
                result = {"state": "failed"}
            else:
                result = store.export()
    except (ValueError, sqlite3.Error, OSError) as exc:
        # Files and databases may contain provider payloads. Print no underlying IO exception text.
        message = str(exc) if type(exc) is ValueError else "invalid input or study storage error"
        print(f"Error: {message}", file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2))
    return 0
