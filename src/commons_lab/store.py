"""SQLite-backed, auditable research commons. No raw prompts or credentials retained."""
from __future__ import annotations
from contextlib import contextmanager
import json
import os
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def acquire_runner_lock(path, *, blocking=False):
    """Exclusive same-host lock for local database files; OS releases it after a crash.

    Uses flock on POSIX and byte-range locking on Windows. Network filesystems may
    not honor these advisory locks consistently; use a local filesystem database.
    """
    lock_path = str(path)
    handle = open(lock_path, "a+b")
    try:
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        if os.name == "nt":
            import msvcrt
            mode = msvcrt.LK_LOCK if blocking else msvcrt.LK_NBLCK
            msvcrt.locking(handle.fileno(), mode, 1)
        else:
            import fcntl
            mode = fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB
            fcntl.flock(handle.fileno(), mode)
        return handle
    except OSError as exc:
        handle.close()
        if exc.errno in (11, 13):
            raise RuntimeError("another process is already running this commons database") from exc
        raise

def release_runner_lock(handle):
    if os.name == "nt":
        import msvcrt
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    handle.close()

@contextmanager
def runner_lock(path):
    handle = acquire_runner_lock(path)
    try:
        yield
    finally:
        release_runner_lock(handle)


class CommonsStore:
    def __init__(self, path: str, *, read_only: bool = False):
        self.read_only = read_only
        if not read_only:
            Path(path).expanduser().parent.mkdir(parents=True, exist_ok=True)
        self.path = str(Path(path).expanduser().resolve())
        if read_only:
            if not Path(self.path).is_file():
                raise ValueError(f"database does not exist: {self.path}")
            # A normal read-only SQLite connection participates in database locking. Refuse
            # WAL mode here because SQLite may need to create -wal/-shm alongside the archive.
            with open(self.path, "rb") as database:
                header = database.read(20)
            if len(header) >= 20 and (header[18] == 2 or header[19] == 2):
                raise ValueError("database uses WAL mode; stop all writers, checkpoint it, then use a writable SQLite connection to set PRAGMA journal_mode=DELETE before status/export; alternatively create a consistent backup and ensure its journal mode is DELETE")
            wal_path = Path(self.path + "-wal")
            if wal_path.exists() and wal_path.stat().st_size:
                raise ValueError("database has non-empty WAL data; stop all writers, checkpoint it, then set PRAGMA journal_mode=DELETE with a writable SQLite connection before status/export; alternatively create a consistent backup and ensure its journal mode is DELETE")
            uri = Path(self.path).as_uri() + "?mode=ro"
            self.conn = sqlite3.connect(uri, uri=True)
            self.conn.row_factory = sqlite3.Row
            self.conn.execute("PRAGMA query_only=ON")
            self.conn.execute("BEGIN")
            return
        self.conn = sqlite3.connect(self.path)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.execute("PRAGMA busy_timeout=5000")
        try:
            if not self._schema_current():
                lock = self.runner_lock(blocking=True, suffix=".schema.lock")
                try:
                    if self.conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='study'"
                    ).fetchone():
                        raise ValueError("use a different database from the research study")
                    if not self._schema_current():
                        self._migrate()
                finally:
                    self.release_runner_lock(lock)
        except BaseException:
            self.conn.close()
            raise

    _MIGRATIONS = {
        "rounds": {"web_search": "INTEGER", "max_calls": "INTEGER",
                   "closed_at": "TEXT", "close_reason": "TEXT", "input_identity": "TEXT"},
        "attempts": {"artifact_id": "TEXT REFERENCES artifacts(id)", "cost_source": "TEXT",
                     "dispatch": "TEXT", "thread_id": "TEXT", "turn_id": "TEXT"},
    }

    def _schema_current(self) -> bool:
        tables = {row[0] for row in self.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        return {"rounds", "attempts", "artifacts", "events"} <= tables and all(
            set(columns) <= {row[1] for row in self.conn.execute(f"PRAGMA table_info({table})")}
            for table, columns in self._MIGRATIONS.items()
        )

    def _migrate(self) -> None:
        schema = """
            CREATE TABLE IF NOT EXISTS rounds (
                id TEXT PRIMARY KEY, created_at TEXT NOT NULL, completed_at TEXT,
                status TEXT NOT NULL CHECK(status IN ('open', 'completed')),
                charter TEXT NOT NULL, agents_json TEXT NOT NULL, mode TEXT NOT NULL,
                web_search INTEGER, max_calls INTEGER
            );
            CREATE TABLE IF NOT EXISTS artifacts (
                id TEXT PRIMARY KEY, round_id TEXT NOT NULL REFERENCES rounds(id),
                created_at TEXT NOT NULL, kind TEXT NOT NULL
                    CHECK(kind IN ('proposal','critique','finding')),
                author TEXT NOT NULL, target TEXT, payload_json TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS artifacts_round_kind ON artifacts(round_id, kind);
            CREATE TABLE IF NOT EXISTS attempts (
                id TEXT PRIMARY KEY, round_id TEXT NOT NULL REFERENCES rounds(id),
                author TEXT NOT NULL, phase TEXT NOT NULL, created_at TEXT NOT NULL,
                completed_at TEXT, status TEXT NOT NULL,
                model TEXT NOT NULL, prompt_tokens INTEGER, completion_tokens INTEGER,
                reported_cost_usd REAL, error TEXT
            );
            CREATE INDEX IF NOT EXISTS attempts_round ON attempts(round_id);
            CREATE TABLE IF NOT EXISTS events (
                seq INTEGER PRIMARY KEY AUTOINCREMENT, round_id TEXT NOT NULL,
                created_at TEXT NOT NULL, event_type TEXT NOT NULL,
                detail_json TEXT NOT NULL
            );
            """
        with self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            for statement in schema.split(";"):
                if statement.strip():
                    self.conn.execute(statement)
            for table, migrations in self._MIGRATIONS.items():
                columns = {row[1] for row in self.conn.execute(f"PRAGMA table_info({table})")}
                for name, kind in migrations.items():
                    if name not in columns:
                        self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {kind}")

    def close(self, reason: str | None = None) -> None:
        """Close the database connection; with a reason, non-destructively close its open round."""
        if reason is not None:
            if self.read_only:
                raise ValueError("cannot close a round in read-only mode")
            lock = self.runner_lock()
            try:
                row = self.latest_open_round()
                if row is None:
                    raise ValueError("no open round to close")
                self.close_round_locked(row["id"], reason)
            finally:
                self.release_runner_lock(lock)
        self.conn.close()

    def __enter__(self) -> "CommonsStore":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def _insert_event(self, round_id: str, event_type: str, details: dict[str, Any]) -> None:
        self.conn.execute("INSERT INTO events(round_id,created_at,event_type,detail_json) VALUES(?,?,?,?)",
                          (round_id, _now(), event_type, json.dumps(details, sort_keys=True)))

    def runner_lock(self, *, blocking: bool = False, suffix: str = ".runner.lock"):
        return acquire_runner_lock(self.path + suffix, blocking=blocking)

    release_runner_lock = staticmethod(release_runner_lock)

    def create_round(self, charter: str, agents: list[dict], mode: str,
                     web_search: bool = False, max_calls: int | None = None,
                     input_identity: str | None = None) -> str:
        round_id = uuid4().hex[:12]
        with self.conn:
            self.conn.execute("""INSERT INTO rounds
                          (id,created_at,completed_at,status,charter,agents_json,mode,web_search,max_calls,input_identity)
                          VALUES (?,?,?,?,?,?,?,?,?,?)""",
                          (round_id, _now(), None, "open", charter,
                           json.dumps(agents, sort_keys=True), mode, int(web_search), max_calls, input_identity))
            self._insert_event(round_id, "round_started", {"mode": mode, "agents": [r["id"] for r in agents]})
        return round_id

    def latest_open_round(self) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM rounds WHERE status='open' AND closed_at IS NULL ORDER BY created_at DESC LIMIT 1").fetchone()
        return dict(row) if row else None

    def latest_round(self) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM rounds ORDER BY created_at DESC LIMIT 1").fetchone()
        return dict(row) if row else None

    def round(self, round_id: str) -> dict[str, Any]:
        row = self.conn.execute("SELECT * FROM rounds WHERE id=?", (round_id,)).fetchone()
        if not row:
            raise ValueError("unknown round")
        return dict(row)

    def artifacts(self, round_id: str, kind: str | None = None) -> list[dict[str, Any]]:
        if kind:
            rows = self.conn.execute("SELECT * FROM artifacts WHERE round_id=? AND kind=? ORDER BY created_at, rowid", (round_id, kind))
        else:
            rows = self.conn.execute("SELECT * FROM artifacts WHERE round_id=? ORDER BY rowid", (round_id,))
        return [{**dict(row), "payload": json.loads(row["payload_json"])} for row in rows]

    def has_artifact(self, round_id: str, kind: str, author: str) -> bool:
        return self.conn.execute("SELECT 1 FROM artifacts WHERE round_id=? AND kind=? AND author=? LIMIT 1",
                                 (round_id, kind, author)).fetchone() is not None

    def add_artifact(self, round_id: str, kind: str, author: str, payload: dict, target: str | None = None,
                     *, attempt_id: str | None = None, usage: dict[str, Any] | None = None) -> str:
        artifact_id = uuid4().hex[:12]
        with self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            if self.has_artifact(round_id, kind, author):
                raise ValueError(f"already have {kind} from {author} for this round")
            round_row = self.round(round_id)
            if round_row["status"] != "open" or round_row.get("closed_at"):
                raise ValueError("cannot modify a completed or closed round")
            self.conn.execute("INSERT INTO artifacts VALUES(?,?,?,?,?,?,?)",
                              (artifact_id, round_id, _now(), kind, author, target,
                               json.dumps(payload, ensure_ascii=False, sort_keys=True)))
            self._insert_event(round_id, f"{kind}_submitted", {"author": author, "artifact_id": artifact_id, "target": target})
            if attempt_id is not None:
                self._settle_attempt(round_id, attempt_id, usage or {}, status="completed",
                                     artifact_id=artifact_id, author=author, phase=kind)
        return artifact_id

    def prior_history(self, researcher: str, limit: int = 4) -> list[dict[str, Any]]:
        rows = self.conn.execute("""SELECT a.kind, a.payload_json, a.created_at FROM artifacts a
                       JOIN rounds r ON a.round_id=r.id
                       WHERE r.status='completed' AND a.author=? AND a.kind IN ('proposal','finding')
                       ORDER BY a.created_at DESC LIMIT ?""", (researcher, limit))
        return [{"kind": row["kind"], "payload": json.loads(row["payload_json"])} for row in rows]

    def commons_memory(self, limit: int = 8) -> list[dict[str, Any]]:
        rows = self.conn.execute("""SELECT a.author, a.payload_json FROM artifacts a
                       JOIN rounds r ON a.round_id=r.id
                       WHERE r.status='completed' AND a.kind='finding'
                       ORDER BY a.created_at DESC LIMIT ?""", (limit,))
        return [{"author": row["author"], "finding": json.loads(row["payload_json"])} for row in rows]

    def start_attempt(self, round_id: str, author: str, phase: str, model: str, *,
                      dispatch: dict | None = None) -> str:
        """Reserve and fence together. Even a crash before a send leaves a charge."""
        attempt_id = uuid4().hex
        with self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            row = self.round(round_id)
            if row["status"] != "open" or row.get("closed_at"):
                raise ValueError("cannot issue attempts on a closed round")
            if row["max_calls"] is not None and self.attempt_count(round_id) >= row["max_calls"]:
                raise ValueError("round request cap exhausted")
            if row["mode"] == "live":
                if self.conn.execute("SELECT 1 FROM attempts WHERE round_id=? AND status='started'",
                                     (round_id,)).fetchone():
                    raise ValueError("An earlier attempt needs reconciliation. No request was sent.")
                if self.has_artifact(round_id, phase, author):
                    raise ValueError("an artifact already exists for this action")
            self.conn.execute("""INSERT INTO attempts(id,round_id,author,phase,created_at,status,model,dispatch)
                         VALUES(?,?,?,?,?,?,?,?)""", (attempt_id, round_id, author, phase, _now(), "started",
                                                     model, json.dumps(dispatch) if dispatch else None))
            self._insert_event(round_id, "call_started", {"attempt_id": attempt_id, "author": author, "phase": phase})
        return attempt_id

    def bind_remote(self, round_id, attempt_id, thread_id, turn_id=None):
        """Bind a single thread before start and its turn upon acknowledgement."""
        ids = (thread_id,) if turn_id is None else (thread_id, turn_id)
        if not all(isinstance(key, str) and re.fullmatch(r"[a-zA-Z0-9_.:-]{1,128}", key) for key in ids):
            raise ValueError("invalid remote identity")
        with self.conn:
            changed = self.conn.execute(
                """UPDATE attempts SET thread_id=?, turn_id=? WHERE id=? AND round_id=?
                   AND status='started' AND turn_id IS NULL
                   AND ((? IS NULL AND thread_id IS NULL) OR (? IS NOT NULL AND thread_id=?))""",
                (thread_id, turn_id, attempt_id, round_id, turn_id, turn_id, thread_id),
            ).rowcount
            if changed != 1:
                raise ValueError("missing, settled or mismatched provider attempt")
            self._insert_event(round_id, "turn_bound" if turn_id else "thread_bound",
                               {"attempt_id": attempt_id})

    def fail_attempt(self, round_id: str, attempt_id: str, usage: dict | None = None) -> None:
        with self.conn:
            self._settle_attempt(round_id, attempt_id, usage or {}, status="failed")

    def _settle_attempt(self, round_id: str, attempt_id: str, usage: dict[str, Any], *, status: str,
                        artifact_id: str | None = None, author: str | None = None,
                        phase: str | None = None) -> None:
        error = "BrokerOrArtifactError" if status == "failed" else None
        where = "WHERE id=? AND round_id=? AND status='started'"
        values = (_now(), status, usage.get("prompt_tokens"), usage.get("completion_tokens"),
                  usage.get("cost"), usage.get("cost_source"), error, artifact_id, attempt_id, round_id)
        if artifact_id is not None:
            where += " AND author=? AND phase=?"
            values += (author, phase)
        cur = self.conn.execute("""UPDATE attempts SET completed_at=?, status=?, prompt_tokens=?,
            completion_tokens=?, reported_cost_usd=?, cost_source=?, error=?, artifact_id=? """ + where, values)
        if cur.rowcount != 1:
            raise ValueError("attempt is missing, already settled, or does not match its artifact")
        self._insert_event(round_id, "call_failed" if error else "call_finished",
                           {"attempt_id": attempt_id, "artifact_id": artifact_id, "error": error})

    def attempt_count(self, round_id: str) -> int:
        return self.conn.execute("SELECT COUNT(*) FROM attempts WHERE round_id=?", (round_id,)).fetchone()[0]

    def attempts(self, round_id: str) -> list[dict]:
        try:
            return [dict(row) for row in self.conn.execute("SELECT * FROM attempts WHERE round_id=? ORDER BY created_at", (round_id,))]
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc):
                return []
            raise

    def finish_round(self, round_id: str) -> None:
        with self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            round_row = self.round(round_id)
            if round_row["status"] != "open" or round_row["closed_at"] is not None:
                raise ValueError("cannot complete a round that is closed or not open")
            participants = {agent["id"] for agent in json.loads(round_row["agents_json"])}
            required = {"proposal", "finding"}
            if len(participants) > 1:
                required.add("critique")
            submitted = {(artifact["kind"], artifact["author"]) for artifact in self.artifacts(round_id)}
            if not participants or any((kind, author) not in submitted for kind in required for author in participants):
                raise ValueError("cannot complete a round with missing participant artifacts")
            cur = self.conn.execute("UPDATE rounds SET status='completed',completed_at=? WHERE id=? AND status='open' AND closed_at IS NULL",
                          (_now(), round_id))
            if cur.rowcount != 1:
                raise ValueError("cannot complete a round that is closed or not open")
            self._insert_event(round_id, "round_completed", {})

    def close_round(self, round_id: str, reason: str) -> None:
        lock = self.runner_lock()
        try:
            self.close_round_locked(round_id, reason)
        finally:
            self.release_runner_lock(lock)

    def close_round_locked(self, round_id: str, reason: str) -> None:
        """Close and record atomically while the caller holds the runner lock."""
        reason = reason.strip()
        if not reason:
            raise ValueError("a non-empty close reason is required")
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            cur = self.conn.execute("UPDATE rounds SET closed_at=?,close_reason=? WHERE id=? AND status='open' AND closed_at IS NULL",
                                    (_now(), reason, round_id))
            if cur.rowcount != 1:
                raise ValueError("round is unknown, completed, or already closed")
            self.conn.execute("INSERT INTO events(round_id,created_at,event_type,detail_json) VALUES(?,?,?,?)",
                              (round_id, _now(), "round_closed", json.dumps({"reason": reason}, sort_keys=True)))
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise

    def report(self, round_id: str) -> dict[str, Any]:
        row = self.round(round_id)
        row.setdefault("web_search", None)
        row.setdefault("max_calls", None)
        if row.get("closed_at"):
            row["status"] = "closed"
        def table_rows(table: str, sql: str):
            try:
                return self.conn.execute(sql, (round_id,)).fetchall()
            except sqlite3.OperationalError as exc:
                if "no such table" in str(exc):
                    return []
                raise
        attempts = self.attempts(round_id)
        for attempt in attempts:
            if attempt.get("error") is not None:
                attempt["error"] = "BrokerOrArtifactError"
        events = [{**dict(r), "detail": json.loads(r["detail_json"])} for r in
                  table_rows("events", "SELECT * FROM events WHERE round_id=? ORDER BY seq")]
        for event in events:
            if event["event_type"] == "call_failed" and "error" in event["detail"]:
                event["detail"]["error"] = "BrokerOrArtifactError"
                event["detail_json"] = json.dumps(event["detail"], sort_keys=True)
        return {
            "round": {**row, "agents": json.loads(row["agents_json"])},
            "artifacts": self.artifacts(round_id),
            "attempts": attempts,
            "events": events,
        }
