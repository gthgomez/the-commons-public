"""Private, offline workspace snapshots. No runtime or provider authority transfers."""
from __future__ import annotations

from collections import Counter
from contextlib import ExitStack, closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import sqlite3
from tempfile import TemporaryDirectory
import time
from zipfile import BadZipFile, ZIP_DEFLATED, ZipFile

from ..archive import (
    MAX_ENTRY, MAX_FILES, MAX_TOTAL, digest, inventory, local_entry, parse_object, private_link,
    read_bundle, validate_sqlite,
)
from ..collective_workspace import CollectiveWorkspace, INQUIRY_SCHEMA, RUN_SCHEMA, _clean_participants
from ..planning import validate_database as validate_planning
from ..project import verify_project
from ..project_store import ProjectStore
from ..schema import validate_artifact
from ..store import CommonsStore
from . import APP_VERSION, GUI_SCHEMA
from .charter import sanitize_draft
from .service import safe_path_id

SCHEMA = "commons-gui-backup/1"
FORMAT = 2  # additive metadata over the original schema's path -> SHA-256 map
EXCLUSIONS = [
    "provider profiles, credentials, host paths and executable settings",
    "approvals, preflights and session tokens",
    "locks, logs, staging, caches and previous backups",
    "files outside the workspace, including unregistered originals",
]
NOTICE = ("Private, unencrypted backup. Includes original material and may contain sealed proposals. "
          "Only restore your own trusted backups. Verify the archive SHA-256 separately. "
          "No execution permission transfers. Reconcile unresolved provider attempts in the original workspace before backup.")
_PATTERNS = (
    "recovery/*.sqlite", "projects/*.sqlite", "demo/*.sqlite", "drafts/*.json", "collective/*.sqlite",
    "collective/*.json", "runs/run-*.json", "runs/history/run-*.json",
    "collective/runs/run-*.json", "collective/runs/history/run-*.json",
    "settings.json", "instance.json", "planning.sqlite", "workbench.sqlite", "discovery.sqlite",
)
_ALLOWED = re.compile(
    r"(?:recovery/r[0-9a-f]{32}\.sqlite|projects/[a-zA-Z0-9_.-]+\.sqlite|demo/(?:collective-)?demo-v1\.sqlite|"
    r"drafts/[a-zA-Z0-9_.-]+\.json|collective/col-[a-z0-9_-]+\.(?:json|sqlite)|"
    r"(?:collective/)?runs/(?:history/)?run-[A-Za-z0-9_.-]+\.json|"
    r"settings\.json|instance\.json|planning\.sqlite|workbench\.sqlite|discovery\.sqlite)"
)


def _safe_name(name):
    if not isinstance(name, str) or not _ALLOWED.fullmatch(name) or not safe_path_id(Path(name).stem):
        raise ValueError("Unsupported path in workspace backup")
    return name


def _check_size(files):
    if (not files or len(files) >= MAX_FILES or any(n > MAX_ENTRY for n in files)
            or sum(files) > MAX_TOTAL - 1024 * 1024):
        raise ValueError("Empty or oversized workspace backup")


def _sources(root):
    if not root.is_dir():
        raise ValueError("Choose an existing workspace directory")
    sources = {}
    for pattern in _PATTERNS:
        # The allowlist has literal directories. Inspect each before globbing files.
        if not all(local_entry(root / parent) for parent in reversed(Path(pattern).parents)):
            continue
        for src in root.glob(pattern):
            relative = src.relative_to(root)
            name = _safe_name(relative.as_posix())
            if not local_entry(src) or not src.is_file():
                raise ValueError("Workspace backup requires regular, local files")
            info = src.stat()
            sources[name] = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
    _check_size([v[2] for v in sources.values()])
    return sources


def _record(name, data):
    """Remove machine-local authority both on capture and on legacy restore."""
    value = parse_object(data)
    stem = Path(name).stem
    if name == "settings.json":
        return {k: v for k, v in value.items() if k in {
            "investigator_model", "investigator_effort", "reviewer_model", "reviewer_effort"}
                and isinstance(v, str) and re.fullmatch(r"[a-zA-Z0-9_./:-]{1,128}", v)}
    if name == "instance.json":
        if value.get("schema") != GUI_SCHEMA:
            raise ValueError("Unknown workspace version")
        return {k: value[k] for k in ("schema", "id", "created_at", "app_version") if k in value}
    if "runs/" in name:
        collective = name.startswith("collective/")
        owner = value.get("inquiry_id" if collective else "project_id")
        # Older GUI versions omitted the schema when stopping an idle project.
        if (not collective and "schema" not in value and value.get("state") == "stopped"
                and value.get("stop_requested") is True and value.get("worker") in ("live", "demo")):
            value["schema"] = "commons-gui-run/1"
        if (value.get("schema") != (RUN_SCHEMA if collective else "commons-gui-run/1")
                or not safe_path_id(owner) or not safe_path_id(value.get("id"))
                or stem != (value["id"] if "/history/" in name else f"run-{owner}")):
            raise ValueError("Run identity does not match the archive")
        value["pid"] = None
        value["idempotency_key"] = None
        return value
    if value.get("id") != stem or type(value.get("version")) is not int or value["version"] < 1:
        raise ValueError("Descriptor identity or version mismatch")
    value.update(approved=None, preflight=None)
    if name.startswith("drafts/"):
        value.update(planning_authorized=False, consent=None)
        if not safe_path_id(value.get("planned_project_id")):
            raise ValueError("Invalid planned project identity")
        return sanitize_draft(value)
    if "evidence" in value:
        from ..collective_evidence import validate_packet
        validate_packet(value.get("evidence"))
    peers = _clean_participants(value.get("participants"))
    if (value.get("schema") != INQUIRY_SCHEMA or value.get("mode") != "live"
            or value.get("web_search") is not False or peers != value["participants"]
            or type(value.get("max_calls")) is not int or not 3 * len(peers) <= value["max_calls"] <= 24
            or not all(isinstance(value.get(k), str) and value[k].strip()
                       for k in ("charter", "question", "title"))):
        raise ValueError("Invalid collective descriptor")
    return value


def _json(value):
    return (json.dumps(value, ensure_ascii=True, indent=2, sort_keys=True) + "\n").encode()


def _check_actions(store, row, peers, artifacts, attempts):
    """Check both sides of the durable accounting and artifact relationship."""
    models = {p["id"]: p["model"] for p in peers}
    order = list(models)
    proposals = {a["author"]: a["id"] for a in artifacts if a["kind"] == "proposal"}
    by_id = {a["id"]: (a["author"], a["kind"]) for a in artifacts}
    successful = {}
    expected_events = Counter()

    def target(kind, author):
        if kind == "proposal":
            return None
        if kind not in {"critique", "finding"} or len(proposals) != len(models):
            raise ValueError("Unexpected phase or incomplete proposal barrier")
        # Inventory permits a single round per GUI ledger. First rotation is one.
        owner = order[(order.index(author) + 1) % len(order)] if kind == "critique" else author
        return proposals[owner]

    for art in artifacts:
        validate_artifact(art["kind"], parse_object(art["payload_json"].encode()))
        if art["target"] != target(art["kind"], art["author"]):
            raise ValueError("Incorrect collective artifact target")
    for attempt in attempts:
        aid, author, phase = attempt["id"], attempt["author"], attempt["phase"]
        state, linked = attempt["status"], attempt.get("artifact_id")
        expected_target = target(phase, author)
        if (attempt["model"] != models[author] or state not in {"started", "completed", "failed"}
                or bool(attempt["completed_at"]) != (state != "started")
                or (state == "completed") != (linked is not None)
                or linked in successful or attempt.get("turn_id") and not attempt.get("thread_id")):
            raise ValueError("Invalid collective attempt or artifact accounting")
        expected_events[("call_started", aid, author, phase)] += 1
        if state == "completed":
            successful[linked] = (author, phase)
        if state != "started":
            expected_events[("call_finished" if linked else "call_failed", aid, linked)] += 1
        if attempt.get("dispatch"):
            dispatch = parse_object(attempt["dispatch"].encode())
            if (dispatch.get("schema") != "commons-dispatch/1" or dispatch.get("purpose") != phase
                    or dispatch.get("target") != expected_target or dispatch.get("web_search") is not False
                    or dispatch.get("max_calls") != row["max_calls"]
                    or dispatch.get("charter_sha256") != hashlib.sha256(row["charter"].encode()).hexdigest()
                    or row.get("input_identity") and
                    dispatch.get("grant", {}).get("config_sha256") != row["input_identity"]):
                raise ValueError("Inconsistent collective dispatch")
        elif row.get("input_identity"):
            raise ValueError("Missing collective dispatch")
    observed_events = Counter()
    for event, raw in store.conn.execute("SELECT event_type,detail_json FROM events WHERE round_id=?",
                                          (row["id"],)):
        detail = parse_object(raw.encode())
        if event == "call_started":
            observed_events[(event, detail["attempt_id"], detail["author"], detail["phase"])] += 1
        elif event in {"call_failed", "call_finished"}:
            observed_events[(event, detail["attempt_id"], detail.get("artifact_id"))] += 1
    if successful != by_id or expected_events != observed_events:
        raise ValueError("Collective attempts, artifacts and events disagree")


def _collective(path, descriptor):
    with CommonsStore(path, read_only=True) as store:
        validate_sqlite(store.conn, required={"rounds", "artifacts", "attempts", "events"})
        row = store.latest_round()
        if not row or store.conn.execute("SELECT count(*) FROM rounds").fetchone()[0] != 1:
            raise ValueError("Invalid collective ledger")
        peers = json.loads(row["agents_json"])
        if descriptor is not None:
            agents = [{k: v for k, v in peer.items() if k != "effort"} for peer in descriptor["participants"]]
            if (agents != peers or row["charter"] != descriptor["charter"]
                    or row["mode"] != "live" or row["max_calls"] != descriptor["max_calls"]
                    or row.get("web_search") != 0
                    or descriptor.get("evidence") and not row.get("input_identity")
                    or row.get("input_identity") not in {None, CollectiveWorkspace._config_hash(descriptor)}):
                raise ValueError("Collective ledger and descriptor disagree")
        elif row["mode"] != "demo":
            raise ValueError("Invalid sample ledger")
        expected = {peer["id"] for peer in peers}
        artifacts = store.artifacts(row["id"])
        proposals = {a["author"] for a in artifacts if a["kind"] == "proposal"}
        sealed = expected != proposals
        attempts = store.attempts(row["id"])
        if (not expected or len(expected) != len(peers) or len(attempts) > row["max_calls"]
                or len({(a["author"], a["kind"]) for a in artifacts}) != len(artifacts)
                or any(a["author"] not in expected for a in artifacts + attempts)
                or sealed and any(a["kind"] != "proposal" for a in artifacts)
                or row["status"] == "completed" and (sealed or len(artifacts) != 3 * len(peers))):
            raise ValueError("Collective proposal barrier or allowance is inconsistent")
        _check_actions(store, row, peers, artifacts, attempts)
        return {"status": row["status"], "sealed": sealed, "attempts": len(attempts),
                "unknown": sum(a["status"] == "started" for a in attempts)}


def _validate(stage, files):
    visibility = {}
    for name in sorted(files):
        path = stage / name
        if name.endswith(".json"):
            value = _record(name, path.read_bytes())
            if name.startswith("drafts/") and value.get("project_id"):
                if f"projects/{value['project_id']}.sqlite" not in files:
                    raise ValueError("A started draft is missing its project ledger")
            if "runs/" in name:
                collective = name.startswith("collective/")
                owner = value["inquiry_id" if collective else "project_id"]
                ledger = ("collective" if collective else "projects") + f"/{owner}.sqlite"
                if not collective and owner == "demo-sensor-calibration":
                    ledger = "demo/demo-v1.sqlite"
                # A pause, stop or failed launch may precede round creation.
                before_round = (collective and f"collective/{owner}.json" in files
                                and not value.get("round_id") and value.get("calls") == 0
                                and (value.get("stage"), value.get("state")) in {
                                    ("control", "paused"), ("control", "stopped"),
                                    ("planning", "launching"), ("planning", "interrupted"),
                                    ("planning", "failed"), ("planning", "blocked")})
                if ledger not in files and not before_round:
                    raise ValueError("A run is missing its ledger")
        elif name.startswith("recovery/"):
            from ..recovery import journal, lab
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
                validate_sqlite(db, required={"history"})
                objects = db.execute("SELECT sql FROM sqlite_schema").fetchall()
                if objects != [(journal.TABLE,)]:
                    raise ValueError("Unexpected structure in the research journal")
            lab.get(stage, path.stem)  # Check the chain and replay all actions, including pending work.
        elif name in {"planning.sqlite", "workbench.sqlite", "discovery.sqlite"}:
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
                if name == "discovery.sqlite":
                    from ..discovery import validate_database as validate_discovery
                    validate_discovery(db)
                elif name == "planning.sqlite":
                    validate_sqlite(db, required={"planning_attempts"})
                    validate_planning(db)
                else:
                    from ..workbench import validate_database
                    validate_sqlite(db, required={"investigations"})
                    validate_database(db)
        elif name.startswith("collective/"):
            descriptor = path.with_suffix(".json")
            if descriptor.relative_to(stage).as_posix() not in files:
                raise ValueError("Missing collective inquiry descriptor")
            visibility[name] = _collective(path, _record(descriptor.relative_to(stage).as_posix(),
                                                          descriptor.read_bytes()))
        elif name.startswith("demo/collective-"):
            visibility[name] = _collective(path, None)
        else:
            with closing(ProjectStore(path, read_only=True)) as project:
                validate_sqlite(project.db, required={"research_project", "research_execution", "study"})
                export = project.export()
                expected_id = "demo-sensor-calibration" if name.startswith("demo/") else path.stem
                if (export["charter"]["id"] != expected_id
                        or name.startswith("demo/") and export["charter"].get("mode") != "demo"):
                    raise ValueError("Project identity does not match its archived path")
                verify_project(export)
    return visibility


def _snapshot(root, stage):
    # Capture one consistent interval. Never copy a live database file directly.
    sources = _sources(root)
    with ExitStack() as stack:
        readers = {}
        for name in sources:
            if name.endswith(".sqlite"):
                db = stack.enter_context(closing(sqlite3.connect((root / name).as_uri() + "?mode=ro",
                                                                  uri=True, timeout=2)))
                readers[name] = (db, db.execute("PRAGMA data_version").fetchone())
        for name in sources:
            source, target = root / name, stage / name
            target.parent.mkdir(parents=True, exist_ok=True)
            if name in readers:
                deadline = time.monotonic() + 15

                def progress(status, remaining, count):
                    if time.monotonic() > deadline:
                        raise ValueError("Backup snapshot timed out. Pause writers and retry.")

                with closing(sqlite3.connect(target)) as dest:
                    readers[name][0].backup(dest, pages=128, progress=progress)
                    dest.execute("PRAGMA journal_mode=DELETE")
            else:
                target.write_bytes(_json(_record(name, source.read_bytes())))
        if (_sources(root) != sources or any(ver != db.execute("PRAGMA data_version").fetchone()
                                            for db, ver in readers.values())):
            raise ValueError("The workspace changed during backup. Pause writers and retry.")
    _check_size([(stage / name).stat().st_size for name in sources])
    return {name: digest(stage / name) for name in sources}


def backup(data_dir, output):
    root = Path(data_dir).expanduser().resolve()
    output = Path(output).expanduser().absolute()
    if output.exists() or output.is_symlink():
        raise ValueError("Choose a new backup path")
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".commons-backup-", dir=output.parent) as folder:
        stage = Path(folder).resolve()
        files = _snapshot(root, stage)
        meta = {
            "schema": SCHEMA, "format_version": FORMAT, "app_version": APP_VERSION,
            "created_at": datetime.now(timezone.utc).isoformat(), "python": platform.python_version(),
            "sensitivity": "private", "authority": "none", "exclusions": EXCLUSIONS,
            "notice": NOTICE, "collectives": _validate(stage, files),
            "files": files, "databases": sum(n.endswith(".sqlite") for n in files),
        }
        archive = stage / "backup.zip"
        with ZipFile(archive, "x", ZIP_DEFLATED) as bundle:
            bundle.writestr("manifest.json", _json(meta))
            for name in sorted(files):
                bundle.write(stage / name, name)
        with read_bundle(archive) as bundle:
            inventory(bundle)
            if bundle.testzip() is not None:
                raise ValueError("Backup verification failed")
        private_link(archive, output)
    return {"output": str(output), "sha256": digest(output), "files": len(files),
            "databases": meta["databases"], "notice": NOTICE, "collectives": meta["collectives"]}


def validate_manifest(manifest, names):
    files = manifest.get("files")
    version = manifest.get("format_version", 1)
    if (manifest.get("schema") != SCHEMA or type(version) is not int or version not in (1, FORMAT)
            or not isinstance(files, dict) or not files or set(files) != names - {"manifest.json"}
            or type(manifest.get("databases")) is not int
            or manifest["databases"] != sum(n.endswith(".sqlite") for n in files)):
        raise ValueError("Invalid workspace backup type, format or inventory")
    if version == FORMAT:
        if (manifest.get("sensitivity") != "private" or manifest.get("authority") != "none"
                or manifest.get("exclusions") != EXCLUSIONS):
            raise ValueError("Unexpected workspace sensitivity, exclusions or permission")
    elif any(n.startswith(("collective/", "runs/", "recovery/")) or n in {"workbench.sqlite", "planning.sqlite", "discovery.sqlite"}
             for n in files):
        raise ValueError("Legacy backup cannot include new record types")
    for name in files:
        _safe_name(name)
    return files, version


def restore(source, data_dir, *, expected_sha256=None):
    """Verify a private snapshot offline before publishing it to a fresh directory."""
    target = Path(data_dir).expanduser().absolute()
    if target.exists() or target.is_symlink():
        raise ValueError("Restore requires a new data directory")
    target.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".commons-restore-", dir=target.parent) as folder:
        stage = Path(folder).resolve() / "data"
        stage.mkdir(mode=0o700)
        with Path(source).open("rb") as stream:
            sha256 = hashlib.file_digest(stream, "sha256").hexdigest()
            if expected_sha256 is not None and sha256 != expected_sha256:
                raise ValueError("Workspace backup SHA-256 mismatch")
            stream.seek(0)
            with read_bundle(stream) as bundle:
                names = inventory(bundle)
                if "manifest.json" not in names or bundle.getinfo("manifest.json").file_size > 1024 * 1024:
                    raise ValueError("Missing or oversized backup manifest")
                manifest = parse_object(bundle.read("manifest.json"))
                files, version = validate_manifest(manifest, names)
                for name, expected in files.items():
                    path = stage / _safe_name(name)
                    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                    with path.open("xb") as writer, bundle.open(name) as reader:
                        while data := reader.read(262144):
                            writer.write(data)
                    os.chmod(path, 0o600)
                    if digest(path) != expected:
                        raise ValueError("Workspace record digest mismatch")
        visibility = _validate(stage, files)
        if version == FORMAT and visibility != manifest.get("collectives"):
            raise ValueError("Collective visibility does not match the manifest")
        from ..archive import quarantine_pending
        for name in files:
            if name == "planning.sqlite":
                quarantine_pending(stage / name, "planning")
            elif name == "demo/demo-v1.sqlite" or name.startswith("projects/") and name.endswith(".sqlite"):
                quarantine_pending(stage / name, "project")
            elif name.startswith("collective/") and name.endswith(".sqlite"):
                quarantine_pending(stage / name, "collective")
            elif name == "instance.json":
                (stage / name).unlink()  # A restored server always gets a new local identity.
            elif name.endswith(".json"):
                path = stage / name
                value = _record(name, path.read_bytes())
                if "runs/" in name and value.get("state") in {"running", "launching", "pausing", "stopping"}:
                    value.update(state="interrupted", error="Restore interrupted the original supervisor.")
                path.write_bytes(_json(value))
        if target.exists() or target.is_symlink():
            raise ValueError("Restore requires a new data directory")
        stage.rename(target)
    return {"restored": str(target), "files_verified": len(files), "sha256": sha256, "authority": "none",
            "notice": NOTICE, "collectives": visibility,
            "legacy_warning": "Legacy backups can omit collective research." if version == 1 else None}
