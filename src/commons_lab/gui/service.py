"""Application services shared by the local GUI and its tests.

One research authority: every mutation goes through the existing
``ProjectStore`` and ``CodexWorker`` contracts. This module adds operational
records (drafts, run heartbeats, upload staging) around that authority; it does
not create a second state machine or a second database of research truth.
"""

from __future__ import annotations

from contextlib import closing
from collections import deque
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory, TemporaryFile
import threading
import time
from uuid import uuid4
from zipfile import BadZipFile

from ..collective_evidence import quotation_checks
from ..codex_worker import (
    CodexOutcome, CodexUnavailable, CodexWorker, CodexWorkerError, _launcher_command, isolated_profile,
)
from ..collective_workspace import CollectiveWorkspace
from ..project import parse_output, reconcile_project, require_source_permission, run_project, start_project, verify_project
from ..project_cli import export_archive, restore_archive
from ..project_store import ProjectStore, dump, parse_charter
from ..study import _id
from ..store import acquire_runner_lock, release_runner_lock
from . import APP_VERSION, GUI_SCHEMA
from .charter import (
    DEFAULT_ALLOWANCE, DRAFT_SCHEMA, EXPLORATORY_POLICY, build_charter,
    make_draft_payload, sanitize_draft, title_from_question, validate_allowance,
)
from .demo import DemoWorker, ensure_demo, ensure_demo_collective
from .errors import GuiError, conflict, not_found
from .intake import (
    DEPTHS, PlanError, allowance_for_depth, compose_charter, provisional_plan,
    prompt_hash, sanitize_attachments, sanitize_existing_plan, sanitize_plan,
    synthesize_plan, validate_depth,
)
from .. import planning
from ..markdown import literal
from ..project_store import project_usage
from . import plans
from .intake import material_manifest
from .models import catalog_models, choose_model

MAX_UPLOAD = 128 * 1024 * 1024
PREFLIGHT_TTL = timedelta(minutes=15)
ID_PATTERN = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.:/-]{0,127}")
SAFE_PATH_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
RESERVED_WINDOWS_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}
TOKEN_PATTERN = re.compile(r"[a-f0-9]{32}")


def safe_path_id(value):
    return (isinstance(value, str) and SAFE_PATH_ID.fullmatch(value) is not None
            and value.split(".")[0].upper() not in RESERVED_WINDOWS_NAMES)
SETTINGS_KEYS = {
    "codex_executable", "codex_home", "investigator_model", "investigator_effort",
    "reviewer_model", "reviewer_effort",
}
DEFAULT_SETTINGS = {
    "codex_executable": None,
    "codex_home": None,
    "investigator_model": "gpt-6-luna",
    "investigator_effort": "low",
    "reviewer_model": "gpt-6-luna",
    "reviewer_effort": "low",
}
TERMINAL_RUN_STATES = {"completed", "exhausted", "stopped", "blocked", "failed",
                       "interrupted", "needs_reconciliation", "awaiting_connection", "paused"}
ACTIVE_RUN_STATES = {"launching", "running", "pausing", "stopping"}


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _later(minutes=PREFLIGHT_TTL):
    return (datetime.now(timezone.utc) + minutes).isoformat(timespec="milliseconds")


def _expired(iso):
    try:
        return datetime.fromisoformat(iso) <= datetime.now(timezone.utc)
    except (TypeError, ValueError):
        return True


def _sha256(data):
    return hashlib.sha256(data).hexdigest()


class Workspace:
    """A local, single-user workspace rooted at an owner-controlled data dir."""

    def __init__(self, data_dir, *, codex_executable=None, recover=True):
        self.data_dir = Path(data_dir).expanduser().resolve()
        self._io_lock = threading.RLock()
        self.projects_dir = self.data_dir / "projects"
        self.drafts_dir = self.data_dir / "drafts"
        self.runs_dir = self.data_dir / "runs"
        self.staging_dir = self.data_dir / "staging"
        self.backups_dir = self.data_dir / "backups"
        for folder in (self.data_dir, self.projects_dir, self.drafts_dir, self.runs_dir,
                       self.staging_dir, self.backups_dir, self.runs_dir / "history"):
            folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.instance = self._load_instance()
        self._settings = self._load_settings(codex_executable)
        self._lock = threading.RLock()
        self._run_lock = threading.RLock()
        self._active = {}
        self._logins = {}
        self._version_cache = None
        self._codex_cache = None
        self._models_cache = None
        self.collective = CollectiveWorkspace(
            self.data_dir,
            settings_provider=lambda: dict(self._settings),
            codex_finder=self.find_codex,
            recover=recover,
        )
        self._cleanup_staging()
        if recover:
            self._recover_runs()

    # ------------------------------------------------------------------ state
    def _load_instance(self):
        path = self.data_dir / "instance.json"
        if path.is_file():
            try:
                value = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(value, dict) and TOKEN_PATTERN.fullmatch(str(value.get("id"))):
                    return value
            except (OSError, ValueError):
                pass
        value = {"schema": GUI_SCHEMA, "id": uuid4().hex, "created_at": _now(),
                 "app_version": APP_VERSION}
        self._atomic_json(path, value)
        return value

    def _load_settings(self, override_executable):
        path = self.data_dir / "settings.json"
        value = dict(DEFAULT_SETTINGS)
        if os.environ.get("COMMONS_CODEX_HOME"):
            value["codex_home"] = os.environ["COMMONS_CODEX_HOME"]
        if os.environ.get("COMMONS_CODEX_EXECUTABLE"):
            value["codex_executable"] = os.environ["COMMONS_CODEX_EXECUTABLE"]
        if path.is_file():
            try:
                stored = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(stored, dict):
                    value.update({key: stored[key] for key in SETTINGS_KEYS if key in stored})
            except (OSError, ValueError):
                pass
        if override_executable:
            value["codex_executable"] = override_executable
        return value

    def _atomic_json(self, path, value):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
        data = json.dumps(value, ensure_ascii=True, sort_keys=True, indent=2) + "\n"
        with self._io_lock:
            with os.fdopen(os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600),
                           "w", encoding="utf-8", newline="\n") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            for attempt in range(10):
                try:
                    os.replace(temporary, path)
                    return
                except PermissionError:
                    if attempt == 9:
                        temporary.unlink(missing_ok=True)
                        raise
                    time.sleep(0.02 * (attempt + 1))

    def _read_json(self, path):
        with self._io_lock:
            return json.loads(Path(path).read_text(encoding="utf-8"))

    # --------------------------------------------------------------- settings
    def settings(self):
        return dict(self._settings)

    def update_settings(self, patch):
        if not isinstance(patch, dict) or set(patch) - SETTINGS_KEYS:
            raise GuiError("INVALID_SETTINGS", "settings contain an unsupported field")
        value = dict(self._settings)
        for key, item in patch.items():
            if key in {"codex_executable", "codex_home"}:
                if item is None or item == "":
                    value[key] = None
                    continue
                if not isinstance(item, str) or len(item) > 4096 or "\x00" in item:
                    raise GuiError("INVALID_SETTINGS", f"{key} is not a valid path")
                path = Path(item).expanduser()
                if not path.is_absolute():
                    raise GuiError("INVALID_SETTINGS", f"{key} must be an absolute path")
                if key == "codex_home" and path.is_dir():
                    try:
                        path = Path(isolated_profile(path))
                    except CodexUnavailable as exc:
                        raise GuiError("ISOLATION_REQUIRED", str(exc)) from None
                value[key] = str(path)
            else:
                if not isinstance(item, str) or not _id(item):
                    raise GuiError("INVALID_SETTINGS", f"{key} is not a valid model identifier")
                value[key] = item
        self._settings = value
        self._atomic_json(self.data_dir / "settings.json", value)
        self._version_cache = None
        return self.settings()

    def create_isolated_profile(self):
        profile = self.data_dir / "codex-profile"
        profile.mkdir(parents=True, exist_ok=True)
        self.update_settings({"codex_home": str(profile)})
        return self.provider_status()

    def find_codex(self):
        configured = self._settings.get("codex_executable")
        if configured:
            return configured
        cache = self._codex_cache
        if cache and time.monotonic() - cache[0] < 60:
            return cache[1]
        candidates = []
        program_files = os.environ.get("ProgramFiles")
        if program_files:
            candidates += sorted(Path(program_files).glob("WindowsApps/OpenAI.Codex_*/app/resources/codex.exe"))
        local = os.environ.get("LOCALAPPDATA")
        if local:
            candidates += [
                Path(local) / "Programs" / "codex" / "codex.exe",
                Path(local) / "Programs" / "@openai" / "codex" / "codex.exe",
            ]
        appdata = os.environ.get("APPDATA")
        if appdata:
            candidates += sorted(Path(appdata).glob(
                "npm/node_modules/@openai/codex/node_modules/@openai/codex-*/vendor/*/bin/codex.exe"))
        found = next((str(candidate) for candidate in candidates if candidate.is_file()), None)
        if not found:
            found = shutil.which("codex.exe") or shutil.which("codex")
        if not found:
            if appdata:
                candidate = Path(appdata) / "npm" / "codex.cmd"
                if candidate.is_file():
                    found = str(candidate)
        self._codex_cache = (time.monotonic(), found)
        return found

    def codex_version(self):
        executable = self.find_codex()
        if not executable:
            return None
        cache = self._version_cache
        if cache and cache[0] == executable and time.monotonic() - cache[1] < 60:
            return cache[2]
        try:
            env = {key: value for key, value in os.environ.items()
                   if key.upper() in {"PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR",
                                      "COMSPEC", "TEMP", "TMP", "USERPROFILE", "HOME",
                                      "APPDATA", "LOCALAPPDATA"}
                   and not any(marker in key.upper() for marker in ("KEY", "TOKEN", "SECRET", "PASSWORD"))}
            result = subprocess.run(_launcher_command([executable, "--version"]),
                                    capture_output=True, text=True, timeout=10, check=False,
                                    env=env)
            version = (result.stdout or "").strip().splitlines()
            value = version[0][:120] if version else None
        except (OSError, subprocess.SubprocessError):
            value = None
        self._version_cache = (executable, time.monotonic(), value)
        return value

    def provider_status(self):
        home = self._settings.get("codex_home")
        home_path = Path(home) if home else None
        try:
            isolated_profile(home)
            isolated = True
        except CodexUnavailable:
            isolated = False
        auth = bool(isolated and (home_path / "auth.json").is_file())
        config = bool(home_path and (home_path / "config.toml").is_file())
        version = None
        cache = self._version_cache
        if cache:
            version = cache[2]
        return {
            "executable": self.find_codex(),
            "version": version,
            "codex_home": home,
            "profile_exists": bool(home_path and home_path.is_dir()),
            "signed_in_marker": auth,
            "has_config": config,
            "isolated_profile_hint": isolated,
            "settings": {
                "investigator_model": self._settings["investigator_model"],
                "investigator_effort": self._settings["investigator_effort"],
                "reviewer_model": self._settings["reviewer_model"],
                "reviewer_effort": self._settings["reviewer_effort"],
            },
        }

    def model_catalog(self, *, force=False):
        """Ask the configured provider which models it actually advertises."""
        status = self.provider_status()
        executable, home = status["executable"], status["codex_home"]
        if not executable:
            raise GuiError("PROVIDER_NOT_CONFIGURED",
                           "Codex CLI was not found. Install it or set its path in Settings.", status=409)
        if not home or not Path(home).is_dir():
            raise GuiError("ISOLATION_REQUIRED",
                           "Choose or create an isolated Codex profile before loading models.", status=409)
        key = (executable, home)
        cache = self._models_cache
        if not force and cache and cache[0] == key and time.monotonic() - cache[1] < 300:
            return cache[2]
        try:
            with TemporaryDirectory(prefix="commons-models-") as scope:
                with CodexWorker(executable=executable, cwd=scope, codex_home=home) as worker:
                    options = worker.model_options()
        except CodexUnavailable as exc:
            raise GuiError("MODEL_DISCOVERY_FAILED", str(exc), status=409)
        except (CodexWorkerError, OSError) as exc:
            raise GuiError("MODEL_DISCOVERY_FAILED",
                           f"Model discovery failed ({type(exc).__name__}).", status=409)
        models = catalog_models(options)
        if not models:
            raise GuiError("MODEL_DISCOVERY_FAILED",
                           "The provider did not advertise any usable model configuration.", status=409)
        value = {"available": True, "source": "codex-app-server",
                 "checked_at": _now(), "models": models}
        self._models_cache = (key, time.monotonic(), value)
        return value

    def resolve_worker_settings(self, *, models=None, persist=False, requested=None):
        """Resolve a requested or configured model pair against the catalogue.

        Resolution is local to the draft by default. Persisting a resolved pair
        is an explicit settings action, so a provider check or a planning call
        never silently rewrites the user's saved configuration.
        """
        catalog = models or self.model_catalog()
        entries = catalog["models"]
        source = requested or {
            "investigator": {"model": self._settings.get("investigator_model"),
                             "effort": self._settings.get("investigator_effort")},
            "reviewer": {"model": self._settings.get("reviewer_model"),
                         "effort": self._settings.get("reviewer_effort")},
        }
        if (not isinstance(source, dict) or set(source) != {"investigator", "reviewer"}
                or any(not isinstance(row, dict) for row in source.values())):
            raise GuiError("INVALID_MODEL_SETTINGS", "Register investigator and reviewer settings.")
        try:
            investigator, reviewer = [
                choose_model(entries, source[role].get("model"), source[role].get("effort"))
                for role in ("investigator", "reviewer")
            ]
        except ValueError as exc:
            raise conflict("MODEL_UNAVAILABLE", str(exc)) from None
        resolved = {
            "investigator": {"model": investigator["model"], "effort": investigator["effort"]},
            "reviewer": {"model": reviewer["model"], "effort": reviewer["effort"]},
        }
        changed = (resolved["investigator"] != source["investigator"]
                   or resolved["reviewer"] != source["reviewer"])
        if persist and changed:
            self.update_settings({
                "investigator_model": resolved["investigator"]["model"],
                "investigator_effort": resolved["investigator"]["effort"],
                "reviewer_model": resolved["reviewer"]["model"],
                "reviewer_effort": resolved["reviewer"]["effort"],
            })
        return {"workers": resolved, "changed": changed,
                "selection": {"investigator": investigator, "reviewer": reviewer}}

    def check_provider(self):
        self.codex_version()
        resolution = self.resolve_worker_settings()
        workers = resolution["workers"]
        return self._run_preflight(workers)

    def start_login(self):
        status = self.provider_status()
        home = status["codex_home"]
        executable = status["executable"]
        try:
            home = isolated_profile(home)
        except CodexUnavailable as exc:
            raise GuiError("ISOLATION_REQUIRED", str(exc), status=409) from None
        if not executable:
            raise GuiError("PROVIDER_NOT_CONFIGURED", "Codex CLI was not found.", status=409)
        with self._lock:
            for record in self._logins.values():
                if record["state"] == "running":
                    return self.login_status(record["id"])
            login_id = "login-" + uuid4().hex[:16]
            command = _launcher_command([executable, "login", "--device-auth"])
            env = {key: value for key, value in os.environ.items()
                   if key.upper() in {
                       "PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC",
                       "TEMP", "TMP", "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "APPDATA",
                       "LOCALAPPDATA", "PROGRAMDATA", "PROGRAMFILES", "NUMBER_OF_PROCESSORS",
                       "PROCESSOR_ARCHITECTURE", "OS", "LANG", "LC_ALL", "HOME",
                   }
                   and not any(marker in key.upper() for marker in ("KEY", "TOKEN", "SECRET", "PASSWORD"))}
            env["CODEX_HOME"] = home
            flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
            try:
                process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                           stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                                           errors="replace", bufsize=1, env=env,
                                           creationflags=flags)
            except OSError:
                raise GuiError("LOGIN_FAILED", "The provider sign-in process could not start.", status=503)
            record = {"id": login_id, "process": process, "state": "running", "lines": deque(maxlen=120),
                      "started_at": _now(), "returncode": None, "error": None}
            self._logins[login_id] = record

            def read():
                try:
                    for line in process.stdout or []:
                        cleaned = re.sub(r"\x1b\[[0-9;?]*[ -/]*[@-~]", "", line).strip()
                        if cleaned:
                            record["lines"].append(cleaned[:1000])
                    code = process.wait()
                    record["returncode"] = code
                    record["state"] = "exited" if code == 0 else "failed"
                except (OSError, ValueError) as exc:
                    record["state"] = "failed"
                    record["error"] = type(exc).__name__

            threading.Thread(target=read, name=f"commons-login-{login_id}", daemon=True).start()
            return self.login_status(login_id)

    def login_status(self, login_id):
        if not isinstance(login_id, str) or not re.fullmatch(r"login-[a-f0-9]{16}", login_id):
            raise not_found("sign-in")
        record = self._logins.get(login_id)
        if record is None:
            raise not_found("sign-in")
        process = record["process"]
        if record["state"] != "running" and process.poll() is not None:
            record["returncode"] = process.returncode
            record["state"] = "exited" if process.returncode == 0 else "failed"
        return {"id": login_id, "state": record["state"],
                "lines": list(record["lines"]), "started_at": record["started_at"],
                "returncode": record["returncode"], "error": record["error"],
                "signed_in_marker": self.provider_status()["signed_in_marker"]}

    def cancel_login(self, login_id):
        record = self._logins.get(login_id)
        if record and record["state"] == "running":
            try:
                record["process"].terminate()
            except OSError:
                pass
            record["state"] = "cancelled"
        return self.login_status(login_id) if login_id in self._logins else {"id": login_id, "state": "cancelled"}

    def shutdown(self):
        self.collective.shutdown()
        for record in list(self._logins.values()):
            if record["state"] == "running":
                try:
                    record["process"].terminate()
                except OSError:
                    pass


    # ----------------------------------------------------------------- drafts
    def list_drafts(self):
        drafts = []
        for path in sorted(self.drafts_dir.glob("*.json")):
            try:
                drafts.append(sanitize_draft(self._read_json(path)))
            except (OSError, ValueError):
                continue
        drafts.sort(key=lambda item: item.get("updated_at") or "", reverse=True)
        return drafts

    def get_draft(self, draft_id):
        path = self._draft_path(draft_id)
        if not path.is_file():
            raise not_found("draft")
        try:
            return sanitize_draft(self._read_json(path))
        except (OSError, ValueError) as exc:
            raise GuiError("DRAFT_CORRUPT", f"The draft could not be read: {exc}", status=409)

    def _draft_path(self, draft_id):
        if not safe_path_id(draft_id):
            raise not_found("draft")
        return self.drafts_dir / f"{draft_id}.json"

    def _automatic_workers(self):
        # Take a local snapshot. Discovery is an explicit Settings action.
        return {role: {"model": self._settings[f"{role}_model"],
                       "effort": self._settings[f"{role}_effort"]}
                for role in ("investigator", "reviewer")}

    @staticmethod
    def _depth(value):
        try:
            return validate_depth(value)
        except ValueError as exc:
            raise GuiError("INVALID_DEPTH", str(exc)) from None

    def create_draft(self, question, *, title=None, parent=None, mode="live",
                     depth="deep", attachments=None, planning_authorized=False):
        if not isinstance(question, str) or not question.strip():
            raise GuiError("INVALID_QUESTION", "Enter a research question first.")
        if len(question) > 4000:
            raise GuiError("INVALID_QUESTION", "The question must be 4,000 characters or fewer.")
        if mode not in ("live", "demo"):
            raise GuiError("INVALID_DRAFT", "Unsupported draft mode.")
        depth = self._depth(depth)
        try:
            attachments = sanitize_attachments(attachments)
        except ValueError as exc:
            raise GuiError("INVALID_ATTACHMENT", str(exc))
        draft_id = "drf-" + uuid4().hex[:16]
        project_id = "prj-" + uuid4().hex[:16]
        workers = self._automatic_workers()
        try:
            draft = make_draft_payload(
                draft_id=draft_id, project_id=project_id, question=question, title=title,
                workers=workers, allowance=allowance_for_depth(depth), parent=parent, mode=mode,
                depth=depth, original_request=question, attachments=attachments,
                planning_authorized=False, plan_status="none",
            )
        except ValueError as exc:
            raise GuiError("INVALID_DRAFT", str(exc))
        now = _now()
        draft["created_at"] = now
        draft["updated_at"] = now
        with self._lock:
            self._check_parent(draft.get("parent"))
            self._atomic_json(self._draft_path(draft_id), draft)
        return draft

    def _check_parent(self, parent):
        if isinstance(parent, str) and parent.startswith("local-"):
            from .. import workbench
            try:
                workbench.get(self.data_dir, parent)
            except ValueError:
                raise conflict("PARENT_UNAVAILABLE", "The original investigation is unavailable.") from None

    def remove_local(self, key, digest):
        from .. import workbench
        with self._lock:
            for path in self.projects_dir.glob("*.sqlite"):
                with closing(ProjectStore(path, read_only=True)) as store:
                    if store.project()[1].get("parent") == key:
                        raise ValueError("A saved project references this investigation.")
            return workbench.remove(self.data_dir, key, digest)

    def update_draft(self, draft_id, patch, expected_version):
        with plans.editing(self, draft_id):
            draft = self.get_draft(draft_id)
            if draft.get("project_id"):
                raise conflict("DRAFT_STARTED", "This draft is already a project and cannot be edited.")
            if type(expected_version) is not int or expected_version != draft["version"]:
                raise conflict("STALE_VERSION", "This draft changed in another window. Reload it before editing.")
            if not isinstance(patch, dict):
                raise GuiError("INVALID_DRAFT", "The draft update must be an object.")
            allowed = {"question", "title", "charter_text", "allowance", "workers", "profile",
                       "sources", "qualification", "parent", "depth", "original_request",
                       "attachments"}
            if set(patch) - allowed:
                raise GuiError("INVALID_DRAFT", "The draft update contains an unsupported field.")
            question = patch.get("question", patch.get("original_request", draft["question"]))
            if question != patch.get("original_request", question):
                raise GuiError("INVALID_DRAFT", "The two request fields disagree.")
            title = patch.get("title", draft["title"])
            profile = patch.get("profile", draft["profile"])
            depth = self._depth(patch.get("depth", draft.get("depth", "deep")))
            original_request = question
            if (not isinstance(original_request, str) or not original_request.strip()
                    or len(original_request) > 4000):
                raise GuiError("INVALID_DRAFT", "The original request must be 1-4,000 characters.")
            try:
                attachments = sanitize_attachments(patch.get("attachments", draft.get("attachments", [])))
            except ValueError as exc:
                raise GuiError("INVALID_ATTACHMENT", str(exc))
            plan = patch.get("plan", draft.get("plan"))
            plan_status = patch.get("plan_status", draft.get("plan_status", "none"))
            plan_meta = patch.get("plan_meta", draft.get("plan_meta"))
            input_changed = any(value != draft.get(key) for key, value in patch.items())
            if input_changed:
                draft.setdefault("revisions", []).append({
                    "version": draft["version"], "question": draft["question"],
                    "sha256": _sha256(self._draft_charter(draft)[1])})
                plan, plan_meta, plan_status = None, None, "none"
                if question != draft["question"]:
                    draft["refinements"] = []
                    draft["clarification"] = None
                    if title == draft["title"]:
                        title = title_from_question(question)
            if plan is not None:
                try:
                    plan = sanitize_existing_plan(plan, request=original_request, depth=depth)
                except ValueError as exc:
                    raise GuiError("INVALID_PLAN", f"The research plan is invalid: {exc}")
            if plan_status not in ("none", "pending", "ready", "failed", "provisional"):
                raise GuiError("INVALID_DRAFT", "Unsupported plan state.")
            if profile not in ("exploratory", "verified"):
                raise GuiError("INVALID_DRAFT", "Unsupported project profile.")
            sources = patch.get("sources", draft["sources"])
            qualification = patch.get("qualification", draft["qualification"])
            if profile == "exploratory":
                qualification = dict(EXPLORATORY_POLICY)
            elif not isinstance(qualification, dict) or not qualification.get("claims"):
                raise GuiError("INVALID_DRAFT", "A verified project needs at least one registered claim.")
            try:
                allowance = validate_allowance(patch.get("allowance", allowance_for_depth(depth)
                                                           if depth != draft.get("depth") else draft["allowance"]))
            except ValueError as exc:
                raise GuiError("INVALID_DRAFT", str(exc))
            workers = patch.get("workers", draft["workers"])
            if not isinstance(workers, dict) or set(workers) != {"investigator", "reviewer"}:
                raise GuiError("INVALID_DRAFT", "Register investigator and reviewer settings.")
            parent = patch.get("parent", draft.get("parent"))
            self._check_parent(parent)
            charter_text = patch.get("charter_text")
            if charter_text is None:
                charter_text = draft["charter_text"]
            if (question != draft["question"] or attachments != draft["attachments"]
                    or depth != draft["depth"]) and charter_text == draft["charter_text"]:
                charter_text = None
            try:
                charter, raw = build_charter(
                    project_id=draft["planned_project_id"], question=question,
                    title=title or (plan["title"] if plan else title_from_question(question)),
                    profile=profile,
                    workers=workers, allowance=allowance, sources=sources,
                    qualification=qualification, parent=parent, mode=draft["mode"],
                    charter_text=charter_text, materials=material_manifest(attachments),
                    planning=planning.history(self.data_dir, draft_id),
                )
            except ValueError as exc:
                raise GuiError("INVALID_DRAFT", str(exc))
            draft.update({
                "version": draft["version"] + 1,
                "updated_at": _now(),
                "question": charter["question"],
                "title": charter["title"],
                "profile": profile,
                "workers": charter["workers"],
                "allowance": allowance,
                "sources": sources,
                "qualification": qualification,
                "charter_text": charter["charter"],
                "parent": parent,
                "depth": depth,
                "original_request": original_request,
                "attachments": attachments,
                "plan": plan,
                "plan_status": plan_status,
                "plan_meta": plan_meta,
                "suggested_charter_sha256": _sha256(raw),
                "approved": None,
                "preflight": None,
            })
            self._atomic_json(self._draft_path(draft_id), draft)
            return draft

    def delete_draft(self, draft_id, expected_version):
        with plans.editing(self, draft_id):
            draft = self.get_draft(draft_id)
            if type(expected_version) is not int or draft["version"] != expected_version:
                raise conflict("STALE_VERSION", "Draft changed. Review the current revision before deleting.")
            if draft.get("project_id"):
                raise conflict("DRAFT_STARTED", "This draft has already become a project and cannot be deleted.")
            path = self._draft_path(draft_id)
            path.unlink(missing_ok=True)
            return {"deleted": draft_id}

    def _require_launchable(self, draft):
        plans.require_resolved(draft)
        if any(row["outcome"] == "unknown" for row in planning.history(self.data_dir, draft["id"])):
            raise conflict("PLANNER_UNCERTAIN", "A planning turn may still be running. Use local checks.")

    def _draft_charter(self, draft):
        charter, raw = build_charter(
            project_id=draft["planned_project_id"], question=draft["question"],
            title=draft["title"], profile=draft["profile"], workers=draft["workers"],
            allowance=draft["allowance"], sources=draft["sources"],
            qualification=draft["qualification"], parent=draft.get("parent"),
            mode=draft["mode"], charter_text=draft["charter_text"],
            materials=material_manifest(draft["attachments"]),
            planning=planning.history(self.data_dir, draft["id"]),
        )
        return charter, raw

    def planning_preview(self, draft_id, expected_version, refine=None):
        draft = self.get_draft(draft_id)
        plans.version(draft, expected_version)
        return plans.preview(self, draft, refine)

    def generate_draft_plan(self, draft_id, *, expected_version=None, refine=None,
                            depth=None, use_provisional=False, grant=None):
        """No dispatch on creation, preview, editing, fallback or reload."""
        action = None
        usage = None
        outcome = "unknown"
        with plans.editing(self, draft_id):
            draft = self.get_draft(draft_id)
            if expected_version is not None:
                plans.version(draft, expected_version)
            if not use_provisional and (not isinstance(grant, dict)
                                        or grant.get("policy") != plans.POLICY
                                        or grant.get("authorized") is not True):
                raise conflict("PLANNING_NOT_AUTHORIZED", "Review and approve one planning turn first.")
            if expected_version is None and use_provisional:
                expected_version = draft["version"]
            plans.version(draft, expected_version)
            if depth is not None and draft["depth"] != depth:
                raise conflict("STALE_VERSION", "Save the new depth before planning.")
            settings = self._settings
            review = plans.preview(self, draft, refine)
            if not use_provisional and review["digest"] != grant.get("digest"):
                raise conflict("STALE_VERSION", "The transfer changed. Review the current request.")
            request, selected_depth = draft["question"], draft["depth"]
            attachments = draft["attachments"]
            refinements = plans.changes(draft, refine)
            worker = review["worker"]
            if not use_provisional:
                # A stale or unresolved grant must not even trigger a fresh catalogue lookup.
                if (review["remaining"] <= 0 or any(row["outcome"] == "unknown"
                        or row["version"] >= expected_version for row in review["attempts"])):
                    raise conflict("PLANNING_LIMIT", "Review planning history or use the local plan.")
                status = self.provider_status()
                if not status.get("signed_in_marker"):
                    raise conflict("PROVIDER_SIGNED_OUT", "Connect an isolated provider in Settings.")
                self.resolve_worker_settings(models=self.model_catalog(), requested=draft["workers"])
                try:
                    if settings is not self._settings or plans.preview(self, draft, refine)["digest"] != review["digest"]:
                        raise conflict("STALE_VERSION", "The transfer changed. Review the current request.")
                    profile = planning.profile_digest(status["codex_home"], status["executable"])
                    action = planning.reserve(self.data_dir, draft_id, expected_version,
                                              review["digest"], worker, profile_sha256=profile)
                except ValueError as exc:
                    raise conflict("PLANNING_LIMIT", str(exc)) from None

        def bind_thread(thread):
            # Preflight and thread allocation may take time. Recheck the original
            # revision as the last operation before fencing this specific worker.
            nonlocal outcome
            with plans.editing(self, draft_id):
                try:
                    current = self.get_draft(draft_id)
                    plans.version(current, expected_version)
                    if (settings is not self._settings
                            or plans.preview(self, current, refine)["digest"] != review["digest"]):
                        raise conflict("STALE_VERSION", "The transfer changed. Review the current request.")
                except GuiError:
                    outcome = "superseded"
                    raise
                planning.bind_remote(self.data_dir, action, thread)

        try:
            if use_provisional:
                plan = provisional_plan(request, selected_depth, attachments, "\n".join(refinements))
            else:
                try:
                    result = synthesize_plan(
                        executable=status["executable"], codex_home=status["codex_home"],
                        model=worker["model"], effort=worker["effort"],
                        request=request, depth=selected_depth, attachments=attachments,
                        refine=review["notes"],
                        on_thread=bind_thread,
                        on_turn=lambda thread, turn: planning.bind_turn(self.data_dir, action, thread, turn),
                    )
                except PlanError as exc:
                    usage = exc.usage
                    outcome = {"PLAN_INVALID": "invalid", "PLAN_TURN_FAILED": "failed",
                               "PLAN_CANCELLED": "cancelled", "PLAN_UNAVAILABLE": "failed"}.get(
                                   exc.code, "unknown")
                    with plans.editing(self, draft_id):
                        current = self.get_draft(draft_id)
                        plans.version(current, expected_version)
                        current.update(plan_status="failed", plan_meta={"code": exc.code},
                                       version=expected_version + 1, updated_at=_now(),
                                       approved=None, preflight=None)
                        self._atomic_json(self._draft_path(draft_id), current)
                    raise conflict(exc.code, exc.message)
                usage = result.get("usage")
                plan = result["plan"]
                plan["source_scope"] = "mixed" if attachments else "general-knowledge"
                outcome = "superseded"
            with plans.editing(self, draft_id):
                current = self.get_draft(draft_id)
                plans.version(current, expected_version)
                allowance = current["allowance"]
                try:
                    charter = compose_charter(request=request, plan=plan, allowance=allowance,
                                              attachments=attachments)
                    if refinements:
                        charter += "\n\n## User constraints and assumptions\n" + "\n".join(refinements)
                    if len(charter) > 12000:
                        raise ValueError("Shorten the plan or cumulative changes.")
                except (KeyError, TypeError, ValueError) as exc:
                    outcome = "invalid"
                    raise conflict("PLAN_INVALID", f"The complete plan cannot fit. {exc}")
                meta = {"model": plan.get("model"), "effort": plan.get("effort"),
                        "action_id": action, "usage": usage, "request_sha256": review["digest"],
                        "provisional": use_provisional}
                pending = plan.get("clarifying_question") if plan["needs_clarification"] else None
                if current.get("clarification") and not refine:
                    pending = current["clarification"]
                current.update(title=plan["title"], charter_text=charter, plan=plan, plan_meta=meta,
                               refinements=refinements, clarification=pending,
                               plan_status="provisional" if use_provisional else "ready",
                               approved=None, preflight=None, version=expected_version + 1,
                               updated_at=_now())
                if action:
                    planning.settle(self.data_dir, action, "completed", usage)
                    action = None
                _, raw = self._draft_charter(current)
                current["suggested_charter_sha256"] = _sha256(raw)
                self._atomic_json(self._draft_path(draft_id), current)
                return current
        finally:
            if action:
                planning.settle(self.data_dir, action, outcome, usage)

    def research_review(self, draft):
        _, raw = self._draft_charter(draft)
        envelope = ["commons-research-consent/2", draft["id"], draft["version"], _sha256(raw),
                    "no-tools", self.settings().get("codex_home"), self.find_codex()]
        return _sha256(json.dumps(envelope, sort_keys=True).encode())

    def launch_draft(self, draft_id, expected_version, consent):
        """Preflight, record one explicit consent and start in a single lock."""
        with plans.editing(self, draft_id):
            draft = self.get_draft(draft_id)
            self._require_launchable(draft)
            if draft.get("project_id"):
                return self.project_summary(draft["project_id"])
            if type(expected_version) is not int or expected_version != draft["version"]:
                raise conflict("STALE_VERSION", "This plan changed. Review it before starting.")
            if (not isinstance(consent, dict) or consent.get("authorized") is not True
                    or consent.get("policy") != "commons-research-consent/2"):
                raise GuiError("CONFIRMATION_REQUIRED",
                               "Authorize the research request before starting.", status=409)
            if draft.get("plan_status") == "failed":
                raise GuiError("PLAN_REQUIRED", "Generate the plan again before starting.", status=409)
            if (not isinstance(draft.get("plan"), dict)
                    or draft.get("plan_status") not in {"ready", "provisional"}):
                raise GuiError("PLAN_REQUIRED", "Review a current research plan before starting.", status=409)
            _, raw = self._draft_charter(draft)
            digest = _sha256(raw)
            reviewed = self.research_review(draft)
            if consent.get("digest") != reviewed:
                raise conflict("STALE_VERSION", "Provider or research inputs changed. Reload and review the transfer.")
            preflight = self._checked_preflight(draft["workers"], digest)
            if reviewed != self.research_review(draft):
                raise conflict("PREFLIGHT_STALE", "Research inputs changed during preflight. Review again.")
            draft["preflight"] = preflight
            draft["approved"] = {
                "charter_sha256": digest,
                "version": draft["version"],
                "approved_at": _now(),
                "confirmations": {"scope": True, "privacy": True, "allowance": True, "provider": True},
                "basis": "one-click-launch",
            }
            draft["consent"] = {
                "policy": "commons-research-consent/2",
                "digest": reviewed,
                "authorized_at": _now(),
                "authorized_model": draft["workers"]["investigator"]["model"],
            }
            draft["updated_at"] = _now()
            self._atomic_json(self._draft_path(draft_id), draft)
            return self._start_draft_locked(draft_id, draft["version"])

    def preflight_draft(self, draft_id):
        with plans.editing(self, draft_id):
            draft = self.get_draft(draft_id)
            self._require_launchable(draft)
            if draft.get("project_id"):
                raise conflict("ALREADY_STARTED", "This draft is already a project.")
            _, raw = self._draft_charter(draft)
            checked = self._checked_preflight(draft["workers"], _sha256(raw))
            draft["preflight"] = checked
            draft["updated_at"] = _now()
            draft["version"] += 1
            draft["approved"] = None
            self._atomic_json(self._draft_path(draft_id), draft)
            return checked

    def approve_draft(self, draft_id, expected_version, confirmations):
        with plans.editing(self, draft_id):
            draft = self.get_draft(draft_id)
            self._require_launchable(draft)
            if type(expected_version) is not int or expected_version != draft["version"]:
                raise conflict("STALE_VERSION", "The scope changed. Review the current revision before approving.")
            if not isinstance(confirmations, dict) or set(confirmations) != {
                    "scope", "privacy", "allowance", "provider"} or not all(
                    value is True for value in confirmations.values()):
                raise GuiError("CONFIRMATION_REQUIRED",
                               "Confirm the scope, privacy, allowance and provider terms before starting.")
            preflight = draft.get("preflight")
            if not isinstance(preflight, dict) or preflight.get("ok") is not True:
                raise GuiError("PREFLIGHT_REQUIRED", "Run a current provider preflight before approving.", status=409)
            if (preflight.get("codex_home") != self.settings().get("codex_home")
                    or preflight.get("executable") != self.find_codex()):
                raise conflict("PREFLIGHT_STALE", "The provider profile changed after preflight. Run it again.")
            _, raw = self._draft_charter(draft)
            if preflight.get("charter_sha256") != _sha256(raw):
                raise conflict("PREFLIGHT_STALE", "The charter changed after preflight. Run preflight again.")
            if _expired(preflight.get("expires_at")):
                raise conflict("PREFLIGHT_STALE", "The provider preflight expired. Run it again.")
            draft["approved"] = {
                "charter_sha256": _sha256(raw),
                "version": draft["version"],
                "approved_at": _now(),
                "confirmations": dict(confirmations),
            }
            draft["updated_at"] = _now()
            self._atomic_json(self._draft_path(draft_id), draft)
            return draft

    def start_draft(self, draft_id, expected_version):
        with plans.editing(self, draft_id):
            return self._start_draft_locked(draft_id, expected_version)

    def _start_draft_locked(self, draft_id, expected_version):
            draft = self.get_draft(draft_id)
            self._require_launchable(draft)
            if type(expected_version) is not int or expected_version != draft["version"]:
                raise conflict("STALE_VERSION", "The scope changed. Review it before starting.")
            if draft.get("project_id"):
                return self.project_summary(draft["project_id"])
            approved = draft.get("approved")
            if not isinstance(approved, dict):
                raise GuiError("APPROVAL_REQUIRED", "Approve the current scope before starting.", status=409)
            charter, raw = self._draft_charter(draft)
            digest = _sha256(raw)
            if approved.get("charter_sha256") != digest or approved.get("version") != draft["version"]:
                raise conflict("APPROVAL_STALE", "The scope changed after approval. Approve the current revision.")
            preflight = draft.get("preflight")
            if not isinstance(preflight, dict) or preflight.get("ok") is not True:
                raise conflict("PREFLIGHT_STALE", "Run provider preflight for the approved charter.")
            if preflight.get("charter_sha256") != digest:
                raise conflict("PREFLIGHT_STALE", "Run provider preflight for the approved charter.")
            if (preflight.get("codex_home") != self.settings().get("codex_home")
                    or preflight.get("executable") != self.find_codex()):
                raise conflict("PREFLIGHT_STALE", "The provider profile changed after preflight. Run it again.")
            if _expired(preflight.get("expires_at")):
                raise conflict("PREFLIGHT_STALE", "The provider preflight expired. Run it again.")
            project_id = charter["id"]
            if not safe_path_id(project_id):
                raise GuiError("INVALID_PROJECT_ID", "The project identity is not safe for a local file path.")
            path = self.projects_dir / f"{project_id}.sqlite"
            if path.exists():
                with closing(ProjectStore(path, read_only=True)) as existing:
                    project, _ = existing.project()
                if project["digest"] != digest:
                    raise conflict("PROJECT_EXISTS", "A different project with this identity already exists.")
                self._write_preflight(project_id, preflight)
                draft["project_id"] = project_id
                draft["updated_at"] = _now()
                draft["version"] += 1
                self._atomic_json(self._draft_path(draft_id), draft)
                return self.project_summary(project_id)
            try:
                with closing(ProjectStore(path, initialize=True)) as store:
                    start_project(store, raw)
            except (ValueError, OSError) as exc:
                path.unlink(missing_ok=True)
                raise GuiError("PROJECT_CREATE_FAILED", f"The project could not be registered: {exc}")
            self._write_preflight(project_id, preflight)
            draft["project_id"] = project_id
            draft["updated_at"] = _now()
            draft["version"] += 1
            self._atomic_json(self._draft_path(draft_id), draft)
            return self.project_summary(project_id)

    # --------------------------------------------------------------- preflight
    def _checked_preflight(self, workers, digest):
        settings = self._settings
        status = self.provider_status()
        result = self._run_preflight(workers, status=status)
        if (settings is not self._settings or status["codex_home"] != self.settings().get("codex_home")
                or status["executable"] != self.find_codex()):
            raise conflict("PREFLIGHT_STALE", "The provider changed during preflight. Check it again.")
        return {"ok": True, "charter_sha256": digest, "checked_at": _now(), "expires_at": _later(),
                "workers": result, "codex_home": status["codex_home"], "executable": status["executable"]}

    def _run_preflight(self, workers, *, status=None):
        status = status or self.provider_status()
        executable = status["executable"]
        home = status["codex_home"]
        if not executable:
            raise GuiError("PROVIDER_NOT_CONFIGURED", "Codex CLI was not found. Install it or set its path in Settings.", status=409)
        if not home or not Path(home).is_dir():
            raise GuiError("ISOLATION_REQUIRED",
                           "Choose or create an isolated Codex profile before checking usage.", status=409)
        checked = {}
        try:
            with TemporaryDirectory(prefix="commons-gui-preflight-") as scope:
                with CodexWorker(executable=executable, cwd=scope, codex_home=home) as worker:
                    for role in ("investigator", "reviewer"):
                        settings = workers[role]
                        key = (settings["model"], settings["effort"])
                        if key not in checked:
                            admission = worker.preflight(*key)
                            worker.create_thread(*key)
                            checked[key] = admission
                    return {
                        "investigator": checked[(workers["investigator"]["model"],
                                                 workers["investigator"]["effort"])],
                        "reviewer": checked[(workers["reviewer"]["model"],
                                             workers["reviewer"]["effort"])],
                    }
        except CodexUnavailable as exc:
            raise GuiError("PREFLIGHT_FAILED", str(exc), status=409)
        except (CodexWorkerError, OSError) as exc:
            raise GuiError("PREFLIGHT_FAILED", f"Provider preflight failed: {type(exc).__name__}", status=409)

    def _write_preflight(self, project_id, preflight):
        self._atomic_json(self.runs_dir / f"preflight-{project_id}.json", {
            "project_id": project_id, **preflight,
            "codex_home": preflight.get("codex_home", self.settings().get("codex_home")),
            "executable": preflight.get("executable", self.find_codex()),
        })

    def _read_preflight(self, project_id, charter_sha256):
        path = self.runs_dir / f"preflight-{project_id}.json"
        if not path.is_file():
            return None
        try:
            value = self._read_json(path)
        except (OSError, ValueError):
            return None
        if (not isinstance(value, dict) or value.get("ok") is not True
                or value.get("project_id") != project_id):
            return None
        if value.get("charter_sha256") != charter_sha256 or _expired(value.get("expires_at")):
            return None
        if value.get("codex_home") != self.settings().get("codex_home"):
            return None
        if value.get("executable") != self.find_codex():
            return None
        return value

    def project_preflight(self, project_id):
        path = self.project_path(project_id)
        with closing(ProjectStore(path, read_only=True)) as store:
            project, charter = store.project()
            preflight = self._checked_preflight(charter["workers"], project["digest"])
            self._write_preflight(project_id, preflight)
            return preflight

    # --------------------------------------------------------------- projects
    def _demo_path(self):
        return self.data_dir / "demo" / "demo-v1.sqlite"

    def ensure_samples(self):
        try:
            ensure_demo(self.data_dir)
        except (OSError, RuntimeError, ValueError) as exc:
            raise GuiError("DEMO_UNAVAILABLE", f"The sample workspace could not be prepared: {type(exc).__name__}", status=503)

    def project_path(self, project_id):
        if not safe_path_id(project_id):
            raise not_found("project")
        if project_id == "demo-sensor-calibration":
            path = self._demo_path()
        else:
            path = self.projects_dir / f"{project_id}.sqlite"
        if not path.is_file():
            raise not_found("project")
        return path

    def list_projects(self):
        results = []
        paths = sorted(self.projects_dir.glob("*.sqlite"))
        demo = self._demo_path()
        if demo.is_file():
            paths.insert(0, demo)
        for path in paths:
            try:
                summary = self._summary_for_path(path)
                if path != demo and (not safe_path_id(summary.get("id"))
                                     or summary["id"] != path.stem):
                    summary = {"id": path.stem, "title": path.stem, "state": "unavailable",
                               "reason": "The record identity is not safe for the graphical workspace.",
                               "error": True, "updated_at": None, "demo": False}
                results.append(summary)
            except (OSError, ValueError, RuntimeError):
                results.append({"id": path.stem, "title": path.stem, "state": "unavailable",
                                "reason": "The record could not be read.", "error": True,
                                "updated_at": None, "demo": path == demo})
        results.sort(key=lambda item: item.get("updated_at") or "", reverse=True)
        return results

    def project_summary(self, project_id):
        return self._summary_for_path(self.project_path(project_id))

    def _summary_for_path(self, path):
        path = Path(path)
        with closing(ProjectStore(path, read_only=True)) as store:
            export = store.export()
        return self._summary_from_export(export, path)

    def _summary_from_export(self, export, path):
        charter = export["charter"]
        events = export["study"]["events"]
        qualification = export.get("qualification", [])
        claims = [row for item in qualification for row in item["result"].get("claims", [])]
        any_severe = any(item["result"].get("severe_failures") for item in qualification)
        any_blocked = any(item["result"].get("status") == "blocked" for item in qualification)
        counts = {
            "attempts": len(export["study"]["attempts"]),
            "accepted": sum(row["state"] == "accepted" for row in export["study"]["attempts"]),
            "failed": sum(row["state"] == "failed" for row in export["study"]["attempts"]),
            "rounds": len(qualification),
            "supported": sum(row.get("disposition") == "supported" for row in claims),
            "contradicted": sum(row.get("disposition") == "contradicted" for row in claims),
            "insufficient": sum(row.get("disposition") == "insufficient-evidence" for row in claims),
            "unresolved": sum(row.get("disposition") == "unresolved" for row in claims),
        }
        if any_severe:
            result_status = "blocked"
        elif counts["contradicted"]:
            result_status = "contradicted"
        elif any_blocked:
            result_status = "blocked"
        elif qualification and qualification[-1]["result"].get("status") == "qualified":
            result_status = "qualified"
        elif qualification:
            result_status = "unqualified"
        else:
            result_status = None
        return {
            "id": charter["id"],
            "title": charter.get("title") or title_from_question(charter.get("question") or charter["id"]),
            "question": charter.get("question") or "",
            "profile": charter.get("profile", "verified"),
            "mode": charter.get("mode", "live"),
            "demo": charter.get("mode", "live") == "demo",
            "state": export["state"],
            "reason": export["reason"],
            "latest_status": (qualification[-1]["result"].get("status") if qualification else None),
            "latest_exploratory": bool(qualification and qualification[-1]["result"].get("exploratory")),
            "result_status": result_status,
            "any_severe_failure": any_severe,
            "parent": charter.get("parent"),
            "created_at": events[0]["at"] if events else None,
            "updated_at": events[-1]["at"] if events else None,
            "charter_sha256": export["charter_sha256"],
            "policy_sha256": export["policy_sha256"],
            "allowance": charter["allowance"],
            "turns_reserved": len(export["execution"]),
            "workers": charter["workers"],
            "counts": counts,
            "report_available": counts["rounds"] > 0,
        }

    def project_export(self, project_id):
        path = self.project_path(project_id)
        with closing(ProjectStore(path, read_only=True)) as store:
            return store.export()

    def project_events(self, project_id, after=0, limit=500):
        if type(after) is not int or after < 0:
            raise GuiError("INVALID_CURSOR", "The event cursor is invalid.")
        if type(limit) is not int or not 1 <= limit <= 2000:
            raise GuiError("INVALID_CURSOR", "The event limit is invalid.")
        path = self.project_path(project_id)
        with closing(ProjectStore(path, read_only=True)) as store:
            rows = store.db.execute(
                "SELECT seq, action, assignment, ticket, at FROM events WHERE seq > ? ORDER BY seq LIMIT ?",
                (after, limit),
            ).fetchall()
        events = [dict(row) for row in rows]
        cursor = events[-1]["seq"] if events else after
        return {"events": events, "cursor": cursor}

    def recent_events(self, project_id, limit=500):
        if type(limit) is not int or not 1 <= limit <= 2000:
            raise GuiError("INVALID_CURSOR", "The event limit is invalid.")
        path = self.project_path(project_id)
        with closing(ProjectStore(path, read_only=True)) as store:
            rows = store.db.execute(
                "SELECT seq, action, assignment, ticket, at FROM events ORDER BY seq DESC LIMIT ?",
                (limit,),
            ).fetchall()
        events = [dict(row) for row in reversed(rows)]
        cursor = events[-1]["seq"] if events else 0
        return {"events": events, "cursor": cursor}

    def snapshot(self, project_id):
        summary = self.project_summary(project_id)
        events = self.recent_events(project_id, 500)
        return {
            "project": summary,
            "run": self.current_run(project_id),
            "events": events["events"],
            "cursor": events["cursor"],
            "preflight_fresh": bool(self._read_preflight(project_id, summary["charter_sha256"])),
        }

    def project_report(self, project_id):
        path = self.project_path(project_id)
        with closing(ProjectStore(path, read_only=True)) as store:
            export = store.export()
        return self._report_from_export(export, path)

    @staticmethod
    def _md_cell(value):
        text = "—" if value is None or value == "" else str(value)
        return literal(text)

    def project_dossier(self, project_id):
        path = self.project_path(project_id)
        with closing(ProjectStore(path, read_only=True)) as store:
            export = store.export()
        report = self._report_from_export(export, path)
        try:
            reproduced = verify_project(export)
        except (ValueError, OSError):
            reproduced = None
        project = report["project"]
        charter = report["charter"]
        lines = [
            f"# {literal(project['title'])}",
            "",
            f"**Project:** `{project['id']}` | **State:** {project['state']} | "
            f"**Profile:** {project['profile']} | **Mode:** {project['mode']}",
            f"**Question:** {literal(project['question'] or '—')}",
            f"**Charter SHA-256:** `{project['charter_sha256']}`",
            f"**Policy SHA-256:** `{project['policy_sha256']}`",
            "",
        ]
        if project["demo"]:
            lines += ["**SIMULATED SAMPLE — no AI inference, provider dispatch or external evidence retrieval occurred.**", ""]
        lines += [
            "## Research plan",
            "",
            literal(charter.get("text") or "—"),
            "",
            "## Sources",
            "",
        ]
        if report["sources"]:
            lines += ["| ID | Origin | Status | Trusted | SHA-256 | Bytes |",
                      "|---|---|---|---|---|---|"]
            for source in report["sources"]:
                lines.append(
                    f"| {self._md_cell(source['id'])} | {self._md_cell(source['origin'])} | "
                    f"{self._md_cell(source['origin_status'])} | {self._md_cell(source['trusted'])} | "
                    f"`{self._md_cell(source['sha256'])}` | {self._md_cell(source['byte_length'])} |")
        else:
            lines.append("No sources are registered.")
        lines += ["", "## Claim ledger", ""]
        if not report["rounds"]:
            lines += ["No reviewed round has been recorded yet.", ""]
        for round_ in report["rounds"]:
            lines += [
                f"### Round {round_['round']} — {round_['status']}",
                "",
                f"**Investigator:** {literal(round_.get('investigator') or '—')} | "
                f"**Reviewer:** {literal(round_.get('reviewer') or '—')} | "
                f"**Independent review:** {'yes' if round_.get('independent_review') else 'no'}",
                f"**Report SHA-256:** `{round_.get('report_sha256') or '—'}` | "
                f"**Review SHA-256:** `{round_.get('review_sha256') or '—'}`",
                "",
            ]
            if round_["claims"]:
                for claim in round_["claims"]:
                    assertion = claim.get("claim") or {}
                    receipt = claim.get("receipt") or {}
                    review = claim.get("review") or {}
                    lines += [
                        f"- **Claim `{claim['id']}`:** {literal(assertion.get('statement') or '—')}",
                        f"  - Disposition: **{claim['disposition']}**"
                        + (f" ({claim['reason']})" if claim.get("reason") else ""),
                        f"  - Asserted: {literal(assertion.get('asserted'))}",
                        f"  - Scope: {literal(receipt.get('scope') or '—')}",
                        f"  - Check outcome: {receipt.get('outcome') or '—'}",
                        f"  - Negative control: "
                        f"{literal((receipt.get('negative_control') or {}).get('asserted'))} -> "
                        f"{(receipt.get('negative_control') or {}).get('outcome') or '—'}",
                    ]
                    if claim.get("relation"):
                        lines.append(f"  - Relation: {claim['relation']} | Evidence class: {claim.get('evidence_class')}")
                    if review:
                        lines.append(f"  - Review quote: {literal(review.get('quote') or '—')}")
                        lines.append(f"  - Review rationale: {literal(review.get('rationale') or '—')}")
                lines.append("")
            elif round_.get("exploratory"):
                lines += ["This exploratory round has no registered claim checks.", ""]
            if round_.get("severe_failures"):
                lines += ["**Severe failures:**", ""]
                lines += [f"- {self._md_cell(item.get('category'))}: {literal(item.get('rationale'))}"
                          for item in round_["severe_failures"]]
                lines.append("")
            investigation = round_.get("investigation") or {}
            if investigation:
                lines += ["#### Investigation", "",
                          f"**Report:** {literal(investigation.get('report') or '—')}", "",
                          f"**Limitations:** {literal(investigation.get('limitations') or '—')}", "",
                          f"**Negative results:** {literal(investigation.get('negative_results') or '—')}", "",
                          f"**Alternatives:** {literal(investigation.get('alternatives') or '—')}", ""]
            if round_.get("packet_size"):
                lines += ["#### Supplied material", "",
                          "Only text locations were checked. Uncited statements remain unchecked.", ""]
                for check in round_["packet_checks"]:
                    lines += [f"- {literal(check['claim'])} · {literal(check['source'])} · "
                              f"{literal(check['status'])} · {literal(check['quote'])}"]
                    if span := check.get("span"):
                        lines.append(f"  UTF-8 bytes [{span['start_byte']}, {span['end_byte']}) "
                                     f"of source SHA-256 `{check['digest']}`")
                lines.append("")
            follow_up = round_.get("follow_up")
            if follow_up:
                lines += [f"**Follow-up:** {literal(follow_up.get('question'))} "
                          f"({'scheduled' if round_.get('follow_up_scheduled') else 'not scheduled'})", ""]
        usage = report["accounting"]
        lines += ["## Execution record", "",
                  f"All worker and planning reservations · {usage['total']['charges']}. "
                  f"Unknown token totals on {usage['total']['missing_usage']} attempts.", ""]
        for material in export["charter"].get("supplied_material", []):
            lines.append(f"- Supplied context · {material['bytes']} bytes · `{material['sha256']}`")

        if report["attempts"]:
            lines += ["| Assignment | State | Phase | Failure | Output SHA-256 |",
                      "|---|---|---|---|---|"]
            for attempt in report["attempts"]:
                lines.append(
                    f"| {self._md_cell(attempt['assignment'])} | {self._md_cell(attempt['state'])} | "
                    f"{self._md_cell(attempt.get('phase'))} | {self._md_cell(attempt.get('failure'))} | "
                    f"`{self._md_cell(attempt.get('output_sha256'))}` |")
        else:
            lines.append("No worker attempts are recorded.")
        lines += ["", "## Verification", "",
                  f"**Receipts reproduced:** {reproduced if reproduced is not None else 'verification failed'}",
                  "",
                  "```bash",
                  "commons project --db <project.sqlite> verify",
                  "commons project --db <project.sqlite> status",
                  "```",
                  "",
                  "A receipt applies only to the registered claim scope. A source digest establishes byte",
                  "identity, not authenticity or semantic entailment. Provider cost may be unknown. A",
                  "completed project is not scientific truth outside the registered scope. Independent",
                  "review means a separate assignment context, not a different model family, training,",
                  "priors or hardware.",
                  ""]
        return "\n".join(lines)

    def project_replication_packet(self, project_id):
        path = self.project_path(project_id)
        with closing(ProjectStore(path, read_only=True)) as store:
            export = store.export()
        report = self._report_from_export(export, path)
        try:
            reproduced = verify_project(export)
        except (ValueError, OSError):
            reproduced = None
        claims = []
        for round_ in report["rounds"]:
            for claim in round_["claims"]:
                assertion = claim.get("claim") or {}
                receipt = claim.get("receipt") or {}
                claims.append({
                    "round": round_["round"], "id": claim["id"],
                    "statement": assertion.get("statement"),
                    "source": assertion.get("source"),
                    "asserted": assertion.get("asserted"),
                    "disposition": claim["disposition"], "reason": claim.get("reason"),
                    "relation": claim.get("relation"),
                    "evidence_class": claim.get("evidence_class"),
                    "scope": receipt.get("scope"),
                    "claim_sha256": receipt.get("claim_sha256"),
                    "method": receipt.get("method"),
                    "receipt_outcome": receipt.get("outcome"),
                    "negative_control": receipt.get("negative_control"),
                })
        project = report["project"]
        return {
            "schema": "commons-replication-packet/1",
            "visibility": "private",
            "accounting": report["accounting"],
            "supplied_material": [{"bytes": r["bytes"], "sha256": r["sha256"]}
                                  for r in export["charter"].get("supplied_material", [])],
            "planning": [{k: row.get(k) for k in ("version", "outcome", "usage", "charge", "digest")}
                         for row in export["charter"].get("planning", [])],
            "simulated": project["demo"],
            "simulated_label": ("Simulated sample — no AI inference or provider dispatch occurred."
                                if project["demo"] else None),
            "project": {
                "id": project["id"], "title": project["title"], "question": project["question"],
                "state": project["state"], "profile": project["profile"], "mode": project["mode"],
                "parent": project.get("parent"), "charter_sha256": project["charter_sha256"],
                "policy_sha256": project["policy_sha256"], "allowance": project["allowance"],
                "workers": project["workers"], "counts": project["counts"],
            },
            "sources": report["sources"],
            "claims": claims,
            "rounds": [{"round": item["round"], "status": item["status"],
                        "reason": item.get("reason"),
                        "independent_review": item.get("independent_review"),
                        "severe_failures": item.get("severe_failures", []),
                        "report_sha256": item.get("report_sha256"),
                        "review_sha256": item.get("review_sha256")}
                       for item in report["rounds"]],
            "attempts": [{"assignment": item["assignment"], "state": item["state"],
                          "phase": item.get("phase"), "failure": item.get("failure"),
                          "output_sha256": item.get("output_sha256"),
                          "telemetry": item.get("telemetry")}
                         for item in report["attempts"]],
            "verification": {
                "receipts_reproduced": reproduced,
                "status": "reproduced" if reproduced is not None else "verification_failed",
                "command": "commons project --db <project.sqlite> verify",
            },
            "limitations": [
                "A receipt applies only to the registered claim scope.",
                "A source digest establishes identity, not authenticity or semantic entailment.",
                "Provider cost may be unknown.",
                "Completion is not scientific truth outside the registered scope.",
                "Independent review means a separate assignment context, not a different model family, training, priors or hardware.",
            ],
        }

    def source_detail(self, project_id, source_id):
        export = self.project_export(project_id)
        row = export["sources"].get(source_id)
        if row is None:
            raise not_found("source")
        text = row.get("text")
        if not isinstance(text, str):
            text = ""
        return {
            "id": source_id,
            "origin": row.get("origin"),
            "origin_status": row.get("origin_status"),
            "status": row.get("status"),
            "trusted": row.get("trusted"),
            "sha256": row.get("sha256"),
            "byte_length": len(text.encode("utf-8")),
            "text": text[:262_144],
            "truncated": len(text.encode("utf-8")) > 262_144,
            "attempts": row.get("attempts", []),
        }

    def verify_project(self, project_id):
        path = self.project_path(project_id)
        with closing(ProjectStore(path, read_only=True)) as store:
            count = verify_project(store.export())
        return {"qualification_receipts_reproduced": count, "checked_at": _now()}

    # ------------------------------------------------------------------ runs
    def _run_path(self, project_id):
        return self.runs_dir / f"run-{project_id}.json"

    def _read_run(self, project_id):
        path = self._run_path(project_id)
        if not path.is_file():
            return None
        try:
            value = self._read_json(path)
            return value if isinstance(value, dict) else None
        except (OSError, ValueError):
            return None

    def _find_run_by_key(self, project_id, idempotency_key):
        if not idempotency_key:
            return None
        candidates = []
        current = self._read_run(project_id)
        if current:
            candidates.append(current)
        for path in self.runs_dir.glob("history/run-*.json"):
            try:
                value = self._read_json(path)
            except (OSError, ValueError):
                continue
            if isinstance(value, dict):
                candidates.append(value)
        for value in candidates:
            if (value.get("project_id") == project_id
                    and value.get("idempotency_key") == idempotency_key):
                return value
        return None

    def _write_run(self, project_id, value):
        previous = self._read_run(project_id)
        if previous and previous.get("id") and previous.get("id") != value.get("id"):
            try:
                self._atomic_json(self.runs_dir / "history" / f"{previous['id']}.json", previous)
            except OSError:
                pass
        self._atomic_json(self._run_path(project_id), value)

    def current_run(self, project_id):
        with self._run_lock:
            value = self._read_run(project_id)
            if not value or value.get("state") not in ACTIVE_RUN_STATES:
                return value
            active = self._active.get(value.get("id"))
            if active and active["thread"].is_alive():
                return value
            try:
                lock = acquire_runner_lock(str(self.project_path(project_id)) + ".runner.lock")
            except (RuntimeError, GuiError):
                return value
            try:
                # Another supervisor can publish its terminal record between
                # our first read and acquiring the lock. Never rewrite that state.
                value = self._read_run(project_id)
                if value and value.get("state") in ACTIVE_RUN_STATES:
                    value.update(state="interrupted", updated_at=_now(),
                                 error="The host process stopped before this run settled.")
                    self._write_run(project_id, value)
                return value
            finally:
                release_runner_lock(lock)

    def _recover_runs(self):
        for path in self.runs_dir.glob("run-*.json"):
            project_id = path.stem.removeprefix("run-")
            if safe_path_id(project_id):
                try:
                    self.current_run(project_id)
                except OSError:
                    pass

    def start_run(self, project_id, idempotency_key=None):
        with self._run_lock:
            path = self.project_path(project_id)
            with closing(ProjectStore(path, read_only=True)) as store:
                project, charter = store.project()
                export = store.export()
            summary = self._summary_from_export(export, path)
            mode = charter.get("mode", "live")
            current = self.current_run(project_id)
            if idempotency_key:
                existing = self._find_run_by_key(project_id, idempotency_key)
                if existing:
                    return existing
            if current and current.get("state") in ACTIVE_RUN_STATES:
                raise conflict("ALREADY_RUNNING", "This project already has an active run.")
            if summary["state"] not in ("ready",):
                raise conflict("PROJECT_NOT_READY",
                               "Resume a paused or recoverably blocked project before starting it.")
            try:
                require_source_permission(charter, export["sources"], project["digest"])
            except ValueError as exc:
                raise conflict("SOURCE_PERMISSION_REQUIRED", str(exc)) from None
            preflight = None
            if mode == "live":
                preflight = self._read_preflight(project_id, project["digest"])
                if not preflight:
                    raise GuiError("PREFLIGHT_REQUIRED",
                                   "Check provider usage and isolation for this charter before starting.",
                                   status=409)
            try:
                lock = acquire_runner_lock(str(path) + ".runner.lock")
            except RuntimeError:
                raise conflict("ALREADY_RUNNING", "Another process is already running this project.")
            run_id = "run-" + uuid4().hex[:16]
            record = {
                "schema": "commons-gui-run/1",
                "id": run_id,
                "project_id": project_id,
                "state": "launching",
                "worker": "demo" if mode == "demo" else "live",
                "started_at": _now(),
                "updated_at": _now(),
                "pid": os.getpid(),
                "idempotency_key": idempotency_key,
                "stop_requested": False,
                "pause_requested": False,
                "pause_settled": False,
                "last_result": None,
                "error": None,
            }
            self._write_run(project_id, record)
            thread = threading.Thread(
                target=self._supervise, args=(project_id, path, mode, record, lock, preflight),
                name=f"commons-run-{run_id}", daemon=True,
            )
            self._active[run_id] = {"thread": thread, "project_id": project_id}
            thread.start()
            return record

    def _supervise(self, project_id, path, mode, record, lock, preflight):
        store = None
        worker = None
        scope = None
        final_state = "failed"
        error = None
        try:
            from ..archive import require_local_history
            store = ProjectStore(path)
            require_local_history(store.db)
            project, charter = store.project()
            if charter["id"] != project_id or charter.get("mode", "live") != mode:
                raise CodexUnavailable("The queued project changed before launch.")
            require_source_permission(charter, store.sources(), project["digest"])
            if mode == "demo":
                worker = DemoWorker()
            else:
                if not preflight or self._read_preflight(project_id, project["digest"]) != preflight:
                    raise CodexUnavailable("Provider preflight changed or expired before launch.")
                home, executable = preflight["codex_home"], preflight["executable"]
                if not executable:
                    raise CodexUnavailable("Codex CLI was not found")
                if not home:
                    raise CodexUnavailable("Choose an isolated Codex profile before starting")
                # The worker must not see drafts, other projects or app data.
                scope = TemporaryDirectory(prefix="commons-gui-run-")
                worker = CodexWorker(executable=executable, cwd=scope.name,
                                     codex_home=home)
            worker.__enter__()
            record.update({"state": "running", "updated_at": _now()})
            self._write_run(project_id, record)
            while True:
                current = self._read_run(project_id) or record
                if current.get("stop_requested"):
                    final_state, error = self._stop_final(project_id, store, worker, record,
                                                          current.get("error"))
                    break
                project, _ = store.project()
                if project["state"] == "paused":
                    settled, uncertain = self._settle_pause(project_id, store, worker, record)
                    if uncertain:
                        final_state = "needs_reconciliation"
                        error = "A provider turn was still unsettled when pause was requested; reconcile it before resuming."
                    elif settled:
                        final_state = "paused"
                    else:
                        final_state = "needs_reconciliation"
                        error = "Pause did not reach a confirmed safe point; the recorded outcome remains uncertain."
                    break
                if project["state"] == "stopped":
                    final_state, error = self._stop_final(project_id, store, worker, record,
                                                          current.get("error"))
                    break
                if project["state"] in ("completed", "exhausted", "blocked"):
                    final_state = project["state"]
                    break
                result = run_project(store, worker, wait_seconds=120, poll_seconds=1)
                record.update({"last_result": result, "updated_at": _now()})
                self._write_run(project_id, record)
                if result == "paused":
                    settled, uncertain = self._settle_pause(project_id, store, worker, record)
                    if uncertain:
                        final_state = "needs_reconciliation"
                        error = "A provider turn was still unsettled when pause was requested; reconcile it before resuming."
                    elif settled:
                        final_state = "paused"
                    else:
                        final_state = "needs_reconciliation"
                        error = "Pause did not reach a confirmed safe point; the recorded outcome remains uncertain."
                    break
                if result == "stopped":
                    final_state, error = self._stop_final(project_id, store, worker, record, error)
                    break
                if result in ("completed", "exhausted", "blocked"):
                    final_state = result
                    break
                if result == "awaiting_connection":
                    final_state = "awaiting_connection"
                    error = "The provider connection was interrupted before dispatch."
                    break
                if result == "awaiting_reconciliation":
                    final_state = "needs_reconciliation"
                    error = "An earlier provider attempt has an unknown outcome. Reconcile before retrying."
                    break
                if result == "awaiting_progress":
                    continue
        except CodexUnavailable as exc:
            final_state, error = "blocked", str(exc)
        except CodexWorkerError as exc:
            final_state, error = "failed", str(exc)
        except (ValueError, OSError) as exc:
            final_state, error = "failed", str(exc)
        except BaseException as exc:  # pragma: no cover - last-resort containment
            final_state, error = "failed", f"Unexpected host failure: {type(exc).__name__}"
        finally:
            if worker is not None:
                try:
                    worker.__exit__(None, None, None)
                except Exception:
                    pass
            if store is not None:
                try:
                    store.close()
                except Exception:
                    pass
            if scope is not None:
                try:
                    scope.cleanup()
                except Exception:
                    pass
            with self._run_lock:
                try:
                    final = self._read_run(project_id) or record
                    final.update({"state": final_state, "updated_at": _now(), "finished_at": _now(),
                                  "error": error})
                    if record.get("pause_settled"):
                        final["pause_settled"] = True
                    if record.get("last_result"):
                        final["last_result"] = record["last_result"]
                    self._write_run(project_id, final)
                finally:
                    self._active.pop(record["id"], None)
                    release_runner_lock(lock)

    def _reconcile_quietly(self, store, worker):
        try:
            reconcile_project(store, worker)
        except (CodexWorkerError, ValueError, OSError):
            return

    def _active_phases(self, store):
        try:
            return {row["phase"] for row in store.export()["execution"]
                    if row.get("phase") in {"start_fenced", "running", "unknown"}}
        except (ValueError, OSError):
            return {"unknown"}

    def _settle_pause(self, project_id, store, worker, record):
        """Block new work, then wait for the fenced provider step to settle."""
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            current = self._read_run(project_id) or record
            if current.get("stop_requested"):
                return False, False
            self._reconcile_quietly(store, worker)
            phases = self._active_phases(store)
            if "unknown" in phases:
                return False, True
            if not ({"start_fenced", "running"} & phases):
                record["pause_settled"] = True
                return True, False
            record.update({"updated_at": _now(), "state": "pausing"})
            self._write_run(project_id, record)
            time.sleep(2)
        return False, False

    def _settle_stop(self, project_id, store, worker, record):
        """Request cancellation, then retain any outcome that cannot be confirmed."""
        self._interrupt_active(store, worker)
        deadline = time.monotonic() + getattr(self, "stop_grace_seconds", 30)
        while time.monotonic() < deadline:
            self._reconcile_quietly(store, worker)
            phases = self._active_phases(store)
            if "unknown" in phases:
                return False
            if not ({"start_fenced", "running"} & phases):
                return True
            record.update({"updated_at": _now(), "state": "stopping"})
            self._write_run(project_id, record)
            time.sleep(2)
        return False

    def _stop_final(self, project_id, store, worker, record, current_error=None):
        """Return a terminal state only when cancellation is confirmed."""
        confirmed = self._settle_stop(project_id, store, worker, record)
        if confirmed:
            return "stopped", current_error
        return "needs_reconciliation", (
            "Stop did not reach a confirmed safe point; the provider outcome "
            "remains uncertain and is retained in the ledger."
        )

    def _interrupt_active(self, store, worker):
        try:
            for row in store.export()["execution"]:
                if row.get("phase") in {"start_fenced", "running"} and row.get("thread_id") and row.get("turn_id"):
                    try:
                        worker.interrupt(row["thread_id"], row["turn_id"])
                    except (CodexWorkerError, OSError):
                        continue
        except (ValueError, OSError):
            return

    def pause_project(self, project_id, reason):
        path = self.project_path(project_id)
        with closing(ProjectStore(path)) as store:
            store.control("paused", reason)
        with self._run_lock:
            record = self.current_run(project_id)
            if record and record.get("state") in ACTIVE_RUN_STATES:
                if record.get("id") not in self._active:
                    return {"project": self.project_summary(project_id), "run": record}
                record.update({"state": "pausing", "pause_requested": True, "updated_at": _now()})
                self._write_run(project_id, record)
        return {"project": self.project_summary(project_id), "run": self.current_run(project_id)}

    def resume_project(self, project_id, reason):
        path = self.project_path(project_id)
        with closing(ProjectStore(path)) as store:
            project, charter = store.project()
            if project["state"] not in ("paused", "blocked"):
                raise conflict("NOT_PAUSED", "Only a paused or recoverably blocked project can resume.")
            if (charter.get("mode", "live") == "live"
                    and not self._read_preflight(project_id, project["digest"])):
                raise conflict("PREFLIGHT_REQUIRED", "Check usage and isolation before resuming.")
            store.control("ready", reason)
        return self.start_run(project_id)

    def stop_project(self, project_id, reason):
        path = self.project_path(project_id)
        with closing(ProjectStore(path)) as store:
            store.control("stopped", reason)
        with self._run_lock:
            record = self.current_run(project_id)
            if record and record.get("state") in ACTIVE_RUN_STATES:
                if record.get("id") not in self._active:
                    return {"project": self.project_summary(project_id), "run": record}
                record.update({"state": "stopping", "stop_requested": True, "updated_at": _now()})
                self._write_run(project_id, record)
            else:
                record = {"schema": "commons-gui-run/1", "id": "run-" + uuid4().hex[:16],
                          "project_id": project_id, "state": "stopped", "worker": "demo" if self.project_summary(project_id)["demo"] else "live",
                          "started_at": _now(), "updated_at": _now(), "finished_at": _now(),
                          "pid": os.getpid(), "stop_requested": True,
                          "pause_requested": False, "pause_settled": False,
                          "last_result": None, "error": None}
                self._write_run(project_id, record)
        return {"project": self.project_summary(project_id), "run": self.current_run(project_id)}

    def reconcile_now(self, project_id):
        path = self.project_path(project_id)
        summary = self.project_summary(project_id)
        try:
            lock = acquire_runner_lock(str(path) + ".runner.lock")
        except RuntimeError:
            raise conflict("ALREADY_RUNNING", "Another process is already running this project.")
        try:
            with closing(ProjectStore(path)) as store:
                with TemporaryDirectory(prefix="commons-gui-reconcile-") as scope:
                    if summary["demo"]:
                        worker = DemoWorker()
                    else:
                        home = self.settings().get("codex_home")
                        if not home or not Path(home).is_dir():
                            raise GuiError("ISOLATION_REQUIRED",
                                           "Choose an isolated Codex profile before reconciling.", status=409)
                        executable = self.find_codex()
                        if not executable:
                            raise GuiError("PROVIDER_NOT_CONFIGURED", "Codex CLI was not found.", status=409)
                        worker = CodexWorker(executable=executable, cwd=scope,
                                             codex_home=home)
                    with worker:
                        results = reconcile_project(store, worker)
            return {"reconciled": results, "project": self.project_summary(project_id)}
        finally:
            release_runner_lock(lock)

    # --------------------------------------------------------------- read DTOs
    def _report_from_export(self, export, path):
        charter = export["charter"]
        summary = self._summary_from_export(export, path)
        attempts = export["study"]["attempts"]
        accepted = {row["ticket"]: row for row in attempts if row["state"] == "accepted"}
        by_assignment = {}
        for row in attempts:
            by_assignment.setdefault(row["assignment"], []).append(row)

        def parsed(assignment):
            row = accepted.get(next((item["ticket"] for item in by_assignment.get(assignment, [])
                                     if item["state"] == "accepted"), None))
            if not row:
                return None
            try:
                return parse_output("agenda" if assignment == "agenda"
                                    else "review" if assignment.startswith("review")
                                    else "investigate", row["output"])
            except (ValueError, TypeError):
                return None

        rounds = []
        for item in export["qualification"]:
            result = item["result"]
            number = item["round"]
            report_row = accepted.get(item["report_ticket"])
            review_row = accepted.get(item["review_ticket"])
            investigation = None
            review = None
            if report_row:
                try:
                    investigation = parse_output("investigate", report_row["output"])
                except (ValueError, TypeError):
                    investigation = None
            if review_row:
                try:
                    review = parse_output("review", review_row["output"])
                except (ValueError, TypeError):
                    review = None
            # Compute outside the model payload. Historical outputs may themselves
            # contain arbitrary fields named "checks" or "verified".
            material = charter.get("supplied_material", [])
            checks = []
            if investigation:
                checks = quotation_checks(material, {"result": investigation["report"],
                    "citations": investigation.get("packet_citations", [])})
                for check in checks:
                    if check["span"]:
                        source = material[int(check["source"][1:])-1]
                        offset = source["text"].index(check["quote"])
                        end = offset + len(check["quote"])
                        check.update(name=source["name"], digest=source["sha256"],
                                     before=source["text"][max(0, offset-240):offset],
                                     after=source["text"][end:end+240])
            rounds.append({
                "packet_checks": checks, "packet_size": len(material),
                "round": number,
                "status": result.get("status"),
                "exploratory": bool(result.get("exploratory")),
                "scope": result.get("scope"),
                "reason": result.get("reason"),
                "independent_review": bool(result.get("independent_review")),
                "claims": result.get("claims", []),
                "severe_failures": result.get("severe_failures", []),
                "follow_up": result.get("follow_up"),
                "follow_up_scheduled": bool(result.get("follow_up_scheduled")),
                "design_review": result.get("design_review"),
                "investigation": investigation,
                "review": review,
                "report_sha256": result.get("report_sha256"),
                "review_sha256": result.get("review_sha256"),
                "investigator": result.get("investigator"),
                "reviewer": result.get("reviewer"),
            })
        agenda = parsed("agenda")
        latest = rounds[-1] if rounds else None
        sources = []
        for source_id, row in export["sources"].items():
            text = row.get("text")
            sources.append({
                "id": source_id,
                "origin": row.get("origin"),
                "origin_status": row.get("origin_status"),
                "status": row.get("status"),
                "trusted": row.get("trusted"),
                "sha256": row.get("sha256"),
                "byte_length": len(text.encode("utf-8")) if isinstance(text, str) else 0,
                "attempts": len(row.get("attempts", [])),
            })
        execution = export["execution"]
        phases = {}
        for row in execution:
            phases[row["phase"]] = phases.get(row["phase"], 0) + 1
        accounting = project_usage(export, charter.get("planning", []))
        totals = accounting["total"]
        telemetry = {k: totals[k] for k in ("input_tokens", "output_tokens", "reasoning_tokens", "tool_calls")}
        telemetry.update(cost_usd=totals["cost"] if totals["attempts"] else None,
                         unknown_costs=totals["missing"]["cost"])
        return {
            "project": summary,
            "simulated": summary["demo"],
            "simulated_label": ("Sample workspace — simulated data. No AI inference or provider dispatch occurred."
                                if summary["demo"] else None),
            "charter": {
                "text": charter["charter"],
                "title": charter.get("title"),
                "question": charter.get("question"),
                "profile": charter.get("profile", "verified"),
                "mode": charter.get("mode", "live"),
                "memory": charter.get("memory"),
                "strategy": charter.get("strategy"),
                "workers": charter["workers"],
                "allowance": charter["allowance"],
                "parent": charter.get("parent"),
            },
            "agenda": agenda,
            "rounds": rounds,
            "latest": latest,
            "sources": sources,
            "perspectives": {
                "agenda": agenda,
                "rounds": [{
                    "round": item["round"],
                    "investigation": item["investigation"],
                    "review": item["review"],
                    "claims": item["claims"],
                    "status": item["status"],
                } for item in rounds],
                "collective": None,
            },
            "accounting": {
                **accounting,
                "turns_allowed": charter["allowance"]["turns"],
                "turns_reserved": len(execution),
                "rounds_allowed": charter["allowance"]["rounds"],
                "rounds_recorded": len(rounds),
                "execution_phases": phases,
                "attempts": len(attempts),
                "accepted": sum(row["state"] == "accepted" for row in attempts),
                "failed": sum(row["state"] == "failed" for row in attempts),
                "usage": telemetry,
                "cost_known": telemetry["cost_usd"] is not None and telemetry["unknown_costs"] == 0,
            },
            "verification": {
                "status": latest["status"] if latest else "unqualified",
                "exploratory": bool(latest and latest["exploratory"]),
                "receipts": [claim.get("receipt") for claim in (latest["claims"] if latest else [])
                             if claim.get("receipt")],
                "negative_controls": [claim.get("receipt", {}).get("negative_control")
                                      for claim in (latest["claims"] if latest else [])
                                      if claim.get("receipt")],
                "reproduced": None,
            },
            "attempts": [{
                "assignment": row["assignment"],
                "ticket": row["ticket"],
                "state": row["state"],
                "failure": row.get("failure"),
                "output_sha256": row.get("output_digest"),
                "started_at": row.get("started_at"),
                "finished_at": row.get("finished_at"),
                "telemetry": row.get("telemetry"),
                "phase": next((item["phase"] for item in execution
                               if item["ticket"] == row["ticket"]), None),
            } for row in attempts],
            "events": export["study"]["events"][-200:],
            "collective": None,
        }

    def search(self, query):
        from . import library
        return library.query(self, query)

    # -------------------------------------------------------------- archives
    def export_archive_bytes(self, project_id):
        path = self.project_path(project_id)
        with TemporaryDirectory(prefix="commons-gui-export-") as folder:
            output = Path(folder) / f"{project_id}.commons.zip"
            with closing(ProjectStore(path, read_only=True)) as store:
                manifest = export_archive(store, output)
            return output.read_bytes(), f"{project_id}.commons.zip", manifest

    @staticmethod
    def _upload_token(meta):
        # The confirmation URL pins both the exact bytes and the preview displayed.
        fields = {k: v for k, v in meta.items() if k != "token"}
        return hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()[:32]

    @staticmethod
    def _copy_upload(stream, snapshot):
        checksum = hashlib.sha256()
        total = 0
        while chunk := stream.read(1024 * 1024):
            total += len(chunk)
            if total > MAX_UPLOAD:
                raise GuiError("ARCHIVE_TOO_LARGE", "The archive exceeds the 128 MiB upload limit.", status=413)
            checksum.update(chunk)
            snapshot.write(chunk)
        if total < 4:
            raise GuiError("ARCHIVE_INVALID", "The uploaded file is not a Commons archive.")
        snapshot.seek(0)
        return total, checksum.hexdigest()

    def stage_archive(self, stream):
        with TemporaryFile() as snapshot:
            total, digest = self._copy_upload(stream, snapshot)
            preview = self._preview_archive_file(snapshot)
            meta = {"schema": "commons-gui-upload/2", "nonce": uuid4().hex,
                    "sha256": digest, "size": total, "uploaded_at": _now(), "preview": preview}
            token = meta["token"] = self._upload_token(meta)
            path = self.staging_dir / f"{token}.zip"
            snapshot.seek(0)
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            try:
                with os.fdopen(fd, "wb") as output:
                    shutil.copyfileobj(snapshot, output)
                    output.flush()
                    os.fsync(output.fileno())
                self._atomic_json(self.staging_dir / f"{token}.json", meta)
            except BaseException:
                path.unlink(missing_ok=True)
                raise
            return meta

    def _preview_archive_file(self, snapshot):
        with TemporaryDirectory(prefix="commons-gui-restore-preview-") as folder:
            database = Path(folder) / "preview.sqlite"
            try:
                restore_archive(snapshot, database)
            except (ValueError, OSError, RuntimeError, BadZipFile, sqlite3.Error, KeyError, TypeError) as exc:
                raise GuiError("ARCHIVE_INVALID", "The project archive is invalid or damaged.", status=422) from exc
            with closing(ProjectStore(database, read_only=True)) as store:
                export = store.export()
            return self._summary_from_export(export, database)

    def _upload_meta(self, token):
        if not isinstance(token, str) or not TOKEN_PATTERN.fullmatch(token):
            raise not_found("upload")
        path = self.staging_dir / f"{token}.json"
        if not path.is_file():
            raise not_found("upload")
        try:
            meta = self._read_json(path)
            if (not isinstance(meta, dict) or meta.get("schema") != "commons-gui-upload/2"
                    or meta.get("token") != token or self._upload_token(meta) != token):
                raise ValueError("Invalid or expired preview")
        except (OSError, ValueError, RecursionError):
            raise GuiError("UPLOAD_CORRUPT", "This preview is no longer valid. Upload the archive again.",
                           status=409) from None
        if not (self.staging_dir / f"{token}.zip").is_file():
            raise not_found("upload")
        return meta

    def preview_archive(self, token):
        return self._upload_meta(token)

    def commit_archive(self, token):
        meta = self._upload_meta(token)
        project_id = meta["preview"]["id"]
        if not safe_path_id(project_id):
            raise GuiError("ARCHIVE_INVALID", "The archive project identity is not safe for a local file path.",
                           status=422)
        if project_id == "demo-sensor-calibration":
            raise conflict("ARCHIVE_CONFLICT", "The sample project identity is reserved; nothing was overwritten.")
        target = self.projects_dir / f"{project_id}.sqlite"
        if target.is_file():
            raise conflict("ARCHIVE_CONFLICT", "A project with this identity already exists; nothing was overwritten.")
        try:
            # Restore only the snapshot that passed confirmation, never reopen a mutable path.
            with TemporaryFile() as snapshot:
                with (self.staging_dir / f"{token}.zip").open("rb") as source:
                    total, digest = self._copy_upload(source, snapshot)
                if total != meta["size"] or digest != meta["sha256"]:
                    raise conflict("UPLOAD_CORRUPT", "The archive changed after preview. Upload it again.")
                restore_archive(snapshot, target)
        except (ValueError, OSError, RuntimeError, sqlite3.Error, KeyError, TypeError) as exc:
            raise GuiError("ARCHIVE_INVALID", "The project archive could not be restored.", status=422) from exc
        (self.staging_dir / f"{token}.zip").unlink(missing_ok=True)
        (self.staging_dir / f"{token}.json").unlink(missing_ok=True)
        return self.project_summary(project_id)

    def _cleanup_staging(self):
        cutoff = time.time() - 24 * 60 * 60
        for path in self.staging_dir.iterdir():
            try:
                if path.is_file() and path.stat().st_mtime < cutoff:
                    path.unlink()
            except OSError:
                continue

    # ------------------------------------------------------------- collective
    def _collective_error(self, exc):
        message = str(exc)
        if message == "STALE_VERSION":
            return conflict("STALE_VERSION", "This inquiry changed in another window. Reload it before editing.")
        if message == "ALREADY_RUNNING":
            return conflict("ALREADY_RUNNING", "This inquiry already has an active collective run.")
        if message == "APPROVAL_REQUIRED":
            return conflict("APPROVAL_REQUIRED", "Approve the current collective scope before starting.")
        if message == "APPROVAL_STALE":
            return conflict("APPROVAL_STALE", "The collective scope changed after approval. Review and approve it again.")
        if message == "PREFLIGHT_REQUIRED":
            return conflict("PREFLIGHT_REQUIRED", "Run a current provider preflight before approving or starting.")
        return GuiError("INVALID_COLLECTIVE", message, status=400)

    def _collective_sample(self):
        try:
            path = ensure_demo_collective(self.data_dir)
        except (OSError, RuntimeError, ValueError) as exc:
            raise GuiError("COLLECTIVE_UNAVAILABLE",
                           f"The sample collective could not be prepared: {type(exc).__name__}", status=503)
        from ..store import CommonsStore
        with closing(CommonsStore(str(path), read_only=True)) as store:
            row = store.latest_round()
            if not row:
                return {"rounds": [], "experimental": True, "live_enabled": False,
                        "simulated": True, "artifacts": [], "attempts": []}
            report = store.report(row["id"])
            return {
                "experimental": True,
                "live_enabled": False,
                "simulated": True,
                "label": "Simulated sample — no AI inference or provider dispatch occurred.",
                "round": report["round"],
                "artifacts": report["artifacts"],
                "attempts": [{key: item.get(key) for key in
                              ("id", "kind", "model", "status", "reported_cost_usd", "created_at")}
                             for item in report["attempts"]],
            }

    def collective_overview(self):
        sample = None
        sample_error = None
        try:
            sample = self._collective_sample()
        except GuiError as exc:
            sample_error = exc.message
        return {
            "experimental": True,
            "live_enabled": True,
            "scientific_claim": None,
            "sample": sample,
            "sample_error": sample_error,
            "inquiries": self.collective.list_inquiries(),
        }

    def collective_create(self, body):
        try:
            return self.collective.create(
                body.get("question"), title=body.get("title"),
                participants=body.get("participants"), evidence=body.get("evidence"),
                max_calls=body.get("max_calls", 6), charter=body.get("charter"),
            )
        except ValueError as exc:
            raise self._collective_error(exc) from None

    def collective_get(self, inquiry_id):
        try:
            return self.collective.get(inquiry_id)
        except FileNotFoundError:
            raise not_found("collective inquiry") from None
        except ValueError as exc:
            raise self._collective_error(exc) from None

    def collective_detail(self, inquiry_id):
        try:
            return self.collective.detail(inquiry_id)
        except FileNotFoundError:
            raise not_found("collective inquiry") from None
        except ValueError as exc:
            raise self._collective_error(exc) from None

    def collective_update(self, inquiry_id, body, expected_version):
        try:
            return self.collective.update(inquiry_id, body, expected_version)
        except FileNotFoundError:
            raise not_found("collective inquiry") from None
        except ValueError as exc:
            raise self._collective_error(exc) from None

    def collective_delete(self, inquiry_id):
        try:
            return self.collective.delete(inquiry_id)
        except FileNotFoundError:
            raise not_found("collective inquiry") from None
        except ValueError as exc:
            raise self._collective_error(exc) from None

    def collective_preflight(self, inquiry_id):
        try:
            return self.collective.preflight(inquiry_id)
        except FileNotFoundError:
            raise not_found("collective inquiry") from None
        except ValueError as exc:
            raise GuiError("PREFLIGHT_FAILED", str(exc), status=409) from None

    def collective_approve(self, inquiry_id, body):
        try:
            return self.collective.approve(inquiry_id, body.get("version"), body.get("confirmations"))
        except FileNotFoundError:
            raise not_found("collective inquiry") from None
        except ValueError as exc:
            raise self._collective_error(exc) from None

    def collective_start(self, inquiry_id, idempotency_key=None):
        try:
            run = self.collective.start(inquiry_id, idempotency_key)
            return {"inquiry": self.collective.get(inquiry_id), "run": run}
        except FileNotFoundError:
            raise not_found("collective inquiry") from None
        except ValueError as exc:
            raise self._collective_error(exc) from None

    def collective_run(self, inquiry_id):
        try:
            self.collective.get(inquiry_id)
            return {"run": self.collective.current_run(inquiry_id)}
        except FileNotFoundError:
            raise not_found("collective inquiry") from None
        except ValueError as exc:
            raise self._collective_error(exc) from None

    def collective_pause(self, inquiry_id, reason):
        try:
            return self.collective.pause(inquiry_id, reason)
        except FileNotFoundError:
            raise not_found("collective inquiry") from None
        except ValueError as exc:
            raise self._collective_error(exc) from None

    def collective_resume(self, inquiry_id, reason):
        try:
            run = self.collective.resume(inquiry_id, reason)
            return {"inquiry": self.collective.get(inquiry_id), "run": run}
        except FileNotFoundError:
            raise not_found("collective inquiry") from None
        except ValueError as exc:
            raise self._collective_error(exc) from None

    def collective_stop(self, inquiry_id, reason):
        try:
            return self.collective.stop(inquiry_id, reason)
        except FileNotFoundError:
            raise not_found("collective inquiry") from None
        except ValueError as exc:
            raise self._collective_error(exc) from None

    def collective_reconcile(self, inquiry_id):
        try:
            return self.collective.reconcile(inquiry_id)
        except FileNotFoundError:
            raise not_found("collective inquiry") from None
        except ValueError as exc:
            raise self._collective_error(exc) from None

    def collective_export_bytes(self, inquiry_id):
        try:
            return self.collective.export_bytes(inquiry_id)
        except FileNotFoundError:
            raise not_found("collective inquiry") from None
        except ValueError as exc:
            raise self._collective_error(exc) from None
        except sqlite3.Error as exc:
            raise GuiError("COLLECTIVE_UNAVAILABLE",
                           f"The collective ledger could not be read: {type(exc).__name__}",
                           status=503) from None

    def collective_report(self):
        """Backward-compatible sample endpoint; live records use the overview."""
        return self._collective_sample()

    # ------------------------------------------------------------ diagnostics
    def diagnostics(self):
        free = shutil.disk_usage(self.data_dir).free
        return {
            "app_version": APP_VERSION,
            "instance_id": self.instance["id"],
            "pid": os.getpid(),
            "platform": platform.platform(),
            "python": sys.version.split()[0],
            "data_dir": str(self.data_dir),
            "project_count": len(list(self.projects_dir.glob("*.sqlite"))),
            "demo_available": self._demo_path().is_file(),
            "codex": self.provider_status(),
            "disk_free_bytes": free,
        }
