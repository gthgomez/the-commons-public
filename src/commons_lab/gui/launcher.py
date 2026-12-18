"""Windows-first terminal-free launcher for the Commons workspace.

The launcher owns the same data directory as the CLI, binds only loopback, keeps
one server per workspace, and never writes provider credentials.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import secrets
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from urllib import error, request
from zipfile import BadZipFile

from . import APP_NAME, APP_VERSION
from .service import Workspace
from .backup import backup, restore
from .. import planning
from ..codex_worker import CodexWorker, CodexWorkerError, isolated_profile
from ..store import acquire_runner_lock, release_runner_lock, runner_lock

LOOPBACK = "127.0.0.1"
DEFAULT_PORT = 8765
MAX_PORT_PROBES = 20


def default_data_dir():
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "TheCommons"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "TheCommons"
    base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / "the-commons"


def workspace_path(value):
    """Resolve the account-dependent default only if the user omitted a path."""
    return (default_data_dir() if value is None else Path(value)).expanduser().absolute()


def _runtime_path(data_dir):
    return Path(data_dir) / "runtime.json"


def _write_runtime(data_dir, value):
    path = _runtime_path(data_dir)
    temporary = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    data = json.dumps(value, indent=2, sort_keys=True) + "\n"
    with temporary.open("w", encoding="utf-8", newline="\n") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    try:
        os.chmod(temporary, 0o600)
    except OSError:
        pass
    os.replace(temporary, path)


def _read_runtime(data_dir):
    try:
        return json.loads(_runtime_path(data_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _control(data_dir, method, route, *, body=None, timeout=5):
    runtime = _read_runtime(data_dir)
    if not runtime:
        raise RuntimeError("The Commons is not running in this data directory.")
    url = f"http://{LOOPBACK}:{int(runtime['port'])}{route}"
    data = json.dumps(body).encode() if body is not None else None
    headers = {"X-Commons-Control": runtime["control_token"],
               "Content-Type": "application/json" if data is not None else "text/plain"}
    req = request.Request(url, data=data, method=method, headers=headers)
    with request.urlopen(req, timeout=timeout) as response:
        return json.load(response)


def _port_available(port):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind((LOOPBACK, port))
        except OSError:
            return False
    return True


def _choose_port(preferred):
    for offset in range(MAX_PORT_PROBES):
        port = preferred + offset
        if _port_available(port):
            return port
    raise RuntimeError("No free loopback port was found near the requested port.")


def _open_browser_when_ready(data_dir, *, no_browser=False):
    if no_browser:
        return

    def worker():
        for _ in range(60):
            try:
                _control(data_dir, "GET", "/api/control/status", timeout=2)
                break
            except (OSError, error.URLError, RuntimeError, ValueError):
                time.sleep(0.25)
        try:
            value = _control(data_dir, "POST", "/api/control/bootstrap")
            import webbrowser
            webbrowser.open(value["url"])
        except (OSError, error.URLError, RuntimeError, ValueError, KeyError):
            print("Open the workspace with: commons-gui open", file=sys.stderr)

    threading.Thread(target=worker, name="commons-open-browser", daemon=True).start()


def serve(data_dir, *, port=DEFAULT_PORT, no_browser=False, log_level="warning"):
    data_dir = Path(data_dir).expanduser().resolve()
    data_dir.mkdir(parents=True, exist_ok=True)
    try:
        lock = acquire_runner_lock(data_dir / "server.lock")
    except RuntimeError:
        runtime = _read_runtime(data_dir)
        if runtime:
            try:
                _control(data_dir, "GET", "/api/control/status")
            except (OSError, error.URLError, RuntimeError, ValueError):
                pass
            else:
                if not no_browser:
                    _open_browser_when_ready(data_dir)
                print(f"The Commons is already running at http://{LOOPBACK}:{runtime['port']}/")
                return 0
        print("Another Commons launcher holds the server lock but is not responding.", file=sys.stderr)
        return 2
    runtime = None
    try:
        import uvicorn
        from .app import create_app

        workspace = Workspace(data_dir)
        chosen = _choose_port(port)
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((LOOPBACK, chosen))
        sock.listen(2048)
        origin = f"http://{LOOPBACK}:{chosen}"
        allowed_hosts = {f"{LOOPBACK}:{chosen}", f"localhost:{chosen}"}
        allowed_origins = {origin, f"http://localhost:{chosen}"}
        if chosen == 80:
            allowed_hosts |= {LOOPBACK, "localhost"}
            allowed_origins |= {f"http://{LOOPBACK}", "http://localhost"}
        control_token = secrets.token_urlsafe(32)
        try:
            bootstrap_limit = int(os.environ.get("COMMONS_BOOTSTRAP_LIMIT", "20"))
        except ValueError:
            bootstrap_limit = 20
        if bootstrap_limit < 1:
            bootstrap_limit = 20
        runtime = {
            "schema": "commons-gui-runtime/1",
            "app": APP_NAME,
            "version": APP_VERSION,
            "pid": os.getpid(),
            "port": chosen,
            "url": origin,
            "instance_id": workspace.instance["id"],
            "control_token": control_token,
            "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        app = create_app(workspace, allowed_hosts=allowed_hosts,
                         allowed_origins=allowed_origins, control_token=control_token,
                         secure_cookie=False, bootstrap_limit=bootstrap_limit)
        _write_runtime(data_dir, runtime)
        config = uvicorn.Config(app, host=LOOPBACK, port=chosen, log_level=log_level,
                                access_log=False, server_header=False, date_header=False)
        server = uvicorn.Server(config)
        app.state.server = server

        def shutdown():
            server.should_exit = True

        app.state.shutdown_callback = shutdown
        _open_browser_when_ready(data_dir, no_browser=no_browser)
        try:
            server.run(sockets=[sock])
        finally:
            sock.close()
        return 0
    finally:
        if runtime:
            try:
                current = _read_runtime(data_dir)
                if current and current.get("pid") == os.getpid():
                    _runtime_path(data_dir).unlink(missing_ok=True)
            except OSError:
                pass
        release_runner_lock(lock)


def open_workspace(data_dir, *, no_browser=False):
    data_dir = Path(data_dir).expanduser().resolve()
    runtime = _read_runtime(data_dir)
    if runtime:
        try:
            _control(data_dir, "GET", "/api/control/status", timeout=3)
        except (OSError, error.URLError, RuntimeError, ValueError):
            runtime = None
    if not runtime:
        # Start a detached server, then open it.
        command = [sys.executable, "-m", "commons_lab.gui.launcher", "serve",
                   "--data-dir", str(data_dir), "--no-browser"]
        creation = 0
        if os.name == "nt":
            creation = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
        subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, close_fds=True,
                         creationflags=creation)
        for _ in range(60):
            runtime = _read_runtime(data_dir)
            if runtime:
                try:
                    _control(data_dir, "GET", "/api/control/status", timeout=2)
                    break
                except (OSError, error.URLError, RuntimeError, ValueError):
                    pass
            time.sleep(0.25)
        else:
            raise RuntimeError("The local server did not start.")
    if no_browser:
        print(runtime["url"])
        return 0
    value = _control(data_dir, "POST", "/api/control/bootstrap")
    import webbrowser
    webbrowser.open(value["url"])
    print(value["url"])
    return 0


def status(data_dir):
    print(json.dumps(_control(Path(data_dir), "GET", "/api/control/status"), indent=2))
    return 0


def stop(data_dir):
    try:
        result = _control(Path(data_dir), "POST", "/api/control/shutdown")
    except (OSError, error.URLError, RuntimeError, ValueError) as exc:
        print(f"The Commons is not running: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2))
    return 0


def doctor(data_dir):
    workspace = Workspace(Path(data_dir), recover=False)
    result = workspace.diagnostics()
    result["codex"]["version"] = workspace.codex_version()
    result["demo_available"] = workspace._demo_path().is_file()
    print(json.dumps(result, indent=2))
    return 0


def reconcile_plan(data_dir, draft_id, action_id=None):
    """Read one fenced turn. Never import its text into a potentially edited draft."""
    def summary():
        fields = ("action_id", "version", "outcome", "usage", "charge", "started_at", "finished_at")
        return [{k: row[k] for k in fields} for row in planning.history(data_dir, draft_id)]

    if action_id is None:
        return {"attempts": summary(), "history_read": False}
    if not (data_dir / "planning.sqlite").is_file():
        raise ValueError("No planning ledger in the selected workspace.")
    # A GUI session might still be applying its response. Serialize recovery
    # with startup so a late settlement cannot race the original supervisor.
    with runner_lock(data_dir / "server.lock"):
        action = next((r for r in planning.history(data_dir, draft_id)
                       if r["action_id"] == action_id), None)
        if not action or action["outcome"] != "unknown" or not action.get("remote_id"):
            raise ValueError("Choose a single unresolved action with a recorded worker thread.")
        from contextlib import closing
        from ..archive import require_local_history
        with closing(sqlite3.connect(data_dir / "planning.sqlite")) as db:
            require_local_history(db, action_id)
        workspace = Workspace(data_dir, recover=False)
        home, executable = workspace.settings()["codex_home"], workspace.find_codex()
        home = isolated_profile(home)
        if planning.profile_digest(home, executable) != action.get("profile_sha256"):
            raise ValueError("Reconciliation requires the original isolated profile and executable.")
        from tempfile import TemporaryDirectory
        try:
            with TemporaryDirectory(prefix="commons-planning-history-") as scope:
                with CodexWorker(cwd=scope, codex_home=home, executable=executable) as worker:
                    result = worker.reconcile(action["remote_id"], action.get("turn_id"))
        except (CodexWorkerError, OSError):
            raise ValueError("Provider history unavailable. The attempt remains unresolved.") from None
        terminal = {"completed": "completed_unapplied", "cancelled": "cancelled",
                    "retryable_failure": "failed", "permanent_failure": "failed", "capture_failed": "invalid"}
        if (result.thread_id != action["remote_id"] or not result.turn_id
                or action.get("turn_id") not in {None, result.turn_id} or result.state not in terminal):
            raise ValueError("History did not confirm this turn. The attempt remains unresolved.")
        planning.settle(data_dir, action_id, terminal[result.state], result.usage,
                        result.thread_id, turn_id=result.turn_id)
        return {"attempts": summary(), "history_read": True, "draft_changed": False,
                "notice": "Recorded provider status and usage only. Review the draft before starting work."}


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if os.name != "nt":
        os.umask(0o077)
    parser = argparse.ArgumentParser(prog="commons-gui",
                                     description="Open The Commons local research workspace")
    parser.add_argument("--data-dir")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--data-dir", default=argparse.SUPPRESS)
    sub = parser.add_subparsers(dest="command")
    serve_parser = sub.add_parser("serve", parents=[common],
                                  help="run the local server in the foreground")
    serve_parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    serve_parser.add_argument("--no-browser", action="store_true")
    open_parser = sub.add_parser("open", parents=[common], help="open or start the workspace")
    open_parser.add_argument("--no-browser", action="store_true")
    sub.add_parser("status", parents=[common])
    sub.add_parser("stop", parents=[common])
    sub.add_parser("doctor", parents=[common])
    backup_parser = sub.add_parser("backup", parents=[common],
                                   help="write a validated local backup archive")
    backup_parser.add_argument("--output", required=True)
    info = sub.add_parser("inspect-archive", parents=[common], help="identify a private ZIP and verify member hashes offline")
    info.add_argument("archive")
    info.add_argument("--sha256", help="separately retained SHA-256 of the full ZIP")
    restore_parser = sub.add_parser("restore", parents=[common],
                                    help="verify a private backup and restore to a new --data-dir")
    restore_parser.add_argument("archive")
    restore_parser.add_argument("--sha256", help="separately retained digest of the complete ZIP")
    plan = sub.add_parser("reconcile-plan", parents=[common],
                          help="list local planning charges, or check one worker's history with the GUI stopped")
    plan.add_argument("draft_id")
    plan.add_argument("--action", help="explicitly read provider history for this unresolved action ID")
    args = parser.parse_args(argv)
    try:
        if args.command == "inspect-archive":
            from ..archive import inspect_archive
            print(json.dumps(inspect_archive(args.archive, args.sha256), indent=2))
            return 0
        data_dir = workspace_path(args.data_dir)
        if args.command == "serve":
            return serve(data_dir, port=args.port, no_browser=args.no_browser)
        if args.command in (None, "open"):
            return open_workspace(data_dir, no_browser=getattr(args, "no_browser", False))
        if args.command == "status":
            return status(data_dir)
        if args.command == "stop":
            return stop(data_dir)
        if args.command == "doctor":
            return doctor(data_dir)
        if args.command == "reconcile-plan":
            print(json.dumps(reconcile_plan(data_dir, args.draft_id, args.action), indent=2))
            return 0
        if args.command == "backup":
            print(json.dumps(backup(data_dir, args.output), indent=2))
            return 0
        if args.command == "restore":
            print(json.dumps(restore(args.archive, data_dir, expected_sha256=args.sha256), indent=2))
            return 0
    except (BadZipFile, sqlite3.Error, TypeError, KeyError):
        print("Error: Invalid archive or unavailable local storage.", file=sys.stderr)
        return 2
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
