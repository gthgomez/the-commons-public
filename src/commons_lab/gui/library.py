"""Rebuildable workspace-local projections over authoritative project databases.

Never index drafts, unused inputs, prompts, hidden proposals, raw failed outputs
or other workspaces. Entries live only in this Workspace instance. Readers get
a copy of the projection. All launch and verification paths still read SQLite.
"""
from __future__ import annotations

from contextlib import closing
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
import sqlite3
import threading

from ..project import parse_output
from ..project_store import ProjectStore
from .errors import GuiError


@dataclass
class _Entry:
    signature: tuple
    summary: dict
    fields: list | None


@dataclass
class _Index:
    lock: threading.RLock = field(default_factory=threading.RLock)
    entries: dict = field(default_factory=dict)


def _index(workspace):
    with workspace._io_lock:
        if not hasattr(workspace, "_library_index"):
            workspace._library_index = _Index()
        return workspace._library_index


def rebuild(workspace):
    """Drop derived state. The next query reconstructs it from the local ledgers."""
    index = _index(workspace)
    with index.lock:
        index.entries.clear()


def _signature(path):
    if path.is_symlink() or path.parent.is_symlink():
        raise ValueError("Library records must be local")
    def file_stamp(file):
        stat = file.stat()
        return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns
    try:
        wal = file_stamp(Path(str(path) + "-wal"))
    except FileNotFoundError:
        wal = None
    return file_stamp(path), wal


def _fields(store, charter, summary, qualification):
    fields = [("Title", summary["title"]), ("Question", summary["question"]),
              ("Charter", charter["charter"])]
    for record in store.sources().values():
        fields.append(("Source", record["origin"]))
        if record.get("trusted") and record.get("text"):
            fields.append(("Source text", record["text"]))
    for item in qualification:
        report = store.accepted(f"investigate-{item['round']}")
        if not report or report["ticket"] != item["report_ticket"]:
            raise ValueError("Missing investigation")
        body = parse_output("investigate", report["output"].decode())
        for key in ("report", "limitations", "negative_results", "alternatives"):
            fields.append((key.replace("_", " ").title(), body[key]))
        for claim in item["result"].get("claims", []):
            statement = (claim.get("claim") or {}).get("statement")
            if statement:
                fields.append(("Claim", statement))
        follow_up = item["result"].get("follow_up")
        if follow_up:
            fields.append(("Open question", follow_up["question"]))
    return [(label, text, text.casefold()) for label, text in fields]


def _read(workspace, path, signature, searchable):
    from .service import safe_path_id

    with closing(ProjectStore(path, read_only=True)) as store:
        db = store.db
        db.execute("PRAGMA busy_timeout=25")
        db.execute("BEGIN")
        row, charter = store.project()
        expected = "demo-sensor-calibration" if path == workspace._demo_path() else path.stem
        if not safe_path_id(expected) or charter["id"] != expected:
            raise ValueError("Unsafe or mismatched project identity")
        qualification = store.qualified_rounds()
        # Use the same status and severity policy as the project screen. Do
        # not reconstruct prompts or read rejected or pending worker outputs.
        summary = workspace._summary_from_export({
            "charter": charter, "state": row["state"], "reason": row["reason"],
            "charter_sha256": row["digest"], "policy_sha256": row["policy_digest"],
            "qualification": qualification,
            "study": {
                "attempts": db.execute("SELECT state FROM attempts").fetchall(),
                "events": db.execute("""SELECT at FROM events WHERE seq=(SELECT min(seq) FROM events)
                                     OR seq=(SELECT max(seq) FROM events) ORDER BY seq""").fetchall(),
            },
            "execution": range(db.execute("SELECT count(*) FROM research_execution").fetchone()[0]),
        }, path)
        fields = _fields(store, charter, summary, qualification) if searchable else None
    if _signature(path) != signature:
        raise ValueError("Project changed while being read")
    return _Entry(signature, summary, fields)


def _hit(entry, needle):
    for label, text, folded in entry.fields:
        position = folded.find(needle)
        if position < 0:
            continue
        if len(text) != len(folded):
            # Case folding can expand characters (for example, ß -> ss).
            offset = 0
            for i, char in enumerate(text):
                offset += len(char.casefold())
                if offset > position:
                    position = i
                    break
        start = max(0, position - min(60, max(0, 220 - len(needle))))
        summary = entry.summary
        return {"project_id": summary["id"], "title": summary["title"], "state": summary["state"],
                "field": label, "snippet": text[start:start + 220].strip()}


def query(workspace, query=None, offset=0, limit=50):
    if type(limit) is not int or not 1 <= limit <= 200 or type(offset) is not int or offset < 0:
        raise GuiError("INVALID_CURSOR", "Choose a nonnegative offset and 1 to 200 results.")
    if query is not None and (not isinstance(query, str) or len(query) > 200):
        raise GuiError("INVALID_QUERY", "Search terms must be 200 characters or fewer.")
    term = (query or "").strip()
    envelope = {"projects": [], "results": [], "more": False, "incomplete": False,
                "query": term, "total": 0}
    if query is not None and not term:
        return envelope
    needle = term.casefold()
    index = _index(workspace)
    with index.lock:
        try:
            paths = sorted(p for p in workspace.projects_dir.iterdir() if p.suffix == ".sqlite")
            if workspace._demo_path().is_file():
                paths.insert(0, workspace._demo_path())
        except OSError:
            index.entries.clear()
            return {**envelope, "incomplete": True}
        for missing in index.entries.keys() - set(paths):
            del index.entries[missing]
        rows = []
        # Bound retained source material. Larger records remain searchable
        # during this query, then only their summaries persist in memory.
        remaining = 16 * 1024 * 1024
        for path in paths:
            try:
                signature = _signature(path)
                entry = index.entries.get(path)
                if (entry is None or entry.signature != signature or (needle and entry.fields is None)):
                    entry = _read(workspace, path, signature, bool(needle))
                    index.entries[path] = entry
                item = _hit(entry, needle) if needle else entry.summary
                if item:
                    rows.append((entry.summary.get("updated_at") or "", item))
                if entry.fields is not None:
                    size = sum(len(text) + len(folded) for _, text, folded in entry.fields)
                    if size > remaining:
                        entry.fields = None
                    else:
                        remaining -= size
            except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, RuntimeError, AttributeError):
                index.entries.pop(path, None)
                envelope["incomplete"] = True
        rows.sort(key=lambda row: row[0], reverse=True)
        envelope.update(total=len(rows), more=len(rows) > offset + limit)
        envelope["results" if needle else "projects"] = [deepcopy(v) for _, v in rows[offset:offset + limit]]
    return envelope
