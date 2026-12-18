"""Installed entry point and portable archives for managed research projects."""

from __future__ import annotations

import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
from tempfile import TemporaryDirectory
from zipfile import BadZipFile, ZIP_DEFLATED, ZipFile

from .archive import MAX_ENTRY as MAX_ARCHIVE_ENTRY, digest as _digest, inventory, parse_object, private_link, read_bundle, validate_sqlite
from .codex_worker import CodexWorker, CodexWorkerError
from .project import reconcile_project, require_source_permission, run_project, start_project, verify_project
from .project_store import ProjectStore, dump, project_usage
from .store import runner_lock
from .study import _read


def _report(store, path):
    path.write_text(dump(store.export()) + "\n", encoding="utf-8", newline="\n")


def export_archive(store, output):
    output = Path(output).resolve()
    if store.path == output or output.exists():
        raise ValueError("choose a new archive path")
    with TemporaryDirectory(dir=output.parent) as directory:
        folder = Path(directory)
        database = folder / "project.sqlite"
        report = folder / "project.json"
        with closing(sqlite3.connect(database)) as copy:
            store.db.backup(copy)
        with closing(ProjectStore(database, read_only=True)) as snapshot:
            _report(snapshot, report)
        manifest = {path.name: _digest(path) for path in (database, report)}
        archive = folder / "archive.zip"
        with ZipFile(archive, "w", ZIP_DEFLATED) as bundle:
            bundle.writestr("manifest.json", dump(manifest))
            for path in (database, report):
                bundle.write(path, arcname=path.name)
        private_link(archive, output)
    return manifest


def restore_archive(source, target):
    target = Path(target).absolute()
    if target.exists() or target.is_symlink():
        raise ValueError("restore requires a new database path")
    target.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=target.parent) as directory:
        folder = Path(directory)
        with read_bundle(source) as bundle:
            names = sorted(inventory(bundle))
            if names != ["manifest.json", "project.json", "project.sqlite"]:
                raise ValueError("project archive must contain exactly the three defined records. For workspace backups use commons-gui restore")
            if bundle.getinfo("manifest.json").file_size > 4096:
                raise ValueError("archive manifest exceeds the byte bound")
            manifest = parse_object(bundle.read("manifest.json"))
            if not isinstance(manifest, dict) or set(manifest) != {"project.json", "project.sqlite"}:
                raise ValueError("invalid archive manifest")
            for name, expected in manifest.items():
                if bundle.getinfo(name).file_size > MAX_ARCHIVE_ENTRY:
                    raise ValueError("archive record exceeds the byte bound")
                with bundle.open(name) as entry, (folder / name).open("xb") as output:
                    shutil.copyfileobj(entry, output)
                if _digest(folder / name) != expected:
                    raise ValueError("archive record digest mismatch")
        database = folder / "project.sqlite"
        with closing(ProjectStore(database, read_only=True)) as snapshot:
            validate_sqlite(snapshot.db, required={"research_project", "study", "research_execution"})
            reproduced_report = folder / "reconstructed.json"
            _report(snapshot, reproduced_report)
            verify_project(snapshot.export())
        if _digest(reproduced_report) != manifest["project.json"]:
            raise ValueError("archive report does not match reconstructed SQLite state")
        from .archive import quarantine_pending
        quarantine_pending(database, "project")
        private_link(database, target)
    return manifest


def _summary(store):
    report = store.export()
    return {
        "id": report["charter"]["id"], "state": report["state"], "reason": report["reason"],
        "accounting": project_usage(report),
        "charter_sha256": report["charter_sha256"], "policy_sha256": report["policy_sha256"],
        "turns_reserved": len(report["execution"]), "turns_allowed": report["charter"]["allowance"]["turns"],
        "attempts": [
            {"assignment": item["assignment"], "state": item["state"], "ticket": item["ticket"],
             "output_sha256": item["output_digest"], "failure": item["failure"],
             "execution_phase": next((row["phase"] for row in report["execution"]
                                      if row["ticket"] == item["ticket"]), None)}
            for item in report["study"]["attempts"]
        ],
        "sources": {key: {field: row.get(field) for field in ("origin", "origin_status", "sha256", "trusted")}
                    for key, row in report["sources"].items()},
        "rounds": [{"round": row["round"], "status": row["result"]["status"]} for row in report["qualification"]],
    }


def _preflight(store, executable, codex_home):
    project, charter = store.project()
    checked = {}
    roles = {}
    with TemporaryDirectory(prefix="commons-scope-") as scope:
        with CodexWorker(executable=executable, cwd=scope, codex_home=codex_home) as worker:
            for role, settings in charter["workers"].items():
                configuration = (settings["model"], settings["effort"])
                if configuration not in checked:
                    admission = worker.preflight(*configuration)
                    worker.create_thread(*configuration)
                    checked[configuration] = admission
                roles[role] = checked[configuration]
    return {"id": charter["id"], "charter_sha256": project["digest"], "workers": roles}


def main(argv):
    parser = argparse.ArgumentParser(prog="commons project")
    parser.add_argument("--db", required=True)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("start", help="freeze charter, qualification policy and turn allowance").add_argument("charter")
    commands.add_parser("status")
    commands.add_parser("verify", help="recompute all stored qualification receipts from local evidence")
    preflight = commands.add_parser("preflight", help="check included usage and worker isolation without dispatch")
    preflight.add_argument("--codex", default="codex", help="installed Codex CLI executable")
    run = commands.add_parser("run", help="dispatch or reconcile genuine Codex workers")
    run.add_argument("--included-usage", action="store_true",
                     help="explicitly authorize turns within the registered allowance and existing included usage")
    run.add_argument("--allow-source-capture", metavar="CHARTER_SHA256",
                     help="authorize pending pinned HTTPS sources, mirrors and retries in this reviewed charter")
    run.add_argument("--codex", default="codex", help="installed Codex CLI executable")
    run.add_argument("--wait-seconds", type=int, default=900, choices=range(1, 3601), metavar="1..3600")
    run.add_argument("--checkpoint-after", type=int, help="return after this many additional accepted outputs")
    reconcile = commands.add_parser("reconcile", help="recover fenced executions without starting new turns")
    reconcile.add_argument("--codex", default="codex", help="installed Codex CLI executable")
    for action in (preflight, run, reconcile):
        action.add_argument("--codex-home", default=os.environ.get("COMMONS_CODEX_HOME"),
                            help="isolated Codex profile (or set COMMONS_CODEX_HOME)")
    for state in ("pause", "resume", "stop"):
        commands.add_parser(state).add_argument("--reason", required=True)
    commands.add_parser("export", help="write an archive containing the report and SQLite snapshot").add_argument("archive")
    commands.add_parser("restore", help="validate and reconstruct an archive into a new database").add_argument("archive")
    args = parser.parse_args(argv)
    if args.action == "run" and not args.included_usage:
        parser.error("run requires --included-usage")
    if args.action == "run" and args.checkpoint_after is not None and args.checkpoint_after < 1:
        parser.error("--checkpoint-after must be positive")
    state = None
    try:
        if args.action == "restore":
            result = restore_archive(args.archive, args.db)
        else:
            read_only = args.action in {"status", "export", "verify", "preflight"}
            with closing(ProjectStore(args.db, initialize=args.action == "start", read_only=read_only)) as store:
                if args.action == "status":
                    result = _summary(store)
                elif args.action == "verify":
                    result = {"qualification_receipts_reproduced": verify_project(store.export())}
                elif args.action == "preflight":
                    result = _preflight(store, args.codex, args.codex_home)
                elif args.action == "export":
                    result = export_archive(store, args.archive)
                elif args.action in {"pause", "resume", "stop"}:
                    state = {"pause": "paused", "resume": "ready", "stop": "stopped"}[args.action]
                    store.control(state, args.reason)
                    result = _summary(store)
                else:
                    with runner_lock(str(store.path) + ".runner.lock"):
                        if args.action == "start":
                            result = {"charter_sha256": start_project(store, _read(args.charter, 1_048_576))}
                        elif args.action == "run" and store.project()[0]["state"] != "ready":
                            state = store.project()[0]["state"]
                            result = {"run_result": state, **_summary(store)}
                        else:
                            if args.action == "run":
                                project, charter = store.project()
                                require_source_permission(charter, store.sources(), project["digest"],
                                                          args.allow_source_capture)
                            with TemporaryDirectory(prefix="commons-scope-") as scope:
                                with CodexWorker(executable=args.codex, cwd=scope, codex_home=args.codex_home) as worker:
                                    if args.action == "run":
                                        state = run_project(store, worker, wait_seconds=args.wait_seconds,
                                                            checkpoint_after=args.checkpoint_after,
                                                            allow_source_capture=args.allow_source_capture)
                                        result = {"run_result": state, **_summary(store)}
                                    else:
                                        reconciled = reconcile_project(store, worker)
                                        result = {"reconciled": reconciled, **_summary(store)}
    except (ValueError, sqlite3.Error, OSError, BadZipFile, RuntimeError, CodexWorkerError) as exc:
        message = str(exc) if isinstance(exc, (ValueError, RuntimeError, CodexWorkerError)) else "invalid archive or project storage error"
        print(f"Error: {message}", file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2))
    return 1 if state in {"blocked", "awaiting_reconciliation", "awaiting_connection"} else 0
