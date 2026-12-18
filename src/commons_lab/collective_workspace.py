"""Operational inquiry records and supervised runs for the live collective.

The ``CommonsStore`` round remains the single research authority for artifacts,
attempts and events. This module adds the operational records a graphical user
needs around that authority: the editable inquiry, explicit approval, provider
preflight, a supervised run heartbeat and a pause/stop control. It does not
create a second research engine or a second copy of the findings.
"""

from __future__ import annotations

from contextlib import closing, contextmanager, suppress
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import threading
import time
from tempfile import TemporaryDirectory
from uuid import uuid4
from zipfile import ZIP_DEFLATED, ZipFile

from .codex_worker import CodexUnavailable, CodexWorker, CodexWorkerError
from .collective_evidence import markdown_checks, quotation_checks, validate_packet
from .collective import CallBudgetExceeded, Collective
from .accounting import summarize
from .providers import CodexBroker, RejectedResponse
from .schema import Researcher, validate_artifact
from .store import CommonsStore, acquire_runner_lock, release_runner_lock

INQUIRY_SCHEMA = "commons-collective-inquiry/1"
RUN_SCHEMA = "commons-collective-run/1"
SAFE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
MODEL_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.:/-]{0,127}")
PREFLIGHT_TTL = timedelta(minutes=15)
MAX_CALLS = 24
MIN_PARTICIPANTS = 2
MAX_PARTICIPANTS = 4
ACTIVE_RUN_STATES = {"launching", "running", "pausing", "stopping"}
TERMINAL_RUN_STATES = {"completed", "paused", "stopped", "blocked", "failed",
                       "interrupted", "needs_reconciliation"}
DEFAULT_PERSPECTIVES = (
    "Consider evidence custody, verification boundaries, failure modes and whether "
    "the proposed test can distinguish the competing explanations.",
    "Consider how a nontechnical user could misunderstand the claim, over-trust a "
    "result, or miss an unresolved disagreement.",
    "Consider a simpler baseline, a concrete counterexample and the cheapest test "
    "that would change the conclusion.",
    "Consider an adjacent field, an unusual source and an assumption that the other "
    "researchers may share.",
)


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


def _dump(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"))


def _text(value, label, limit):
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValueError(f"{label} must be nonempty text up to {limit} characters")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError(f"{label} must be valid UTF-8") from None
    return value.strip()


def safe_id(value):
    return isinstance(value, str) and SAFE_ID.fullmatch(value) is not None


def default_collective_charter(question, participants, max_calls):
    peers = ", ".join(row["name"] for row in participants)
    return (
        f"Investigate this question: {question}\n\n"
        "This is an experimental equal-status collective. Every participant has the same "
        "intellectual standing. Each participant first forms an independent proposal without "
        "seeing any same-round peer proposal, then critiques one rotating peer, then pursues its "
        "own investigation and records its own finding. No participant has editorial veto power, "
        "and consensus is not required. Preserve minority reports, negative results, limitations "
        "and unresolved disagreement.\n\n"
        f"Participants: {peers}.\n\n"
        "Work only from the bounded model reasoning available in this run. Do not claim web, "
        "shell, file, credential or tool access. Do not invent sources. A source URL supplied by "
        "a model is an unchecked label, not evidence. The run has a durable hard cap of "
        f"{max_calls} model calls; this is not a dollar or token guarantee. Stop when the "
        "question cannot be distinguished further within this cap."
    )


def _canonical_config(charter, participants, max_calls):
    return _sha256(_dump({
        "charter": charter,
        "participants": participants,
        "max_calls": max_calls,
        "web_search": False,
        "mode": "live",
    }).encode())


class CollectiveControl:
    """The only pause/stop signal a supervised run observes."""

    def __init__(self):
        self.stop = threading.Event()
        self.pause = threading.Event()

    def request_stop(self):
        self.stop.set()

    def request_pause(self):
        self.pause.set()

    def clear(self):
        self.stop.clear()
        self.pause.clear()


def _clean_participants(rows):
    if not isinstance(rows, list) or not MIN_PARTICIPANTS <= len(rows) <= MAX_PARTICIPANTS:
        raise ValueError(f"choose {MIN_PARTICIPANTS} to {MAX_PARTICIPANTS} participants")
    cleaned = []
    seen = set()
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            raise ValueError("participant must be an object")
        allowed = {"id", "name", "model", "effort", "perspective"}
        if set(row) - allowed:
            raise ValueError("participant contains an unsupported field")
        participant_id = row.get("id") or f"peer-{chr(97 + index)}"
        if not real_id(participant_id) or participant_id in seen:
            raise ValueError("participant identity must be unique and safe")
        seen.add(participant_id)
        name = _text(row.get("name") or f"Researcher {index + 1}", "participant name", 80)
        model = _text(row.get("model"), "participant model", 128)
        effort = _text(row.get("effort") or "low", "participant effort", 32)
        if not MODEL_ID.fullmatch(model) or not MODEL_ID.fullmatch(effort):
            raise ValueError("participant model or effort is not a valid identifier")
        perspective = _text(row.get("perspective") or DEFAULT_PERSPECTIVES[index % len(DEFAULT_PERSPECTIVES)],
                            "participant perspective", 1200)
        cleaned.append({"id": participant_id, "name": name, "model": model,
                        "effort": effort, "perspective": perspective})
    if len({(row["model"], row["effort"]) for row in cleaned}) == 0:
        raise ValueError("participants must have a model")
    return cleaned


def real_id(value):
    return isinstance(value, str) and re.fullmatch(r"[a-z0-9_-]{1,32}", value) is not None


class CollectiveWorkspace:
    """Editable live inquiries over the existing Commons collective ledger."""

    def __init__(self, data_dir, *, settings_provider, codex_finder,
                 broker_factory=None, worker_factory=None, recover=True):
        self.data_dir = Path(data_dir).expanduser().resolve()
        self.collective_dir = self.data_dir / "collective"
        self.runs_dir = self.collective_dir / "runs"
        self.collective_dir.mkdir(parents=True, exist_ok=True)
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        (self.runs_dir / "history").mkdir(parents=True, exist_ok=True)
        self._settings = settings_provider
        self._find_codex = codex_finder
        self._broker_factory = broker_factory
        self._worker_factory = worker_factory
        self._lock = threading.RLock()
        self._run_lock = threading.RLock()
        self._active = {}
        self._controls = {}
        self._recover_runs() if recover else None

    # ------------------------------------------------------------- records
    def _inquiry_path(self, inquiry_id):
        if not safe_id(inquiry_id):
            raise ValueError("invalid inquiry identity")
        return self.collective_dir / f"{inquiry_id}.json"

    def _database_path(self, inquiry_id):
        if not safe_id(inquiry_id):
            raise ValueError("invalid inquiry identity")
        return self.collective_dir / f"{inquiry_id}.sqlite"

    def _read_json(self, path):
        return json.loads(Path(path).read_text(encoding="utf-8"))

    def _atomic_json(self, path, value):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
        data = json.dumps(value, ensure_ascii=True, sort_keys=True, indent=2) + "\n"
        with temporary.open("w", encoding="utf-8", newline="\n") as stream:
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

    def _load(self, inquiry_id):
        path = self._inquiry_path(inquiry_id)
        if not path.is_file():
            raise FileNotFoundError(inquiry_id)
        value = self._read_json(path)
        if not isinstance(value, dict) or value.get("schema") != INQUIRY_SCHEMA:
            raise ValueError("invalid collective inquiry record")
        if value.get("id") != inquiry_id or not real_id(value.get("id")):
            raise ValueError("inquiry identity does not match its record")
        return value

    def _write(self, inquiry):
        inquiry["updated_at"] = _now()
        self._atomic_json(self._inquiry_path(inquiry["id"]), inquiry)
        return inquiry

    @staticmethod
    def _config_hash(inquiry):
        base = _canonical_config(inquiry["charter"], inquiry["participants"], inquiry["max_calls"])
        parts = [base, inquiry["id"], inquiry["question"], inquiry.get("replaces")]
        evidence = validate_packet(inquiry.get("evidence"))
        if evidence:
            parts.append(evidence)
        return _sha256(_dump(parts).encode())

    def _summary(self, inquiry):
        run = self.current_run(inquiry["id"])
        database = self._database_path(inquiry["id"])
        state = "draft"
        calls = 0
        committed = 0
        if database.is_file():
            try:
                with closing(CommonsStore(str(database), read_only=True)) as store:
                    row = store.latest_round()
                    if row:
                        state = "completed" if row["status"] == "completed" else "running"
                        calls = len(store.attempts(row["id"]))
                        committed = len(store.artifacts(row["id"]))
            except (ValueError, OSError, sqlite3.Error):
                state = "unavailable"
        if run:
            state = run.get("state", state)
        elif state == "running":
            # An open round with no operational run record is an interrupted
            # record, not a live run. The user can resume or export it.
            state = "interrupted"
        if inquiry.get("approved") and state == "draft":
            state = "approved"
        return {
            "id": inquiry["id"],
            "title": inquiry["title"],
            "question": inquiry["question"],
            "state": state,
            "mode": inquiry["mode"],
            "participants": [{"id": row["id"], "name": row["name"], "model": row["model"],
                              "effort": row["effort"]} for row in inquiry["participants"]],
            "max_calls": inquiry["max_calls"],
            "charter_sha256": self._config_hash(inquiry),
            "approved": bool(inquiry.get("approved")),
            "replaces": inquiry.get("replaces"),
            "preflight_fresh": self._preflight_fresh(inquiry),
            "calls": calls,
            "committed": committed,
            "created_at": inquiry.get("created_at"),
            "updated_at": inquiry.get("updated_at"),
            "run": run,
        }

    def list_inquiries(self):
        rows = []
        for path in sorted(self.collective_dir.glob("*.json")):
            try:
                inquiry = self._read_json(path)
                if inquiry.get("schema") == INQUIRY_SCHEMA:
                    rows.append(self._summary(inquiry))
            except (OSError, ValueError, sqlite3.Error):
                continue
        rows.sort(key=lambda item: item.get("updated_at") or "", reverse=True)
        return rows

    # ------------------------------------------------------------- create
    def create(self, question, *, title=None, participants=None, max_calls=6,
               charter=None, mode="live", evidence=None):
        question = _text(question, "question", 4000)
        if mode != "live":
            raise ValueError("live collective inquiries use mode live")
        if participants is None:
            row = self._default_participant()
            participants = [row, {**row, "id": "peer-b", "name": "Peer B",
                                  "perspective": DEFAULT_PERSPECTIVES[1]}]
        participants = _clean_participants(participants)
        if type(max_calls) is not int or not 3 * len(participants) <= max_calls <= MAX_CALLS:
            raise ValueError("the call cap must cover the round and stay within the bound")
        title = _text(title or question[:120], "title", 200)
        charter = _text(charter or default_collective_charter(question, participants, max_calls),
                        "charter", 12_000)
        inquiry_id = "col-" + uuid4().hex[:16]
        now = _now()
        inquiry = {
            "schema": INQUIRY_SCHEMA, "id": inquiry_id, "version": 1,
            "created_at": now, "updated_at": now,
            "question": question, "title": title, "charter": charter,
            "participants": participants, "max_calls": max_calls,
            "web_search": False, "mode": "live",
            "preflight": None, "approved": None,
        }
        if packet := validate_packet(evidence):
            inquiry["evidence"] = packet
        self._write(inquiry)
        return self._summary(inquiry)

    def _default_participant(self):
        settings = self._settings() or {}
        model = settings.get("investigator_model") or "gpt-6-luna"
        effort = settings.get("investigator_effort") or "low"
        return {"id": "peer-a", "name": "Peer A", "model": model, "effort": effort,
                "perspective": DEFAULT_PERSPECTIVES[0]}

    def get(self, inquiry_id):
        inquiry = self._load(inquiry_id)
        return self._summary(inquiry)

    def detail(self, inquiry_id):
        inquiry = self._load(inquiry_id)
        summary = self._summary(inquiry)
        database = self._database_path(inquiry_id)
        round_payload = None
        if database.is_file():
            try:
                with closing(CommonsStore(str(database), read_only=True)) as store:
                    row = store.latest_round()
                    if row:
                        round_payload = self._round_projection(
                            store, inquiry, row["id"])
            except (ValueError, OSError, sqlite3.Error) as exc:
                summary["state"] = "unavailable"
                summary["error"] = f"The collective ledger could not be read: {type(exc).__name__}"
        return {
            "inquiry": inquiry,
            "summary": summary,
            "run": self.current_run(inquiry_id),
            "round": round_payload,
            "sample": False,
            "experimental": True,
            "scientific_claim": None,
        }

    def update(self, inquiry_id, patch, expected_version):
        with self._lock:
            inquiry = self._load(inquiry_id)
            if type(expected_version) is not int or expected_version != inquiry["version"]:
                raise ValueError("STALE_VERSION")
            if self._database_path(inquiry_id).is_file() or self.current_run(inquiry_id):
                raise ValueError("a started inquiry cannot be edited")
            if not isinstance(patch, dict):
                raise ValueError("the inquiry update must be an object")
            allowed = {"question", "title", "charter", "participants", "max_calls"}
            if set(patch) - allowed:
                raise ValueError("the inquiry update contains an unsupported field")
            question = _text(patch.get("question", inquiry["question"]), "question", 4000)
            participants = _clean_participants(patch.get("participants", inquiry["participants"]))
            max_calls = patch.get("max_calls", inquiry["max_calls"])
            if type(max_calls) is not int:
                raise ValueError("the call cap must be an integer")
            if not 3 * len(participants) <= max_calls <= MAX_CALLS:
                raise ValueError("the call cap must cover the round and stay within the bound")
            title = _text(patch.get("title", inquiry["title"]), "title", 200)
            charter = patch.get("charter", inquiry["charter"])
            if charter == default_collective_charter(inquiry["question"], inquiry["participants"],
                                                      inquiry["max_calls"]):
                charter = default_collective_charter(question, participants, max_calls)
            elif question != inquiry["question"] and charter == inquiry["charter"]:
                raise ValueError("Update the custom charter to reflect the revised question.")
            charter = _text(charter, "charter", 12_000)
            inquiry.update({"question": question, "title": title, "charter": charter,
                            "participants": participants, "max_calls": max_calls,
                            "version": inquiry["version"] + 1,
                            "preflight": None, "approved": None})
            self._write(inquiry)
            return self._summary(inquiry)

    def delete(self, inquiry_id):
        with self._lock:
            inquiry = self._load(inquiry_id)
            if self._database_path(inquiry_id).is_file() or self.current_run(inquiry_id):
                raise ValueError("a started inquiry cannot be deleted")
            self._inquiry_path(inquiry_id).unlink(missing_ok=True)
            return {"deleted": inquiry_id}

    # ----------------------------------------------------------- preflight
    def _preflight_fresh(self, inquiry):
        value = inquiry.get("preflight")
        if not isinstance(value, dict) or value.get("ok") is not True:
            return False
        if value.get("config_sha256") != self._config_hash(inquiry):
            return False
        if _expired(value.get("expires_at")):
            return False
        settings = self._settings() or {}
        return (value.get("codex_home") == settings.get("codex_home")
                and value.get("executable") == self._find_codex())

    def preflight(self, inquiry_id):
        with self._lock:
            inquiry = self._load(inquiry_id)
            database = self._database_path(inquiry_id)
            started = database.is_file()
            if started:
                run = self.current_run(inquiry_id)
                if run and run.get("state") in ACTIVE_RUN_STATES:
                    raise ValueError("an active collective run cannot be re-preflighted")
                try:
                    with closing(CommonsStore(str(database), read_only=True)) as store:
                        open_round = store.latest_open_round()
                        if not open_round:
                            raise ValueError("this inquiry's round is closed; create a new inquiry")
                        expected_agents = [
                            {"id": row["id"], "name": row["name"], "model": row["model"],
                             "perspective": row["perspective"]}
                            for row in inquiry["participants"]
                        ]
                        if (open_round["charter"] != inquiry["charter"]
                                or json.loads(open_round["agents_json"]) != expected_agents
                                or open_round["mode"] != "live"
                                or open_round["max_calls"] != inquiry["max_calls"]):
                            raise ValueError("the open round does not match this inquiry's frozen configuration")
                except sqlite3.Error as exc:
                    raise ValueError(f"The collective ledger could not be read: {type(exc).__name__}") from None
            settings = self._settings() or {}
            executable = self._find_codex()
            home = settings.get("codex_home")
            if not executable:
                raise ValueError("Codex CLI was not found. Install it or set its path in Settings.")
            if not home or not Path(home).is_dir():
                raise ValueError("Choose or create an isolated Codex profile before checking usage.")
            checked = {}
            try:
                with TemporaryDirectory(prefix="commons-collective-preflight-") as scope:
                    factory = self._worker_factory or CodexWorker
                    with factory(executable=executable, cwd=scope, codex_home=home) as worker:
                        for participant in inquiry["participants"]:
                            key = (participant["model"], participant["effort"])
                            if key not in checked:
                                admission = worker.preflight(*key)
                                worker.create_thread(*key)
                                checked[key] = admission
            except CodexUnavailable as exc:
                raise ValueError(str(exc)) from None
            except (CodexWorkerError, OSError) as exc:
                raise ValueError(f"Provider preflight failed: {type(exc).__name__}") from None
            result = {
                "ok": True,
                "config_sha256": self._config_hash(inquiry),
                "checked_at": _now(),
                "expires_at": _later(),
                "workers": [
                    {"participant": participant["id"], **checked[(participant["model"], participant["effort"])]}
                    for participant in inquiry["participants"]
                ],
                "codex_home": home,
                "executable": executable,
            }
            previous = inquiry.get("preflight") or {}
            inquiry["preflight"] = result
            if not started or any(previous.get(k) != result[k] for k in ("codex_home", "executable", "config_sha256")):
                # Refreshing an unchanged frozen configuration can retain consent.
                # Restores, profile changes and edited scope require fresh approval.
                inquiry["approved"] = None
                inquiry["version"] += 1
            self._write(inquiry)
            return result

    def approve(self, inquiry_id, expected_version, confirmations):
        with self._lock:
            inquiry = self._load(inquiry_id)
            if type(expected_version) is not int or expected_version != inquiry["version"]:
                raise ValueError("STALE_VERSION")
            if not isinstance(confirmations, dict) or set(confirmations) != {
                    "scope", "privacy", "allowance", "provider"} or not all(
                    value is True for value in confirmations.values()):
                raise ValueError("confirm the scope, privacy, allowance and provider terms")
            if not self._preflight_fresh(inquiry):
                raise ValueError("PREFLIGHT_REQUIRED")
            inquiry["approved"] = {
                "config_sha256": self._config_hash(inquiry),
                "version": inquiry["version"],
                "approved_at": _now(),
                "confirmations": dict(confirmations),
            }
            self._write(inquiry)
            return self._summary(inquiry)

    # ---------------------------------------------------------------- runs
    def _run_path(self, inquiry_id):
        return self.runs_dir / f"run-{inquiry_id}.json"

    def _read_run(self, inquiry_id):
        path = self._run_path(inquiry_id)
        if not path.is_file():
            return None
        try:
            value = self._read_json(path)
            return value if isinstance(value, dict) else None
        except (OSError, ValueError):
            return None

    def _write_run(self, inquiry_id, value):
        previous = self._read_run(inquiry_id)
        if previous and previous.get("id") and previous.get("id") != value.get("id"):
            try:
                self._atomic_json(self.runs_dir / "history" / f"{previous['id']}.json", previous)
            except OSError:
                pass
        self._atomic_json(self._run_path(inquiry_id), value)

    def _find_run_by_key(self, inquiry_id, key):
        if not key:
            return None
        candidates = []
        current = self._read_run(inquiry_id)
        if current:
            candidates.append(current)
        for path in self.runs_dir.glob("history/run-*.json"):
            try:
                value = self._read_json(path)
            except (OSError, ValueError):
                continue
            if isinstance(value, dict):
                candidates.append(value)
        return next((value for value in candidates
                     if value.get("inquiry_id") == inquiry_id
                     and value.get("idempotency_key") == key), None)

    def current_run(self, inquiry_id):
        with self._run_lock:
            value = self._read_run(inquiry_id)
            if not value or value.get("state") not in ACTIVE_RUN_STATES:
                return value
            active = self._active.get(value.get("id"))
            if active and active["thread"].is_alive():
                return value
            # The runner lock precedes database creation. Hold it across both
            # the authoritative re-read and interruption publication.
            try:
                lock = acquire_runner_lock(str(self._database_path(inquiry_id)) + ".runner.lock")
            except RuntimeError:
                return value
            try:
                latest = self._read_run(inquiry_id)
                if latest and latest.get("state") in ACTIVE_RUN_STATES:
                    latest.update(state="interrupted", updated_at=_now(),
                                  error="The host process stopped before this run settled.")
                    self._write_run(inquiry_id, latest)
                return latest
            finally:
                release_runner_lock(lock)

    def _recover_runs(self):
        for path in self.runs_dir.glob("run-*.json"):
            inquiry_id = path.stem.removeprefix("run-")
            if safe_id(inquiry_id):
                try:
                    self.current_run(inquiry_id)
                except OSError:
                    pass

    @staticmethod
    def _claim_runner(database):
        try:
            return acquire_runner_lock(str(database) + ".runner.lock")
        except RuntimeError:
            raise ValueError("ALREADY_RUNNING") from None

    @contextmanager
    def _recovery_lock(self, database):
        # A second process can acquire the ledger after the run-status check.
        handle = self._claim_runner(database)
        try:
            yield
        finally:
            release_runner_lock(handle)

    def start(self, inquiry_id, idempotency_key=None):
        with self._lock, self._run_lock:
            inquiry = self._load(inquiry_id)
            if idempotency_key:
                existing = self._find_run_by_key(inquiry_id, idempotency_key)
                if existing:
                    return existing
            current = self.current_run(inquiry_id)
            if current and current.get("state") in ACTIVE_RUN_STATES:
                raise ValueError("ALREADY_RUNNING")
            approved = inquiry.get("approved")
            if not isinstance(approved, dict):
                raise ValueError("APPROVAL_REQUIRED")
            if approved.get("config_sha256") != self._config_hash(inquiry):
                raise ValueError("APPROVAL_STALE")
            if approved.get("version") != inquiry["version"]:
                raise ValueError("APPROVAL_STALE")
            if not self._preflight_fresh(inquiry):
                raise ValueError("PREFLIGHT_REQUIRED")
            database = self._database_path(inquiry_id)
            if database.is_file():
                try:
                    with closing(CommonsStore(str(database), read_only=True)) as store:
                        open_round = store.latest_open_round()
                        if open_round is None:
                            raise ValueError("This inquiry already has a completed round. Create a new inquiry to continue.")
                        if any(a["status"] == "started" for a in store.attempts(open_round["id"])):
                            raise ValueError("An earlier attempt needs reconciliation. No request was sent.")
                except ValueError:
                    raise
                except (OSError, sqlite3.Error) as exc:
                    raise ValueError(f"The collective ledger could not be read: {type(exc).__name__}") from None
            run_id = "run-" + uuid4().hex[:16]
            record = {
                "schema": RUN_SCHEMA, "id": run_id, "inquiry_id": inquiry_id,
                "state": "launching", "stage": "planning",
                "started_at": _now(), "updated_at": _now(), "finished_at": None,
                "pid": os.getpid(), "idempotency_key": idempotency_key,
                "pause_requested": False, "stop_requested": False,
                "calls": 0, "last_result": None, "error": None,
            }
            lock = self._claim_runner(database)
            try:
                self._write_run(inquiry_id, record)
                control = CollectiveControl()
                self._controls[inquiry_id] = control
                thread = threading.Thread(
                    target=self._supervise,
                    args=(inquiry, record, control, lock),
                    name=f"commons-collective-{run_id}", daemon=True,
                )
                self._active[run_id] = {"thread": thread, "inquiry_id": inquiry_id}
                thread.start()
            except BaseException:
                release_runner_lock(lock)
                self._active.pop(run_id, None)
                self._controls.pop(inquiry_id, None)
                raise
            return record

    def _supervise(self, inquiry, record, control, lock):
        inquiry_id = inquiry["id"]
        database = self._database_path(inquiry_id)
        store = None
        final_state = "failed"
        error = None
        try:
            if self._load(inquiry_id) != inquiry or not self._preflight_fresh(inquiry):
                raise ValueError("PREFLIGHT_REQUIRED")
            store = CommonsStore(str(database))
            researchers = [Researcher(row["id"], row["name"], row["model"], row["perspective"])
                           for row in inquiry["participants"]]
            open_round = store.latest_open_round()
            if open_round:
                expected_agents = [
                    {"id": row["id"], "name": row["name"], "model": row["model"],
                     "perspective": row["perspective"]} for row in inquiry["participants"]
                ]
                if (open_round["charter"] != inquiry["charter"]
                        or json.loads(open_round["agents_json"]) != expected_agents
                        or open_round["mode"] != "live" or open_round["web_search"] != 0
                        or open_round["input_identity"] not in {None, self._config_hash(inquiry)}
                        or (inquiry.get("evidence") and not open_round["input_identity"])
                        or open_round["max_calls"] != inquiry["max_calls"]):
                    raise ValueError("The open round does not match this inquiry's frozen configuration.")
                round_id = open_round["id"]
            elif store.latest_round():
                raise ValueError("This inquiry already has a closed round.")
            else:
                round_id = store.create_round(inquiry["charter"],
                                              [{"id": row["id"], "name": row["name"],
                                                "model": row["model"],
                                                "perspective": row["perspective"]}
                                               for row in inquiry["participants"]],
                                              "live", False, inquiry["max_calls"],
                                              self._config_hash(inquiry))
            record.update({"state": "running", "stage": "proposals", "updated_at": _now()})
            self._write_run(inquiry_id, record)
            broker = self._make_broker(control, inquiry)
            collective = Collective(store, broker, inquiry["charter"], researchers,
                                    mode="live", max_calls=inquiry["max_calls"],
                                    web_search=False, input_identity=store.round(round_id)["input_identity"],
                                    evidence=inquiry.get("evidence"),
                                    grant={"id": inquiry_id, "version": inquiry["version"],
                                           "config_sha256": self._config_hash(inquiry),
                                           "approved_at": inquiry["approved"]["approved_at"],
                                           "replaces": inquiry.get("replaces")})
            stages = (("propose", "proposals"), ("debate", "critiques"), ("full", "findings"))
            for stop_after, label in stages:
                if control.stop.is_set():
                    final_state = "stopped"
                    error = "Stop requested; the round remains open and all committed attempts are retained."
                    break
                if control.pause.is_set():
                    final_state = "paused"
                    error = "Paused at a safe stage boundary. Resume continues the same round."
                    break
                if self._stage_complete(store, round_id, stop_after, researchers):
                    if stop_after == "full" and store.latest_open_round():
                        store.finish_round(round_id)
                    continue
                record.update({"stage": label, "updated_at": _now()})
                self._write_run(inquiry_id, record)
                collective.run_locked(resume=True, stop_after=stop_after)
            else:
                final_state = "completed"
        except CallBudgetExceeded as exc:
            final_state, error = "blocked", str(exc)
        except CodexUnavailable as exc:
            final_state, error = "blocked", str(exc)
        except CodexWorkerError as exc:
            final_state, error = "failed", str(exc)
        except RuntimeError as exc:
            if control.stop.is_set():
                final_state, error = "stopped", "The active provider turn was interrupted; the round remains open."
            else:
                final_state, error = "failed", str(exc)
        except ValueError as exc:
            message = str(exc)
            if message in {"STALE_VERSION", "APPROVAL_REQUIRED", "APPROVAL_STALE", "PREFLIGHT_REQUIRED"}:
                final_state, error = "blocked", message
            else:
                final_state, error = "failed", message
        except OSError as exc:
            final_state, error = "failed", f"The local collective ledger failed: {type(exc).__name__}"
        except BaseException as exc:  # pragma: no cover - last-resort containment
            final_state, error = "failed", f"Unexpected host failure: {type(exc).__name__}"
        finally:
            if control.stop.is_set() and final_state not in {"completed", "failed"}:
                final_state = "stopped"
                error = error or "The run stopped at a safe boundary; the round remains open."
            uncertain = False
            if store is not None:
                try:
                    if store.latest_open_round() is None and final_state != "failed":
                        final_state = "completed"
                    record["calls"] = len(store.attempts(round_id)) if "round_id" in locals() else 0
                    if "round_id" in locals():
                        uncertain = any(row["status"] == "started"
                                        for row in store.attempts(round_id))
                except Exception:
                    pass
            if uncertain and final_state in {"stopped", "paused", "failed", "blocked"}:
                final_state = "needs_reconciliation"
                error = ("At least one provider attempt has an unknown outcome. Reconcile "
                         "before retrying; reconciliation starts no new inference.")
            # Persist completion before releasing the OS lock, but publish it to
            # local readers only after the ledger and old controls are retired.
            # Otherwise immediate reconciliation can race the departing writer.
            with self._run_lock:
                try:
                    final = self._read_run(inquiry_id) or record
                    final.update({"state": final_state, "calls": record["calls"], "updated_at": _now(),
                                  "finished_at": _now(), "error": error})
                    if "round_id" in locals():
                        final["round_id"] = round_id
                    self._write_run(inquiry_id, final)
                except OSError:
                    pass
                finally:
                    if store is not None:
                        with suppress(Exception):
                            store.close()
                    if lock is not None:
                        with suppress(Exception):
                            release_runner_lock(lock)
                    self._controls.pop(inquiry_id, None)
                    self._active.pop(record["id"], None)

    def _stage_complete(self, store, round_id, stop_after, researchers):
        if stop_after == "propose":
            return all(store.has_artifact(round_id, "proposal", agent.id) for agent in researchers)
        if stop_after == "debate":
            if len(researchers) == 1:
                return True
            return all(store.has_artifact(round_id, "critique", agent.id) for agent in researchers)
        return all(store.has_artifact(round_id, "finding", agent.id) for agent in researchers)

    def _make_broker(self, control, inquiry):
        if self._broker_factory is not None:
            return self._broker_factory(control)
        if not self._preflight_fresh(inquiry):
            raise ValueError("PREFLIGHT_REQUIRED")
        home = inquiry["preflight"]["codex_home"]
        executable = inquiry["preflight"]["executable"]
        if not home or not Path(home).is_dir():
            raise CodexUnavailable("Choose an isolated Codex profile before starting a collective run.")
        if not executable:
            raise CodexUnavailable("Codex CLI was not found.")
        effort_by_id = {row["id"]: row["effort"] for row in inquiry["participants"]}
        return CodexBroker(codex_home=home, executable=executable, effort="low",
                           control=control, worker_factory=self._worker_factory,
                           effort_by_id=effort_by_id)

    # --------------------------------------------------------- controls
    def _round_is_open(self, inquiry_id):
        database = self._database_path(inquiry_id)
        if not database.is_file():
            return True
        try:
            with closing(CommonsStore(str(database), read_only=True)) as store:
                return store.latest_open_round() is not None
        except sqlite3.Error as exc:
            raise ValueError(f"The collective ledger could not be read: {type(exc).__name__}") from None

    def pause(self, inquiry_id, reason="Pause requested"):
        return self._request_control(inquiry_id, "pause", reason)

    def stop(self, inquiry_id, reason="Stop requested"):
        return self._request_control(inquiry_id, "stop", reason)

    def _request_control(self, inquiry_id, action, reason):
        inquiry = self._load(inquiry_id)
        # A final finding may commit during a control request. Serialize the
        # read and write with terminal publication so completion always wins.
        with self._run_lock:
            if not self._round_is_open(inquiry_id):
                raise ValueError(f"The collective round is already closed; no {action} was applied.")
            record = self.current_run(inquiry_id)
            if record and record.get("state") in ACTIVE_RUN_STATES:
                control = self._controls.get(inquiry_id)
                if control is None:
                    raise ValueError("ALREADY_RUNNING")
                record.update({"state": "pausing" if action == "pause" else "stopping",
                               f"{action}_requested": True, f"{action}_reason": reason, "updated_at": _now()})
                self._write_run(inquiry_id, record)
                if action == "pause":
                    control.request_pause()
                else:
                    control.request_stop()
            else:
                state = "paused" if action == "pause" else "stopped"
                record = self._record_control(inquiry_id, state, reason)
        return {"inquiry": self._summary(inquiry), "run": self.current_run(inquiry_id) or record}

    def resume(self, inquiry_id, reason="Resume requested"):
        inquiry = self._load(inquiry_id)
        if not self._preflight_fresh(inquiry):
            raise ValueError("PREFLIGHT_REQUIRED")
        record = self.current_run(inquiry_id)
        if record and record.get("state") in ACTIVE_RUN_STATES:
            raise ValueError("ALREADY_RUNNING")
        database = self._database_path(inquiry_id)
        if not database.is_file():
            raise ValueError("This inquiry has no round to resume.")
        try:
            with closing(CommonsStore(str(database), read_only=True)) as store:
                open_round = store.latest_open_round()
                if not open_round:
                    raise ValueError("There is no open round to resume.")
        except sqlite3.Error as exc:
            raise ValueError(f"The collective ledger could not be read: {type(exc).__name__}") from None
        return self.start(inquiry_id)

    def _record_control(self, inquiry_id, state, reason):
        record = {
            "schema": RUN_SCHEMA, "id": "run-" + uuid4().hex[:16],
            "inquiry_id": inquiry_id, "state": state, "stage": "control",
            "started_at": _now(), "updated_at": _now(), "finished_at": _now(),
            "pid": os.getpid(), "idempotency_key": None,
            "pause_requested": state == "paused", "stop_requested": state == "stopped",
            "calls": 0, "last_result": None, "error": reason,
        }
        self._write_run(inquiry_id, record)
        return record

    def replacement(self, inquiry_id, attempt_id):
        """Branch scope only. A fresh allowance and permission must still be approved."""
        inquiry = self._load(inquiry_id)
        record = self.current_run(inquiry_id)
        if record and record["state"] in ACTIVE_RUN_STATES:
            raise ValueError("ALREADY_RUNNING")
        database = self._database_path(inquiry_id)
        with self._recovery_lock(database), CommonsStore(str(database), read_only=True) as store:
            row = store.latest_open_round()
            if not row or not any(a["id"] == attempt_id and a["status"] == "started"
                                  for a in store.attempts(row["id"])):
                raise ValueError("Choose an unresolved attempt for the replacement branch.")
            new = self.create(inquiry["question"], participants=inquiry["participants"],
                              max_calls=inquiry["max_calls"], charter=inquiry["charter"])
            branch = self._load(new["id"])
            branch["replaces"] = {"inquiry_id": inquiry_id, "attempt_id": attempt_id}
            return self._summary(self._write(branch))

    def _recover_attempt(self, store, inquiry, attempt):
        # An explicit reconciliation can read provider history only for a
        # known thread in the original, currently authorized configuration.
        from .archive import imported_pending
        if imported_pending(store.conn, attempt["id"]):
            return None
        dispatch = json.loads(attempt.get("dispatch") or "{}")
        if (not attempt.get("thread_id") or dispatch.get("provider") != "codex-app-server"
                or not self._preflight_fresh(inquiry) or not inquiry.get("approved")
                or dispatch.get("grant", {}).get("config_sha256") != self._config_hash(inquiry)):
            return None
        peer = next((p for p in inquiry["participants"] if p["id"] == attempt["author"]), None)
        if not peer or peer["model"] != attempt["model"] or peer["effort"] != dispatch.get("effort"):
            return None
        agent = Researcher(peer["id"], peer["name"], peer["model"], peer["perspective"])
        rid, aid = attempt["round_id"], attempt["id"]
        try:
            broker = self._make_broker(CollectiveControl(), inquiry)
            if not isinstance(broker, CodexBroker):
                return None
            turn_id, response = broker.recover(agent, attempt["phase"], attempt["thread_id"], attempt["turn_id"])
        except RejectedResponse as exc:
            store.fail_attempt(rid, aid, exc.usage)
            return "failed"
        except (RuntimeError, OSError, ValueError):
            return None
        if not attempt["turn_id"]:
            store.bind_remote(rid, aid, attempt["thread_id"], turn_id)
        store.add_artifact(rid, attempt["phase"], agent.id, {**response.artifact, "origin": response.origin},
                           dispatch["target"], attempt_id=aid, usage=response.usage)
        return "completed"

    def reconcile(self, inquiry_id):
        inquiry = self._load(inquiry_id)
        database = self._database_path(inquiry_id)
        if not database.is_file():
            return {"reconciled": {}, "inquiry": self._summary(inquiry),
                    "message": "No round has been created yet."}
        run = self.current_run(inquiry_id)
        if run and run.get("state") in ACTIVE_RUN_STATES:
            raise ValueError("ALREADY_RUNNING")
        reconciled = {}
        try:
            with self._recovery_lock(database), CommonsStore(str(database)) as store:
                open_round = store.latest_open_round()
                if not open_round:
                    return {"reconciled": {}, "inquiry": self._summary(inquiry),
                            "message": "The round is already closed. Nothing was changed."}
                rid = open_round["id"]
                for attempt in store.attempts(rid):
                    if attempt["status"] == "started":
                        outcome = self._recover_attempt(store, inquiry, attempt)
                        if outcome:
                            reconciled[attempt["id"]] = outcome
                started = [a for a in store.attempts(rid) if a["status"] == "started"]
                if reconciled and run and not started:
                    state = "paused"
                    if all(store.has_artifact(rid, "finding", peer["id"]) for peer in inquiry["participants"]):
                        store.finish_round(rid)
                        state = "completed"
                    self._write_run(inquiry_id, {**run, "state": state, "updated_at": _now(), "error": None})
        except sqlite3.Error as exc:
            raise ValueError(f"The collective ledger could not be read: {type(exc).__name__}") from None
        return {
            "reconciled": reconciled, "inquiry": self._summary(inquiry),
            "uncertain_attempts": [{k: row[k] for k in ("id", "author", "phase", "created_at")}
                                   for row in started],
            "message": ("No inference started. Unresolved calls remain charged and block Resume. "
                        "Reconcile in the original workspace and profile or approve a separate replacement inquiry."
                        if started else "No inference started. There are no unresolved calls."),
        }

    # ------------------------------------------------------------- report
    def _round_projection(self, store, inquiry, round_id):
        report = store.report(round_id)
        row = report["round"]
        participants = inquiry["participants"]
        evidence = validate_packet(inquiry.get("evidence"))
        if evidence and row.get("input_identity") != self._config_hash(inquiry):
            raise ValueError("The packet no longer matches the approved round")
        artifacts = report["artifacts"]
        proposals = [item for item in artifacts if item["kind"] == "proposal"]
        complete_proposals = (len(proposals) == len(participants)
                              and {p["author"] for p in proposals} == {p["id"] for p in participants})
        # Independent proposal barrier: do not expose a same-round proposal
        # before every participant has committed one.
        visible = []
        for item in artifacts:
            if not complete_proposals:
                continue
            payload = validate_artifact(item["kind"], item["payload"])
            projected = {key: item[key] for key in ("id", "kind", "author", "target", "created_at")}
            projected["payload"] = payload
            if item["kind"] == "finding":
                projected["checks"] = quotation_checks(evidence, payload)
            visible.append(projected)
        attempts = [{
            "id": item["id"], "author": item["author"], "phase": item["phase"],
            "status": item["status"], "model": item["model"],
            "created_at": item["created_at"], "completed_at": item["completed_at"],
            "prompt_tokens": item["prompt_tokens"], "completion_tokens": item["completion_tokens"],
            "reported_cost_usd": item["reported_cost_usd"],
            "cost_source": item.get("cost_source"), "error": item.get("error"),
        } for item in report["attempts"]]
        usage = summarize({"stage": item["phase"], "charge": 1, "usage": item,
                           "action_id": item["id"], "outcome": item["status"]} for item in attempts)
        total = usage["total"]
        return {
            "round": {
                "id": row["id"], "status": row["status"], "mode": row["mode"],
                "created_at": row["created_at"], "completed_at": row["completed_at"],
                "closed_at": row.get("closed_at"), "close_reason": row.get("close_reason"),
                "max_calls": row.get("max_calls"), "web_search": bool(row.get("web_search")),
                "charter": row["charter"], "agents": json.loads(row["agents_json"]),
            },
            "charter": row["charter"],
            "participants": participants,
            "artifacts": visible,
            "proposal_count": len(proposals),
            "proposal_expected": len(participants),
            "proposal_barrier_open": not complete_proposals,
            "attempts": attempts,
            "events": report["events"],
            "accounting": {
                "calls": len(attempts),
                "max_calls": row.get("max_calls"),
                "accepted": sum(item["status"] == "completed" for item in attempts),
                "failed": sum(item["status"] == "failed" for item in attempts),
                "started": sum(item["status"] == "started" for item in attempts),
                "prompt_tokens": total["input_tokens"],
                "completion_tokens": total["output_tokens"],
                "reported_cost_usd": total["cost"] if attempts else None,
                "unknown_costs": total["missing"]["cost"],
                "usage": usage,
            },
        }

    def export_bytes(self, inquiry_id):
        inquiry = self._load(inquiry_id)
        database = self._database_path(inquiry_id)
        with TemporaryDirectory(prefix="commons-collective-export-") as folder:
            folder = Path(folder)
            bundle = folder / "round.sqlite"
            with closing(CommonsStore(str(database), read_only=True)) as store:
                row = store.latest_round()
                if not row:
                    raise ValueError("This inquiry has no round to export.")
                report = self._round_projection(store, inquiry, row["id"])
                if report["proposal_barrier_open"]:
                    raise ValueError("The first-round proposal barrier is still open; "
                                     "wait until every participant commits a proposal before exporting.")
                raw = store.report(row["id"])
                with closing(sqlite3.connect(bundle)) as copy:
                    store.conn.backup(copy)
            (folder / "inquiry.json").write_text(
                json.dumps({**inquiry, "approved": None, "preflight": None},
                           ensure_ascii=True, sort_keys=True, indent=2) + "\n",
                encoding="utf-8", newline="\n")
            (folder / "report.json").write_text(
                json.dumps(report, ensure_ascii=True, sort_keys=True, indent=2) + "\n",
                encoding="utf-8", newline="\n")
            from .cli import markdown_report
            (folder / "report.md").write_text(
                markdown_report(raw) + markdown_checks(report),
                encoding="utf-8", newline="\n")
            manifest = {}
            for name in ("round.sqlite", "inquiry.json", "report.json", "report.md"):
                manifest[name] = _sha256((folder / name).read_bytes())
            (folder / "manifest.json").write_text(
                json.dumps(manifest, ensure_ascii=True, sort_keys=True, indent=2) + "\n",
                encoding="utf-8", newline="\n")
            archive = folder / "collective.commons.zip"
            with ZipFile(archive, "w", ZIP_DEFLATED) as zipped:
                zipped.writestr("manifest.json", json.dumps(manifest, sort_keys=True))
                for name in manifest:
                    zipped.write(folder / name, arcname=name)
            return archive.read_bytes(), f"{inquiry_id}.collective.zip", manifest

    def shutdown(self):
        for control in list(self._controls.values()):
            control.request_stop()
