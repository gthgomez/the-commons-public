"""Lifecycle tests for the local run supervisor (no provider process)."""

from __future__ import annotations

from contextlib import closing
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from commons_lab.codex_worker import CodexOutcome
from commons_lab.gui import service
from commons_lab.gui.charter import build_charter
from commons_lab.gui.demo import DemoWorker, demo_charter
from commons_lab.gui.errors import GuiError
from commons_lab.gui.service import Workspace
from commons_lab.project import start_project
from commons_lab.project_store import ProjectStore


class SlowDemoWorker(DemoWorker):
    def __init__(self):
        super().__init__()
        self.calls = 0
        self.interrupted = False

    def reconcile(self, thread_id, turn_id=None):
        self.calls += 1
        if self.interrupted:
            return CodexOutcome("cancelled", thread_id, turn_id)
        if self.calls % 3 == 0:
            return super().reconcile(thread_id, turn_id)
        return CodexOutcome("running", thread_id, turn_id)

    def interrupt(self, thread_id, turn_id):
        self.interrupted = True


class StubbornDemoWorker(DemoWorker):
    def reconcile(self, thread_id, turn_id=None):
        return CodexOutcome("running", thread_id, turn_id)

    def interrupt(self, thread_id, turn_id):
        return None


class RunSupervisorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.workspace = Workspace(self.root / "data")

    def _demo_project(self, project_id="demo-run-test"):
        charter = demo_charter()
        charter["id"] = project_id
        charter["title"] = "Supervisor fixture"
        charter["allowance"] = {"turns": 8, "rounds": 1, "attempts_per_assignment": 1}
        path = self.workspace.projects_dir / f"{project_id}.sqlite"
        with closing(ProjectStore(path, initialize=True)) as store:
            start_project(store, json.dumps(charter, sort_keys=True).encode())
        return project_id

    def _live_project(self, project_id="live-run-test"):
        workers = {role: {"model": "luna", "effort": "low"} for role in ("investigator", "reviewer")}
        charter, raw = build_charter(
            project_id=project_id, question="A live fixture question?", title="Live fixture",
            profile="exploratory", workers=workers,
            allowance={"turns": 3, "rounds": 1, "attempts_per_assignment": 1},
            sources=[], qualification={"schema": "commons-qualification-policy/2",
                                       "profile": "exploratory", "claims": []},
        )
        path = self.workspace.projects_dir / f"{project_id}.sqlite"
        with closing(ProjectStore(path, initialize=True)) as store:
            start_project(store, raw)
        return project_id

    def _wait(self, project_id, states, timeout=30):
        deadline = time.monotonic() + timeout
        latest = None
        while time.monotonic() < deadline:
            latest = self.workspace.current_run(project_id)
            if latest and latest.get("state") in states:
                return latest
            time.sleep(0.2)
        self.fail(f"run did not reach {states}: {latest}")

    def _wait_for_attempt(self, project_id, timeout=10):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.workspace.project_summary(project_id)["counts"]["attempts"] >= 1:
                return
            time.sleep(0.05)
        self.fail("the supervised worker did not issue an attempt")

    def test_live_run_requires_a_current_preflight_and_creates_no_run(self):
        project_id = self._live_project()
        with self.assertRaises(GuiError) as caught:
            self.workspace.start_run(project_id, "live-key")
        self.assertEqual(caught.exception.code, "PREFLIGHT_REQUIRED")
        self.assertIsNone(self.workspace.current_run(project_id))

    def test_live_run_rejects_a_preflight_from_a_different_profile(self):
        project_id = self._live_project("live-profile-test")
        database = self.workspace.projects_dir / f"{project_id}.sqlite"
        with closing(ProjectStore(database, read_only=True)) as store:
            digest = store.project()[0]["digest"]
        self.workspace._atomic_json(self.workspace.runs_dir / f"preflight-{project_id}.json", {
            "project_id": project_id, "ok": True, "charter_sha256": digest,
            "checked_at": "2026-12-08T00:00:00+00:00", "expires_at": "2030-01-01T00:00:00+00:00", "workers": {},
            "codex_home": str(self.root / "different-profile"),
            "executable": self.workspace.find_codex(),
        })
        with self.assertRaises(GuiError) as caught:
            self.workspace.start_run(project_id, "profile-key")
        self.assertEqual(caught.exception.code, "PREFLIGHT_REQUIRED")
        self.assertIsNone(self.workspace.current_run(project_id))

    def test_pause_waits_for_the_fenced_step_and_preserves_the_attempt(self):
        project_id = self._demo_project()
        with patch.object(service, "DemoWorker", SlowDemoWorker):
            first = self.workspace.start_run(project_id, "same-key")
            same = self.workspace.start_run(project_id, "same-key")
            self.assertEqual(first["id"], same["id"])
            with self.assertRaises(GuiError) as caught:
                self.workspace.start_run(project_id, "different-key")
            self.assertEqual(caught.exception.code, "ALREADY_RUNNING")
            running = self._wait(project_id, {"running", "pausing", "paused", "needs_reconciliation"})
            self.assertIn(running["state"], {"running", "pausing"})
            before = self.workspace.project_summary(project_id)["counts"]["attempts"]
            self.workspace.pause_project(project_id, "test pause")
            marker = self.workspace.project_events(project_id, 0, 2000)["cursor"]
            settled = self._wait(project_id, {"paused", "needs_reconciliation"})
            self.assertEqual(settled["state"], "paused")
            self.assertTrue(settled.get("pause_settled"))
            self.assertEqual(self.workspace.project_summary(project_id)["state"], "paused")
            after = self.workspace.project_summary(project_id)["counts"]["attempts"]
            self.assertLessEqual(after, before + 1)
            new_events = self.workspace.project_events(project_id, marker, 2000)["events"]
            self.assertFalse(any(event["action"] == "issued" for event in new_events))

    def test_stop_interrupts_and_closes_the_project(self):
        project_id = self._demo_project("demo-stop-test")
        with patch.object(service, "DemoWorker", SlowDemoWorker):
            self.workspace.start_run(project_id, "stop-key")
            self._wait(project_id, {"running"})
            # A read-only report/summary must remain available while the writer is active.
            self.assertEqual(self.workspace.project_summary(project_id)["state"], "ready")
            self.assertEqual(self.workspace.project_report(project_id)["project"]["id"], project_id)
            self.workspace.stop_project(project_id, "test stop")
            stopped = self._wait(project_id, {"stopped"}, timeout=40)
            self.assertEqual(stopped["state"], "stopped")
            self.assertEqual(self.workspace.project_summary(project_id)["state"], "stopped")
            time.sleep(1)
            self.assertEqual(self.workspace.project_summary(project_id)["state"], "stopped")

    def test_stop_that_cannot_confirm_cancellation_is_not_reported_as_settled(self):
        project_id = self._demo_project("demo-stubborn-stop")
        with patch.object(service, "DemoWorker", StubbornDemoWorker):
            self.workspace.stop_grace_seconds = 0.4
            self.workspace.start_run(project_id, "stubborn-key")
            self._wait(project_id, {"running"})
            self._wait_for_attempt(project_id)
            self.workspace.stop_project(project_id, "test stubborn stop")
            result = self._wait(project_id, {"needs_reconciliation"}, timeout=10)
            self.assertEqual(result["state"], "needs_reconciliation")
            self.assertIn("uncertain", (result.get("error") or "").lower())
            self.assertEqual(self.workspace.project_summary(project_id)["state"], "stopped")

    def test_old_idempotency_key_is_found_in_run_history(self):
        project_id = self._demo_project("demo-key-history")
        old = {
            "schema": "commons-gui-run/1", "id": "run-old-key", "project_id": project_id,
            "state": "stopped", "worker": "demo", "started_at": "2026-12-08T00:00:00+00:00",
            "updated_at": "2026-12-08T00:00:00+00:00", "pid": 1,
            "stop_requested": True, "pause_requested": False, "pause_settled": False,
            "last_result": "stopped", "error": None, "idempotency_key": "old-key",
        }
        self.workspace._write_run(project_id, old)
        new = {**old, "id": "run-new-key", "idempotency_key": "new-key",
               "started_at": "2026-12-08T00:01:00+00:00", "updated_at": "2026-12-08T00:01:00+00:00"}
        self.workspace._write_run(project_id, new)
        self.assertEqual(self.workspace.start_run(project_id, "old-key")["id"], "run-old-key")

    def test_stop_final_maps_an_unconfirmed_cancellation_to_reconciliation(self):
        with patch.object(self.workspace, "_settle_stop", return_value=False):
            state, error = self.workspace._stop_final("fixture", None, None, {}, None)
        self.assertEqual(state, "needs_reconciliation")
        self.assertIn("uncertain", error.lower())

    def test_external_project_stop_is_uncertain_when_the_worker_never_settles(self):
        project_id = self._demo_project("demo-external-stop")
        with patch.object(service, "DemoWorker", StubbornDemoWorker):
            self.workspace.stop_grace_seconds = 0.4
            self.workspace.start_run(project_id, "external-stop-key")
            self._wait(project_id, {"running"})
            self._wait_for_attempt(project_id)
            database = self.workspace.projects_dir / f"{project_id}.sqlite"
            with closing(ProjectStore(database)) as store:
                store.control("stopped", "external stop")
            result = self._wait(project_id, {"needs_reconciliation"}, timeout=10)
            self.assertEqual(result["state"], "needs_reconciliation")

    def test_restart_does_not_rewrite_a_run_owned_by_another_process(self):
        from commons_lab.store import acquire_runner_lock, release_runner_lock
        project_id = self._demo_project("demo-external-lock")
        self.workspace._write_run(project_id, {
            "schema": "commons-gui-run/1", "id": "run-external", "project_id": project_id,
            "state": "running", "worker": "live", "started_at": "2026-12-08T00:00:00+00:00",
            "updated_at": "2026-12-08T00:00:00+00:00", "pid": 1,
            "stop_requested": False, "pause_requested": False, "pause_settled": False,
            "last_result": None, "error": None,
        })
        database = self.workspace.projects_dir / f"{project_id}.sqlite"
        lock = acquire_runner_lock(str(database) + ".runner.lock")
        try:
            restarted = Workspace(self.workspace.data_dir)
            self.assertEqual(restarted.current_run(project_id)["state"], "running")
        finally:
            release_runner_lock(lock)

    def test_restart_marks_an_active_run_interrupted_without_erasing_the_project(self):
        project_id = self._demo_project("demo-restart-test")
        draft = self.workspace.create_draft("A draft that must survive a restart?")
        self.workspace._write_run(project_id, {
            "schema": "commons-gui-run/1", "id": "run-stale-restart", "project_id": project_id,
            "state": "running", "worker": "demo", "started_at": "2026-12-08T00:00:00+00:00",
            "updated_at": "2026-12-08T00:00:00+00:00", "pid": 1,
            "stop_requested": False, "pause_requested": False, "pause_settled": False,
            "last_result": None, "error": None,
        })
        restarted = Workspace(self.workspace.data_dir)
        run = restarted.current_run(project_id)
        self.assertEqual(run["state"], "interrupted")
        self.assertEqual(restarted.project_summary(project_id)["id"], project_id)
        self.assertEqual(restarted.get_draft(draft["id"])["question"], draft["question"])

    def test_recovery_rechecks_state_after_departing_writer(self):
        project_id = self._demo_project()
        running = {"id": "run-race", "project_id": project_id, "state": "running"}
        self.workspace._write_run(project_id, running)
        acquire = service.acquire_runner_lock

        def finish_then_acquire(path):
            self.workspace._write_run(project_id, dict(running, state="completed"))
            return acquire(path)

        with patch.object(service, "acquire_runner_lock", finish_then_acquire):
            self.assertEqual(self.workspace.current_run(project_id)["state"], "completed")

    def test_terminal_run_is_published_before_releasing_runner(self):
        project_id = self._demo_project()
        release = service.release_runner_lock
        observed = []

        def observe(lock):
            observed.append(self.workspace._read_run(project_id)["state"])
            release(lock)

        with patch.object(service, "release_runner_lock", observe):
            with self.workspace._run_lock:
                run = self.workspace.start_run(project_id)
                thread = self.workspace._active[run["id"]]["thread"]
            thread.join(20)
            self.assertFalse(thread.is_alive())
        self.assertEqual(observed, ["completed"])
