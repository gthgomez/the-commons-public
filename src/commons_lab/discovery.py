"""Local, single-use discovery approvals and an append-only store of HTTP bodies.

A request ID fences one exact approval. No queue or background resume consumes
stored instructions. A process that exits mid-request leaves an uncertain record.
"""
from __future__ import annotations

from contextlib import contextmanager, closing
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3
import subprocess
import time
from uuid import uuid4

from . import strict_json
from .discovery_documents import candidates, diverse, extract, metadata_text, passages
from .discovery_transport import LIMIT, SECONDS, TYPES, endpoint, fetch, key_path
from .research_sources import _CaptureFailure, _parse_url

_TABLES = (
    """CREATE TABLE approvals(scope TEXT, id TEXT, body TEXT, digest TEXT,
       cancelled INTEGER DEFAULT 0, PRIMARY KEY(scope,id))""",
    """CREATE TABLE captures(scope TEXT, digest TEXT, raw BLOB, PRIMARY KEY(scope,digest))""",
)
ID = re.compile(r"[a-zA-Z0-9_-]{8,80}")


def _check_id(value):
    if not isinstance(value, str) or not ID.fullmatch(value):
        raise ValueError("Invalid discovery identifier.")
    return value


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _hash(data):
    return sha256(data).hexdigest()


def _json(data):
    return json.dumps(data, ensure_ascii=True, allow_nan=False, sort_keys=True, separators=(",", ":"))


def _grant(grant):
    action = grant.get("action")
    if action == "search":
        provider, query = grant["provider"], grant["query"]
        expected = {"action", "provider", "query", "auto"}
        if provider == "brave" and grant.get("allow_paid") is True:
            expected.add("allow_paid")
        elif provider != "crossref":
            raise ValueError("Review the search provider and potential charge.")
        if (set(grant) != expected or type(grant["auto"]) is not bool
                or not isinstance(query, str) or not 1 <= len(query) <= 300
                or not query.isprintable() or query.strip() != query):
            raise ValueError("Review exact search terms.")
        _parse_url(endpoint(provider, query))
    elif action == "capture" and set(grant) == {"action", "url"}:
        _parse_url(grant["url"])
    elif action == "freeze" and set(grant) == {"action", "search", "indices"}:
        _check_id(grant["search"])
        indices = grant["indices"]
        if (not isinstance(indices, list) or not 1 <= len(indices) <= 3
                or any(type(i) is not int or not 0 <= i < 5 for i in indices)
                or len(indices) != len(set(indices))):
            raise ValueError("Select one to three results.")
    else:
        raise ValueError("Invalid discovery permission.")


def _read(row):
    body, digest = row
    if _hash(body.encode()) != digest:
        raise ValueError("Discovery receipt mismatch.")
    return strict_json.loads(body)


def _raw(db, scope, digest):
    row = db.execute("SELECT raw FROM captures WHERE scope=? AND digest=?", (scope, digest)).fetchone()
    if not row or not 1 <= len(row[0]) <= LIMIT or _hash(row[0]) != digest:
        raise ValueError("Raw capture mismatch.")
    return row[0]


def _verify(db, scope, snapshot):
    raw = _raw(db, scope, snapshot["raw_sha256"])
    if (not 1 <= len(snapshot["text"]) <= 6000
            or snapshot["text"] != "\n".join(snapshot["passages"])
            or _hash(snapshot["text"].encode()) != snapshot["sha256"]):
        raise ValueError("Extracted evidence mismatch.")
    return raw


def validate_database(db):
    """Restored receipts are inert. No code dispatches from an approval record."""
    from .archive import validate_sqlite
    validate_sqlite(db, required={"approvals", "captures"})
    if {r[0] for r in db.execute("SELECT sql FROM sqlite_schema WHERE sql IS NOT NULL")} != set(_TABLES):
        raise ValueError("Unexpected discovery schema.")
    seen = set()
    try:
        for scope, digest, raw in db.execute("SELECT * FROM captures"):
            if _hash(raw) != digest or not 1 <= len(raw) <= LIMIT:
                raise ValueError("Invalid captured bytes.")
        for scope, rid, body, digest, cancelled in db.execute("SELECT * FROM approvals"):
            result = _read((body, digest))
            if (result["id"] != _check_id(rid) or result["scope"] != _check_id(scope)
                    or cancelled not in (0, 1) or result["status"] not in
                    {"complete", "failed", "cancelled", "uncertain", "rejected"}
                    or len(result["attempts"]) > 4 or len(result["snapshots"]) > 3):
                raise ValueError("Invalid approval.")
            if result["status"] != "rejected":
                _grant(result["grant"])
            for attempt in result["attempts"]:
                _parse_url(attempt["url"])
                if attempt["status"] == "captured":
                    _raw(db, scope, attempt["sha256"])
            for snapshot in result["snapshots"]:
                _parse_url(snapshot["url"])
                key = scope, _check_id(snapshot["id"])
                if key in seen:
                    raise ValueError("Duplicate snapshot identifier.")
                seen.add(key)
                _verify(db, scope, snapshot)
    except (KeyError, AttributeError, TypeError, IndexError, RecursionError) as exc:
        raise ValueError("Invalid discovery ledger.") from exc


class _Cancelled(Exception):
    pass


class Discovery:
    def __init__(self, path, transport=None):
        self.path = Path(path)
        self.transport = transport or (lambda url, provider: fetch(url, provider, self.path.parent))

    def brave_configured(self):
        try:
            key_path(self.path.parent)
            return True
        except (OSError, ValueError, RuntimeError):
            return False

    @contextmanager
    def _database(self):
        if self.path.is_symlink():
            raise ValueError("Discovery requires a local database.")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("BEGIN IMMEDIATE")
            for sql in _TABLES:
                db.execute(sql.replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS "))
            yield db

    def history(self, scope):
        _check_id(scope)
        if not self.path.exists():
            return []
        with self._database() as db:
            return [_read(r) for r in db.execute(
                "SELECT body,digest FROM approvals WHERE scope=? ORDER BY rowid DESC", (scope,))]

    def snapshot(self, scope, snapshot_id):
        _check_id(snapshot_id)
        for result in self.history(scope):
            for snap in result["snapshots"]:
                if snap["id"] == snapshot_id:
                    from .source_replay import reproduce
                    with self._database() as db:
                        raw = _verify(db, scope, snap)
                    reproduce(snap, raw)
                    return snap
        raise ValueError("Snapshot not found.")

    def raw(self, scope, snapshot_id):
        snap = self.snapshot(scope, snapshot_id)
        with self._database() as db:
            return _raw(db, scope, snap["raw_sha256"])

    def cancel(self, scope, request_id):
        args = (_check_id(scope), _check_id(request_id))
        with self._database() as db:
            row = db.execute("SELECT body,digest FROM approvals WHERE scope=? AND id=?", args).fetchone()
            if not row:
                raise ValueError("Search not found.")
            result = _read(row)
            if result["status"] == "uncertain":
                db.execute("UPDATE approvals SET cancelled=1 WHERE scope=? AND id=?", args)
                result["status"] = "cancelled"
                self._save(db, result)
            return result

    @staticmethod
    def _save(db, result):
        body = _json(result)
        args = (result["scope"], result["id"])
        db.execute("UPDATE approvals SET body=?, digest=? WHERE scope=? AND id=?",
                   (body, _hash(body.encode()), *args))

    def _persist(self, result, raw=None):
        with self._database() as db:
            if db.execute("SELECT cancelled FROM approvals WHERE scope=? AND id=?",
                          (result["scope"], result["id"])).fetchone()[0]:
                raise _Cancelled
            if raw:
                db.execute("INSERT OR IGNORE INTO captures VALUES(?,?,?)", (result["scope"], _hash(raw), raw))
            self._save(db, result)

    def _get(self, result, provider, url):
        _parse_url(url)
        if len(result["attempts"]) >= result["max_requests"]:
            raise ValueError("Request allowance exhausted")
        attempt = {"url": url, "provider": provider, "status": "uncertain", "started": _now()}
        result["attempts"].append(attempt)
        self._persist(result)  # durable dispatch boundary
        start = time.monotonic()
        try:
            mime, raw = self.transport(url, provider)
            if (mime not in TYPES[provider] or not isinstance(raw, bytes)
                    or not 1 <= len(raw) <= LIMIT):
                raise _CaptureFailure("invalid_response")
        except _CaptureFailure as exc:
            attempt.update(status="failed", error=exc.status, http_status=exc.http_status)
            raise
        finally:
            attempt.update(elapsed_ms=round((time.monotonic()-start)*1000), retrieved=_now())
        attempt.update(status="captured", sha256=_hash(raw), bytes=len(raw), mime=mime, http_status=200)
        self._persist(result, raw)
        return mime, raw, attempt

    def _freeze(self, result, lead, search):
        if search and search["grant"]["provider"] == "crossref":
            attempt = search["attempts"][0]
            text = metadata_text(lead)
            coverage = "Crossref metadata only, no article or abstract"
        else:
            mime, raw, attempt = self._get(result, "article", lead["url"])
            meta, text = extract(mime, raw)
            lead = {**lead, **meta}
            coverage = {"application/pdf": "PDF text, up to 25 pages", "text/html": "HTML text only",
                        "text/plain": "Plain text"}[mime]
        parts, truncated = passages(text)
        text = "\n".join(parts)
        snapshot = {"title": "", "publisher": "", "author": "", "published": "", "study": "",
                    **lead, "id": uuid4().hex, "text": text, "passages": parts,
                    "coverage": coverage + (", truncated" if truncated else ""),
                    "retrieved": attempt["retrieved"], "raw_sha256": attempt["sha256"],
                    "sha256": _hash(text.encode()), "mime": attempt["mime"], "origin": attempt["url"],
                    "parser": "commons-discovery/1", "duplicate_of": None}
        for previous in self.history(result["scope"]):
            for other in previous["snapshots"]:
                if (" ".join(text.casefold().split()) == " ".join(other["text"].casefold().split())
                        or snapshot["study"] and snapshot["study"].casefold() == other["study"].casefold()):
                    snapshot["duplicate_of"] = other["id"]
        result["snapshots"].append(snapshot)
        self._persist(result)

    def _execute(self, result):
        grant = result["grant"]
        if grant["action"] == "capture":
            self._freeze(result, {"url": grant["url"], "host": _parse_url(grant["url"]).hostname}, None)
            return
        if grant["action"] == "search":
            provider = grant["provider"]
            _, raw, _ = self._get(result, provider, endpoint(provider, grant["query"]))
            result["leads"], result["excluded"] = candidates(provider, raw)
            if not grant["auto"]:
                return
            search, indices = result, diverse(result["leads"])
        else:
            search = next((r for r in self.history(result["scope"]) if r["id"] == grant["search"]), None)
            if (not search or search["status"] != "complete" or search["grant"]["action"] != "search"
                    or max(grant["indices"]) >= len(search["leads"])):
                raise ValueError("Review the selected leads.")
            with self._database() as db:
                raw = _raw(db, result["scope"], search["attempts"][0]["sha256"])
            if candidates(search["grant"]["provider"], raw)[0] != search["leads"]:
                raise ValueError("Search receipt mismatch.")
            indices = grant["indices"]
            result["max_requests"] = 0 if search["grant"]["provider"] == "crossref" else len(indices)
        for index in indices:
            self._freeze(result, search["leads"][index], search)

    def run(self, scope, request_id, grant):
        args = (_check_id(scope), _check_id(request_id))
        grant = json.loads(_json(grant))  # freeze before checking, never mutate the caller
        result = {"scope": scope, "id": request_id, "grant": grant, "approved": _now(),
                  "status": "uncertain", "error": "", "leads": [], "excluded": 0,
                  "attempts": [], "snapshots": [], "max_bytes_each": LIMIT, "seconds_each": SECONDS,
                  "max_requests": 0, "cost": None}
        try:
            _grant(grant)
            if grant["action"] != "freeze":
                result["max_requests"] = 4 if grant.get("auto") and grant["provider"] == "brave" else 1
        except (KeyError, ValueError, AttributeError, TypeError):
            result.update(status="rejected", grant=None, approved=None,
                          rejected_sha256=_hash(_json(grant).encode()), error="Review the exact source permission.")
        with self._database() as db:
            row = db.execute("SELECT body,digest FROM approvals WHERE scope=? AND id=?", args).fetchone()
            if row:
                prior = _read(row)
                if (_json(prior["grant"]) != _json(result["grant"])
                        or prior.get("rejected_sha256") != result.get("rejected_sha256")):
                    raise ValueError("The request ID already covers another approval.")
                return prior
            # A new ID with the same scope still needs a new, explicit permission.
            # Link repeats without collapsing distinct outcomes or reusing consent.
            for previous in db.execute("SELECT body,digest FROM approvals WHERE scope=? ORDER BY rowid DESC",
                                       (scope,)):
                prior = _read(previous)
                if result["grant"] and _json(prior["grant"]) == _json(grant):
                    result["repeat_of"] = prior["id"]
                    break
            db.execute("INSERT INTO approvals(scope,id) VALUES(?,?)", args)
            self._save(db, result)
        if result["status"] == "rejected":
            return result
        try:
            try:
                self._execute(result)
                result.update(status="complete")
            except _CaptureFailure as exc:
                result.update(status="failed", error=exc.status)
            except (OSError, subprocess.TimeoutExpired):
                result.update(status="uncertain", error="Outcome unknown. No automatic retry.")
            except (ValueError, AssertionError, AttributeError, TypeError, KeyError, IndexError,
                    RecursionError, OverflowError):
                if not result["attempts"]:
                    result.update(status="rejected", error="Review the selected search results.")
                else:
                    result.update(status="failed", error="Cannot read this source. Check format and PDF isolation.")
            self._persist(result)
            return result
        except _Cancelled:
            with self._database() as db:
                prior = _read(db.execute("SELECT body,digest FROM approvals WHERE scope=? AND id=?",
                                         args).fetchone())
                # If a response returned after cancellation, account for its bytes
                # without admitting the content or starting a following request.
                if (prior["attempts"] and prior["attempts"][-1]["status"] == "uncertain"
                        and len(prior["attempts"]) == len(result["attempts"])):
                    attempt = result["attempts"][-1]
                    if attempt["status"] == "captured":
                        attempt["status"] = "discarded"
                    prior["attempts"][-1] = attempt
                    self._save(db, prior)
                return prior
