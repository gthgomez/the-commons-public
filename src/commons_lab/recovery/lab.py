"""Local, versioned paired investigations. No dispatch, arbitrary code or project migrations."""
from datetime import datetime, timezone
from pathlib import Path
import re
import sqlite3
from uuid import uuid4

from ..archive import local_entry
from . import journal
from .panel_book import Book, COMMAND
from .schema import digest, encode, envelope, parse, require, unpack

ID = re.compile(r"r[0-9a-f]{32}")
MAX_EXPORT = 786_432
MAX_EVENTS = 1024


def _time():
    return datetime.now(timezone.utc).isoformat()


def _folder(root):
    directory = Path(root) / "recovery"
    require(not local_entry(directory) or directory.is_dir(), "Cannot use this journal directory.")
    return directory


def _path(root, program, *, new=False):
    require(type(program) is str and ID.fullmatch(program), "Invalid investigation ID.")
    path = _folder(root) / (program + ".sqlite")
    require(path.is_file() if local_entry(path) else new, "Investigation not found.")
    return path


def _rebuild(events, head, program=None):
    require(type(events) is list and 0 < len(events) <= MAX_EVENTS
            and len(encode(events)) <= MAX_EXPORT, "Invalid journal size.")
    rows = unpack(events, head)
    key = events[0]["program"]
    require((program is None or key == program) and all(e["actor"] == "operator" for e in events),
            "Unexpected investigation or operator.")
    book = Book()
    for index, row in enumerate(rows):
        if row["kind"] == "artifact" and row["method"] == COMMAND:
            record = parse(row["content"].encode())
            require(type(record) is dict and record.keys() == {"action", "captured"},
                    "Incomplete investigation action.")
            book.run(record["action"], record["captured"])
            last = events[index]["previous"]
    require(book.steps and encode(book.events) == encode(rows),
            "Investigation events do not match the recorded actions.")
    return book, key, last


def create(root, spec):
    key = "r" + uuid4().hex
    book = Book()
    book.run(dict(action="start", spec=spec), _time())
    head = journal.create(_path(root, key, new=True), key, book.events)
    return book.view(key, head)


def get(root, key):
    events, head = journal.current(_path(root, key))
    book, _, _ = _rebuild(events, head, key)
    return book.view(key, head)


def list_programs(root):
    programs = []
    for path in _folder(root).glob("r*.sqlite"):
        if not ID.fullmatch(path.stem):
            continue
        try:
            view = get(root, path.stem)
            programs.append(dict(id=path.stem, objective=view["objective"], paused=view["paused"],
                                 updated=view["history"][-1]["captured"], revision=view["revision"]))
        except (ValueError, OSError, sqlite3.Error):
            programs.append(dict(id=path.stem, error="Inspect this journal before continuing.", updated=""))
    return sorted(programs, key=lambda row: row["updated"], reverse=True)


def _retry(events, key, head, expected, action):
    book, _, previous = _rebuild(events, head, key)
    require(len(book.steps) > 1 and previous == expected
            and encode(action) == encode(book.steps[-1]["action"]),
            "This investigation has changed. Refresh it before continuing.")
    return book.view(key, head)


def apply(root, key, expected, action):
    """Only an identical replay of the last submission may confirm a stale write."""
    path = _path(root, key)
    events, head = journal.current(path)
    if head != expected:
        return _retry(events, key, head, expected, action)
    book, _, _ = _rebuild(events, head, key)
    batch = book.run(action, _time())
    # Check the portable size limit before committing, including new envelope bytes.
    pointer = head
    for row in batch:
        events.append(envelope(key, "operator", row, len(events)+1, pointer))
        pointer = digest(events[-1])
    require(len(events) <= MAX_EVENTS and len(encode(events)) <= MAX_EXPORT,
            "Export this investigation before starting a new one.")
    try:
        result = journal.append(path, head, batch)
    except ValueError:
        events, current = journal.current(path)
        if current == head:
            raise
        return _retry(events, key, current, expected, action)
    return book.view(key, result)


def export(root, key, expected):
    events, head = journal.current(_path(root, key))
    require(head == expected, "Refresh the investigation before exporting.")
    _rebuild(events, head, key)
    return encode(events)


def restore(root, raw, expected):
    """A separately saved head anchors the record. Never overwrite or merge a journal."""
    require(type(raw) is bytes and 0 < len(raw) <= MAX_EXPORT, "Invalid export size.")
    events = parse(raw)
    book, key, _ = _rebuild(events, expected)
    path = _path(root, key, new=True)
    try:
        journal.restore(path, raw, expected)
    except FileExistsError:
        require(export(root, key, expected) == encode(events), "Another record already exists.")
    return book.view(key, expected)
