"""Common, offline validation of local SQLite snapshots and private archives."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
from zipfile import BadZipFile, ZIP_DEFLATED, ZIP_STORED, ZipFile
import zlib

MAX_ENTRY = 128 * 1024 * 1024
MAX_TOTAL = 1024 * 1024 * 1024
MAX_FILES = 4096


def digest(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def parse_object(data):
    def unique(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("Duplicate field in archive record")
        return obj

    def invalid(_):
        raise ValueError("Non-finite number in archive record")

    try:
        value = json.loads(data.decode("utf-8"), object_pairs_hook=unique, parse_constant=invalid)
        json.dumps(value, allow_nan=False)
    except RecursionError:
        raise ValueError("Archive record too deeply nested") from None
    if not isinstance(value, dict):
        raise ValueError("Invalid archive object")
    return value


@contextmanager
def read_bundle(source):
    """Give GUI staging and both offline importers the same corruption boundary."""
    try:
        with ZipFile(source) as archive:
            yield archive
    except (BadZipFile, zlib.error, EOFError) as exc:
        raise ValueError("Invalid or truncated compressed archive") from exc


def inventory(bundle):
    entries = bundle.infolist()
    if (len(entries) > MAX_FILES or sum(item.file_size for item in entries) > MAX_TOTAL
            or len({item.filename.casefold() for item in entries}) != len(entries)):
        raise ValueError("Duplicate records or excessive archive size")
    for item in entries:
        if (item.orig_filename != item.filename or item.flag_bits & 1
                or item.compress_type not in {ZIP_STORED, ZIP_DEFLATED}
                or item.file_size > MAX_ENTRY or item.is_dir()
                or (item.external_attr >> 16) & 0o170000 not in (0, 0o100000)):
            raise ValueError("Unsupported or oversized archive record")
    return {item.filename for item in entries}


def validate_sqlite(db, *, required):
    db.execute("PRAGMA trusted_schema=OFF")
    tables = set()
    for kind, name, sql in db.execute("SELECT type,name,sql FROM sqlite_schema"):
        if kind not in {"table", "index"} or (sql and "VIRTUAL TABLE" in sql.upper()):
            raise ValueError("Unexpected database schema object")
        if kind == "table" and not name.startswith("sqlite_"):
            tables.add(name)
    if not set(required) <= tables:
        raise ValueError("Database does not match its archive type")
    if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
        raise ValueError("Archive database integrity check failed")
    if db.execute("PRAGMA foreign_key_check").fetchone():
        raise ValueError("Archive database references are not intact")
    return tables


def local_entry(path):
    """Inspect one workspace entry before traversing it. Return false if absent."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if (stat.S_ISLNK(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError("Use regular, local workspace entries without links.")
    return True


def private_link(source, target):
    os.chmod(source, 0o600)
    os.link(source, target)


def inspect_archive(source, expected_sha256=None):
    """Identify an untrusted ZIP by a closed inventory, without extracting or opening SQLite."""
    import re
    with Path(source).open("rb") as stream:
        sha256 = hashlib.file_digest(stream, "sha256").hexdigest()
        if expected_sha256 is not None and sha256 != expected_sha256:
            raise ValueError("Archive SHA-256 mismatch")
        stream.seek(0)
        with read_bundle(stream) as bundle:
            names = inventory(bundle)
            environment = None
            if "manifest.json" in names and bundle.getinfo("manifest.json").file_size <= 1024 * 1024:
                manifest = parse_object(bundle.read("manifest.json"))
                members = names - {"manifest.json"}
                version, pins = 1, manifest
                if manifest.get("schema") == "commons-gui-backup/1":
                    from .gui.backup import validate_manifest
                    kind = "workspace"
                    pins, version = validate_manifest(manifest, names)
                    recovery = "commons-gui restore ARCHIVE --data-dir NEW_DIR --sha256 PIN"
                elif members == {"project.json", "project.sqlite"}:
                    kind = "project"
                    recovery = "commons project --db NEW_DB restore ARCHIVE"
                elif members == {"round.sqlite", "inquiry.json", "report.json", "report.md"}:
                    kind = "collective report"
                    recovery = "Inspection only. Restore a workspace backup to recover an inquiry."
                else:
                    raise ValueError("Unknown archive type")
            elif "SHA256SUMS" in names and bundle.getinfo("SHA256SUMS").file_size < 8192:
                kind, version = "replication dossier", 1
                members = names - {"SHA256SUMS"}
                base = {"brief.md", "investigation.json"}
                full = base | {"spec.json", "receipt.json", "result.json", "observations.csv", "REPLAY.txt"}
                if members not in (base, full):
                    raise ValueError("Invalid dossier layout")
                pins = {}
                for line in bundle.read("SHA256SUMS").decode("ascii").splitlines():
                    pin, sep, name = line.partition("  ")
                    if not sep or name in pins:
                        raise ValueError("Invalid dossier manifest")
                    pins[name] = pin
                recovery = "Passage records require contextual review."
                if members == full:
                    recovery = "Verify the receipt with commons_lab.analysis after inspecting the dossier."
                    if bundle.getinfo("receipt.json").file_size > 2 * 1024 * 1024:
                        raise ValueError("Oversized receipt")
                    env = parse_object(bundle.read("receipt.json"))["environment"]
                    environment = {k: env[k] for k in ("python_version", "python_implementation", "algorithm_version")}
                    if any(not isinstance(v, str) or not re.fullmatch(r"[A-Za-z0-9._/+:-]{1,100}", v)
                           for v in environment.values()):
                        raise ValueError("Invalid replay environment")
            else:
                raise ValueError("Missing or oversized manifest")
            if not isinstance(pins, dict) or not pins or set(pins) != members:
                raise ValueError("Manifest and inventory disagree")
            for name, pin in pins.items():
                with bundle.open(name) as reader:
                    if hashlib.file_digest(reader, "sha256").hexdigest() != pin:
                        raise ValueError("Archive member digest mismatch")
    return {"type": kind, "format_version": version, "sensitivity": "private",
            "authority": "none", "members_verified": len(members), "sha256": sha256,
            "external_digest_checked": expected_sha256 is not None, "receipt_environment": environment,
            "recovery": recovery, "scope": "Member hashes only. Origin, database state and content remain unchecked. "
            "Reconcile unfinished turns only in the original workspace and isolated provider profile."}


# A digest authenticates neither the sender nor the remote identifiers. Imports
# keep accounting intact, but a pending turn belongs to the original ledger.
_PENDING = {
    "project": """SELECT ticket FROM research_execution WHERE phase IN
                  ('reserved','thread_created','start_fenced','running','unknown')""",
    "planning": "SELECT action_id FROM planning_attempts WHERE outcome='unknown'",
    "collective": "SELECT id FROM attempts WHERE status='started'",
}
_MARKER = "CREATE TABLE imported_pending (identity TEXT PRIMARY KEY NOT NULL)"


def quarantine_pending(path, kind):
    """Only on verified, private staging copies before atomic publication."""
    from contextlib import closing
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("PRAGMA trusted_schema=OFF")
        pending = db.execute(_PENDING[kind]).fetchall()
        if not pending:
            return
        existing = db.execute("SELECT sql FROM sqlite_schema WHERE name='imported_pending'").fetchone()
        if existing is None:
            db.execute(_MARKER)
        elif existing[0] != _MARKER:
            raise ValueError("Unexpected imported history schema")
        db.executemany("INSERT OR IGNORE INTO imported_pending VALUES (?)", pending)
        if not all(imported_pending(db, key) for key, in pending):
            raise ValueError("Unresolved imported history could not be isolated")


def imported_pending(db, key=None):
    if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='imported_pending'").fetchone():
        return False
    if key is None:
        return bool(db.execute("SELECT 1 FROM imported_pending LIMIT 1").fetchone())
    return bool(db.execute("SELECT 1 FROM imported_pending WHERE identity=?", (key,)).fetchone())


def require_local_history(db, key=None):
    if imported_pending(db, key):
        raise ValueError("An imported attempt is unresolved. Reconcile in the original workspace "
                         "and export a new backup. No remote history was requested.")
