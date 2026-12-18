"""A separate, append-only offline journal. No provider adapter or project migration."""
from __future__ import annotations

from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile

from ..archive import private_link
from .kernel import project
from .schema import digest, encode, envelope, parse, require, unpack

EMPTY = "0" * 64
MAX_BYTES = 16_777_216
TABLE = "CREATE TABLE history(seq INTEGER PRIMARY KEY, bytes BLOB NOT NULL)"


def _open(path, mode):
    db = sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode={mode}", uri=True, timeout=5)
    db.execute("PRAGMA trusted_schema=OFF")
    return db


def _read(db):
    events = []
    size = 2
    for seq, raw in db.execute("SELECT seq, bytes FROM history ORDER BY seq"):
        require(seq == len(events) + 1 and isinstance(raw, bytes), "history out of sequence")
        size += len(raw) + bool(events)
        require(size <= MAX_BYTES, "history too large")
        event = parse(raw)
        require(encode(event) == raw, "noncanonical event")
        events.append(event)
    require(events, "empty journal")
    return events


def read(path, expected):
    with closing(_open(path, "ro")) as db:
        events = _read(db)
    project(unpack(events, expected))
    return events


def state(path, expected, *, at=None):
    with closing(_open(path, "ro")) as db:
        rows = unpack(_read(db), expected)
    if at is not None:
        require(type(at) is int and 1 <= at <= len(rows), "invalid as-of sequence")
    return project(rows[:at])


def _insert(db, events):
    db.executemany("INSERT INTO history(seq, bytes) VALUES (?, ?)",
                   ((e["sequence"], encode(e)) for e in events))


def _new(path, events, expected):
    """Validate prior to publication. A hard link atomically refuses existing files."""
    path = Path(path)
    require(len(encode(events)) <= MAX_BYTES, "history too large")
    project(unpack(events, expected))
    path.parent.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.parent.mkdir(mode=0o700, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=path.parent) as temp:
        source = Path(temp) / "new.sqlite"
        with closing(_open(source, "rwc")) as db, db:
            db.execute(TABLE)
            _insert(db, events)
        private_link(source, path)
    return expected


def restore(path, raw, expected):
    return _new(path, parse(raw), expected)


def create(path, program, records, *, actor="operator"):
    events = []
    pointer = EMPTY
    for index, row in enumerate(records, 1):
        events.append(envelope(program, actor, row, index, pointer))
        pointer = digest(events[-1])
    return _new(path, events, pointer)


def append(path, expected, records, *, actor="operator"):
    """Compare and append. A retry can confirm exactly the last committed batch."""
    require(isinstance(records, list) and records, "missing append")
    with closing(_open(path, "rw")) as db, db:
        db.execute("BEGIN IMMEDIATE")
        events = _read(db)
        pointer = digest(events[-1])
        rows = unpack(events, pointer)
        program = events[0]["program"]
        if pointer != expected:
            old_length = len(events) - len(records)
            require(old_length > 0 and digest(events[old_length - 1]) == expected
                    and all(e["actor"] == actor for e in events[old_length:])
                    and encode(rows[old_length:]) == encode(records), "stale head")
            project(rows)
            return pointer
        new = []
        for seq, row in enumerate(records, len(events) + 1):
            new.append(envelope(program, actor, row, seq, pointer))
            pointer = digest(new[-1])
        candidate = events + new
        require(len(encode(candidate)) <= MAX_BYTES, "history too large")
        project(unpack(candidate, pointer))
        _insert(db, new)
    return pointer


def current(path):
    """Open a local journal as it stands. External recovery always needs a separate pin."""
    with closing(_open(path, "ro")) as db:
        events = _read(db)
    return events, digest(events[-1])
