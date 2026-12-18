"""Single-use planning permissions. The reservation is the durable send fence.

An unconfirmed attempt stays charged across restarts. This ledger records no
questions, attachment content, credentials, raw errors or worker output.
"""
from __future__ import annotations

from contextlib import closing, contextmanager
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import sqlite3
from uuid import uuid4

from .accounting import meter

LIMIT = 3
_OUTCOMES = {"completed", "failed", "invalid", "cancelled", "superseded", "unknown", "completed_unapplied"}
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,127}")
_DDL = """
CREATE TABLE IF NOT EXISTS planning_attempts (
    action_id TEXT PRIMARY KEY, draft_id TEXT NOT NULL, version INTEGER NOT NULL,
    digest TEXT NOT NULL, model TEXT NOT NULL, effort TEXT NOT NULL,
    started_at TEXT NOT NULL, finished_at TEXT, remote_id TEXT,
    outcome TEXT NOT NULL DEFAULT 'unknown', usage TEXT, turn_id TEXT, profile_sha256 TEXT,
    UNIQUE (draft_id,version)
)
"""


def _now():
    return datetime.now(timezone.utc).isoformat()


@contextmanager
def _write(root):
    with closing(sqlite3.connect(Path(root) / "planning.sqlite")) as db, db:
        db.execute("BEGIN IMMEDIATE")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version == 0:
            db.execute(_DDL)
            db.execute("PRAGMA user_version=2")
        elif version == 1:
            db.execute("ALTER TABLE planning_attempts ADD COLUMN turn_id TEXT")
            db.execute("ALTER TABLE planning_attempts ADD COLUMN profile_sha256 TEXT")
            db.execute("PRAGMA user_version=2")
        elif version != 2:
            raise ValueError("Unsupported planning ledger version.")
        yield db


def _check_grant(draft_id, version, digest, worker):
    if not (type(version) is int and 0 < version < 2**63 and isinstance(worker, dict)
            and isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest)
            and all(isinstance(v, str) and _ID.fullmatch(v)
                    for v in (draft_id, worker.get("model"), worker.get("effort")))):
        raise ValueError("A planning grant requires an exact draft, digest, model and effort.")


def profile_digest(home, executable):
    """Pin the local route for explicit recovery without archiving host paths."""
    if not home or not executable:
        raise ValueError("Select an isolated profile and provider executable.")
    fields = [str(Path(p).expanduser().resolve()) for p in (home, executable)]
    return hashlib.sha256(json.dumps(fields).encode()).hexdigest()


def reserve(root, draft_id, version, digest, worker, *, profile_sha256=None):
    _check_grant(draft_id, version, digest, worker)
    if profile_sha256 is not None and not re.fullmatch(r"[0-9a-f]{64}", profile_sha256):
        raise ValueError("Invalid planning profile digest.")
    action_id = uuid4().hex
    with _write(root) as db:
        rows = db.execute("SELECT version,outcome FROM planning_attempts WHERE draft_id=?",
                          (draft_id,)).fetchall()
        if any(state == "unknown" for _, state in rows):
            raise ValueError("A previous plan has an unknown outcome. Use the local plan.")
        if any(v >= version for v, _ in rows):
            raise ValueError("This planning revision has already been used. Review a new revision.")
        if len(rows) >= LIMIT:
            raise ValueError("This draft has used its three planning turns. Use the local plan.")
        db.execute("""INSERT INTO planning_attempts
                      (action_id,draft_id,version,digest,model,effort,started_at,profile_sha256)
                      VALUES (?,?,?,?,?,?,?,?)""",
                   (action_id, draft_id, version, digest, worker["model"], worker["effort"], _now(),
                    profile_sha256))
    return action_id


def _remote(value):
    if value is not None and (not isinstance(value, str) or not _ID.fullmatch(value)):
        raise ValueError("Invalid planning worker identity.")
    return value


def bind_remote(root, action_id, remote_id):
    """Call before turn/start when the provider exposes a persistent thread."""
    with _write(root) as db:
        if not remote_id or db.execute(
            """UPDATE planning_attempts SET remote_id=? WHERE action_id=?
               AND outcome='unknown' AND remote_id IS NULL AND finished_at IS NULL""",
            (_remote(remote_id), action_id),
        ).rowcount != 1:
            raise ValueError("Missing or previously bound planning action.")


def bind_turn(root, action_id, remote_id, turn_id):
    """Attach the acknowledged turn to the previously fenced thread once."""
    with _write(root) as db:
        if not turn_id or db.execute(
            """UPDATE planning_attempts SET turn_id=? WHERE action_id=? AND remote_id=?
               AND outcome='unknown' AND turn_id IS NULL AND finished_at IS NULL""",
            (_remote(turn_id), action_id, _remote(remote_id)),
        ).rowcount != 1:
            raise ValueError("Unknown, late or mismatched planning acknowledgement.")


def cumulative(previous, observation):
    """Provider usage snapshots are cumulative for one turn. Preserve high-water marks."""
    merged = meter(previous) or {}
    for key, value in (meter(observation) or {}).items():
        merged[key] = max(value, merged.get(key, 0))
    return merged or None


def settle(root, action_id, outcome, usage, remote_id=None, *, turn_id=None):
    if outcome not in _OUTCOMES:
        raise ValueError("Unsupported planning outcome.")
    with _write(root) as db:
        row = db.execute("SELECT usage FROM planning_attempts WHERE action_id=?", (action_id,)).fetchone()
        previous = json.loads(row[0]) if row and row[0] else None
        merged = cumulative(previous, usage)
        changed = db.execute(
            """UPDATE planning_attempts SET outcome=?, usage=?, finished_at=?,
                   remote_id=coalesce(remote_id,?), turn_id=coalesce(turn_id,?)
               WHERE action_id=? AND outcome='unknown'
                   AND (finished_at IS NULL OR ? != 'unknown')
                   AND (remote_id IS NULL OR ? IS NULL OR remote_id=?)
                   AND (? IS NULL OR (remote_id=? AND (turn_id IS NULL OR turn_id=?)))""",
            (outcome, json.dumps(merged or None), _now(), _remote(remote_id), _remote(turn_id),
             action_id, outcome, remote_id, remote_id, turn_id, remote_id, turn_id),
        ).rowcount
        if changed != 1:
            raise ValueError("Unknown, mismatched or settled planning action.")


def _record(row):
    data = dict(row)
    data["worker"] = {"model": data.pop("model"), "effort": data.pop("effort")}
    data["usage"] = json.loads(data["usage"]) if data.get("usage") else None
    return {**data, "stage": "planning", "charge": 1, "provider": "codex-app-server",
            "limit": LIMIT, "tools": []}


def history(root, draft_id):
    path = Path(root) / "planning.sqlite"
    if not path.exists():
        return []
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        if db.execute("PRAGMA user_version").fetchone()[0] not in (1, 2):
            raise ValueError("Unsupported planning ledger version.")
        return [_record(r) for r in db.execute(
            "SELECT * FROM planning_attempts WHERE draft_id=? ORDER BY rowid", (draft_id,))]


def validate_database(db):
    if db.execute("PRAGMA user_version").fetchone()[0] not in (1, 2):
        raise ValueError("Unsupported planning ledger version.")
    cursor = db.cursor()
    cursor.row_factory = sqlite3.Row
    for row in cursor.execute("SELECT * FROM planning_attempts"):
        item = _record(row)
        _check_grant(item["draft_id"], item["version"], item["digest"], item["worker"])
        _remote(item["remote_id"])
        if _remote(item.get("turn_id")) and not item["remote_id"]:
            raise ValueError("Planning turn has no thread.")
        profile = item.get("profile_sha256")
        if profile is not None and not re.fullmatch(r"[0-9a-f]{64}", profile):
            raise ValueError("Invalid planning profile.")
        if (item["outcome"] not in _OUTCOMES or meter(item["usage"]) != item["usage"]
                or (item["outcome"] != "unknown" and not item["finished_at"])):
            raise ValueError("Invalid planning attempt.")
    if db.execute("""SELECT 1 FROM planning_attempts GROUP BY draft_id
                     HAVING count(*)>? OR count(DISTINCT version)!=count(*)""", (LIMIT,)).fetchone():
        raise ValueError("Inconsistent planning limits.")
