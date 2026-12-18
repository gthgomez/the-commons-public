"""Deterministic tests that never call a paid provider or the web."""
import json
import contextlib
import io
import multiprocessing
import os
import shutil
import sqlite3
import tempfile
import threading
import unittest
from dataclasses import asdict
from pathlib import Path

from commons_lab.cli import main, markdown_report
from commons_lab.collective import Collective, CallBudgetExceeded
from commons_lab.providers import Generated, MockBroker
from commons_lab.schema import (InvalidResearchArtifact, Researcher, load_config,
                                 parse_json_response, validate_artifact)
from commons_lab.store import CommonsStore

CHARTER = "Find worthwhile problems independently; choose your own goals."
PEERS = [Researcher(id, id.title(), f"sample/{id}", "Optional perspective") for id in ("gpt", "claude", "gemini", "deepseek")]


def _hold_database_lock(db, acquired, stop):
    with CommonsStore(db) as store:
        lock = store.runner_lock()
        acquired.set()
        stop.wait(10)
        store.release_runner_lock(lock)


def _run_blocked_collective(db, entered, release, results):
    class ProcessBlockingBroker(MockBroker):
        def generate(self, researcher, kind, prompt, *, web_search=False):
            entered.set()
            release.wait(10)
            return super().generate(researcher, kind, prompt, web_search=web_search)

    try:
        with CommonsStore(db) as store:
            rid = Collective(store, ProcessBlockingBroker(), CHARTER, PEERS).run(stop_after="propose")
            results.put(("ok", rid))
    except Exception as exc:
        results.put((type(exc).__name__, str(exc)))


def _open_database(db, results):
    try:
        with CommonsStore(db):
            results.put("ok")
    except Exception as exc:
        results.put(f"{type(exc).__name__}: {exc}")


def _crash_during_generation(db, entered):
    class ExitBroker(MockBroker):
        def generate(self, researcher, kind, prompt, *, web_search=False):
            entered.set()
            os._exit(77)

    with CommonsStore(db) as store:
        Collective(store, ExitBroker(), CHARTER, PEERS, max_calls=13).run()


class SpyBroker(MockBroker):
    def __init__(self):
        self.calls = []

    def generate(self, researcher, kind, prompt, *, web_search=False):
        self.calls.append((researcher.id, kind, prompt, web_search))
        return super().generate(researcher, kind, prompt, web_search=web_search)


class FailOnceBroker(MockBroker):
    def __init__(self):
        self.fail = True

    def generate(self, researcher, kind, prompt, *, web_search=False):
        if self.fail and kind == "critique":
            self.fail = False
            raise RuntimeError("transient demonstration failure")
        return super().generate(researcher, kind, prompt, web_search=web_search)


class CommonsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.temp.name) / "data" / "lab.sqlite")
        self.store = CommonsStore(self.db)

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def test_full_round_has_equal_participation(self):
        rid = Collective(self.store, MockBroker(), CHARTER, PEERS).run()
        record = self.store.report(rid)
        self.assertEqual(record["round"]["status"], "completed")
        for kind in ("proposal", "critique", "finding"):
            arts = self.store.artifacts(rid, kind)
            self.assertEqual(len(arts), 4)
            self.assertEqual({a["author"] for a in arts}, {p.id for p in PEERS})
        targets = [a["target"] for a in self.store.artifacts(rid, "critique")]
        self.assertEqual(len(targets), len(set(targets)))
        self.assertIn("SIMULATED ONLY", markdown_report(record))
        self.assertEqual(self.store.attempt_count(rid), 12)

    def test_markdown_report_does_not_claim_zero_cost_when_unknown(self):
        rid = Collective(self.store, MockBroker(), CHARTER, PEERS).run()
        record = self.store.report(rid)
        record["round"]["mode"] = "live"
        for attempt in record["attempts"]:
            attempt["reported_cost_usd"] = None
        rendered = markdown_report(record)
        self.assertIn("Provider-reported cost: unknown", rendered)
        self.assertNotIn("cost total: $0.000000", rendered)
        record["attempts"][0]["reported_cost_usd"] = 0.0
        rendered = markdown_report(record)
        self.assertIn("Provider-reported cost subtotal: $0.000000", rendered)
        self.assertNotIn("Provider-reported cost: unknown", rendered)

    def test_initial_proposals_dont_see_current_peer_proposals(self):
        broker = SpyBroker()
        Collective(self.store, broker, CHARTER, PEERS).run(stop_after="propose")
        self.assertEqual([row[1] for row in broker.calls], ["proposal"] * 4)
        for _, _, prompt, search in broker.calls:
            self.assertIn("Without knowing what peers propose IN THIS ROUND", prompt)
            self.assertNotIn("simulated investigation", prompt)
            self.assertFalse(search)
        # All outputs are preserved only after the independent prompt is built.

    def test_resume_after_debate_is_idempotent(self):
        c = Collective(self.store, MockBroker(), CHARTER, PEERS)
        rid = c.run(stop_after="debate")
        self.assertEqual(self.store.attempt_count(rid), 8)
        self.store.close()
        self.store = CommonsStore(self.db)
        c = Collective(self.store, MockBroker(), CHARTER, PEERS)
        self.assertEqual(c.run(resume=True), rid)
        self.assertEqual(self.store.attempt_count(rid), 12)
        self.assertEqual(self.store.round(rid)["status"], "completed")

    def test_failed_attempt_is_persisted_and_recoverable(self):
        broker = FailOnceBroker()
        c = Collective(self.store, broker, CHARTER, PEERS, max_calls=13)
        with self.assertRaises(RuntimeError):
            c.run()
        rid = self.store.latest_open_round()["id"]
        self.assertEqual(self.store.attempt_count(rid), 5)
        self.assertEqual(len([a for a in self.store.attempts(rid) if a["status"] == "failed"]), 1)
        self.assertEqual(c.run(resume=True), rid)
        self.assertEqual(self.store.attempt_count(rid), 13)

    def test_call_cap_blocks_spend_without_erasing_progress(self):
        c = Collective(self.store, FailOnceBroker(), CHARTER, PEERS, max_calls=12)
        with self.assertRaises(RuntimeError):
            c.run()
        rid = self.store.latest_open_round()["id"]
        with self.assertRaises(CallBudgetExceeded):
            Collective(self.store, MockBroker(), CHARTER, PEERS, max_calls=12).run(resume=True)
        self.assertEqual(self.store.attempt_count(rid), 12)
        self.assertIsNotNone(self.store.latest_open_round())
        self.assertEqual(self.store.report(rid)["round"]["status"], "open")
        self.store.close_round(rid, "stop after durable cap exhaustion")
        self.assertEqual(self.store.report(rid)["round"]["status"], "closed")
        with self.assertRaisesRegex(ValueError, "already closed"):
            self.store.close_round(rid, "duplicate close")

    def test_fresh_cap_must_complete_selected_stage(self):
        for stage, cap, required in (("propose", 3, 4), ("debate", 7, 8), ("full", 11, 12)):
            broker = SpyBroker()
            with self.assertRaisesRegex(ValueError, f"{required} requests"):
                Collective(self.store, broker, CHARTER, PEERS, max_calls=cap).run(stop_after=stage)
            self.assertEqual(broker.calls, [])
            self.assertIsNone(self.store.latest_open_round())

    def test_cli_rejects_five_call_cap_for_fresh_four_peer_full_round(self):
        cfg = Path(self.temp.name) / "agents.json"
        cfg.write_text(json.dumps({"charter": CHARTER, "researchers": [
            {"id": r.id, "name": r.name, "model": r.model, "perspective": r.perspective}
            for r in PEERS]}))
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(main(["cycle", "--db", self.db, "--config", str(cfg), "--max-calls", "5"]), 2)
        self.assertEqual(self.store.conn.execute("SELECT COUNT(*) FROM rounds").fetchone()[0], 0)
        self.assertEqual(self.store.conn.execute("SELECT COUNT(*) FROM attempts").fetchone()[0], 0)

    def test_original_e5cc059_schema_migrates_and_resumes_staged_round(self):
        db = str(Path(self.temp.name) / "e5cc059.sqlite")
        fixture = Path(__file__).parent / "fixtures" / "baseline_e5cc059_staged.sqlite"
        shutil.copy2(fixture, db)
        with contextlib.closing(sqlite3.connect(db)) as before:
            artifact_before = [tuple(row) for row in before.execute("SELECT id,payload_json FROM artifacts ORDER BY rowid")]
            attempt_before = [tuple(row) for row in before.execute("SELECT id,status,phase FROM attempts ORDER BY rowid")]
            charter_before, agents_before = before.execute("SELECT charter,agents_json FROM rounds").fetchone()
        self.assertEqual((len(artifact_before), len(attempt_before)), (4, 4))
        with CommonsStore(db) as migrated:
            self.assertEqual([tuple(row) for row in migrated.conn.execute(
                "SELECT id,payload_json FROM artifacts ORDER BY rowid")], artifact_before)
            self.assertEqual([tuple(row) for row in migrated.conn.execute(
                "SELECT id,status,phase FROM attempts ORDER BY rowid")], attempt_before)
            agents = [Researcher(**agent) for agent in json.loads(agents_before)]
            rid = migrated.latest_open_round()["id"]
            self.assertEqual(Collective(migrated, MockBroker(), charter_before, agents,
                                       max_calls=12).run(resume=True), rid)
            self.assertEqual(migrated.attempt_count(rid), 12)
            self.assertEqual(len(migrated.artifacts(rid)), 12)
            self.assertEqual(migrated.round(rid)["max_calls"], 12)

    def test_invocation_allowance_admission_precedes_any_request(self):
        broker = SpyBroker()
        with self.assertRaisesRegex(CallBudgetExceeded, "no work was started"):
            Collective(self.store, broker, CHARTER, PEERS, invocation_allowance=3).run()
        self.assertEqual(broker.calls, [])
        self.assertIsNone(self.store.latest_open_round())

    def test_fresh_cap_cannot_be_lower_than_independent_proposal_count(self):
        broker = SpyBroker()
        with self.assertRaisesRegex(ValueError, "selected full stage"):
            Collective(self.store, broker, CHARTER, PEERS, max_calls=3).run()
        self.assertEqual(broker.calls, [])
        self.assertIsNone(self.store.latest_open_round())

    def test_close_round_retains_history_and_reason(self):
        rid = Collective(self.store, MockBroker(), CHARTER, PEERS).run(stop_after="propose")
        self.store.close_round(rid, "operator requested a pause")
        record = self.store.report(rid)
        self.assertEqual(record["round"]["status"], "closed")
        self.assertEqual(record["round"]["close_reason"], "operator requested a pause")
        self.assertEqual(len(record["artifacts"]), 4)
        self.assertEqual(record["events"][-1]["detail"]["reason"], "operator requested a pause")
        with self.assertRaisesRegex(ValueError, "cannot modify"):
            self.store.add_artifact(rid, "critique", "other", {"preserved": True})

    def test_read_only_archive_does_not_migrate_or_create_sidecars(self):
        legacy = str(Path(self.temp.name) / "read-only.sqlite")
        conn = sqlite3.connect(legacy)
        conn.execute("""CREATE TABLE rounds (id TEXT PRIMARY KEY, created_at TEXT NOT NULL,
            completed_at TEXT, status TEXT NOT NULL, charter TEXT NOT NULL,
            agents_json TEXT NOT NULL, mode TEXT NOT NULL)""")
        conn.execute("INSERT INTO rounds VALUES (?,?,?,?,?,?,?)", ("old", "2020", None,
            "completed", CHARTER, json.dumps([asdict(a) for a in PEERS]), "demo"))
        conn.execute("""CREATE TABLE artifacts (id TEXT, round_id TEXT, created_at TEXT, kind TEXT,
            author TEXT, target TEXT, payload_json TEXT)""")
        conn.commit()
        conn.close()
        with CommonsStore(legacy, read_only=True) as archive:
            record = archive.report("old")
            self.assertEqual(record["round"]["status"], "completed")
            self.assertEqual(record["attempts"], [])
        self.assertFalse(Path(legacy + "-wal").exists())
        self.assertFalse(Path(legacy + ".runner.lock").exists())
        with contextlib.closing(sqlite3.connect(legacy)) as check:
            self.assertEqual(len(list(check.execute("PRAGMA table_info(rounds)"))), 7)

    def test_cli_status_and_export_read_old_fixture_without_directory_mutations(self):
        fixture = Path(__file__).parent / "fixtures" / "baseline_e5cc059_staged.sqlite"
        db_dir = Path(self.temp.name) / "read-only-archive"
        db_dir.mkdir()
        archive = db_dir / "commons.sqlite"
        shutil.copy2(fixture, archive)
        archive.chmod(0o444)
        original = archive.read_bytes()
        output = Path(self.temp.name) / "outside-report.md"
        for args in (["status", "--db", str(archive)],
                     ["export", "--db", str(archive), "--output", str(output)]):
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(main(list(args)), 0)
        self.assertEqual(archive.read_bytes(), original)
        self.assertEqual({item.name for item in db_dir.iterdir()}, {"commons.sqlite"})
        self.assertFalse(Path(str(archive) + "-wal").exists())
        self.assertFalse(Path(str(archive) + "-shm").exists())
        self.assertFalse(Path(str(archive) + ".runner.lock").exists())
        self.assertTrue(output.is_file())

    def test_read_only_archive_rejects_committed_wal_until_checkpointed(self):
        db = str(Path(self.temp.name) / "wal.sqlite")
        writer = sqlite3.connect(db)
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("CREATE TABLE sample(value TEXT)")
        writer.execute("INSERT INTO sample VALUES('committed in WAL')")
        writer.commit()
        self.assertGreater(Path(db + "-wal").stat().st_size, 0)
        try:
            with self.assertRaisesRegex(ValueError, "stop all writers.*checkpoint"):
                CommonsStore(db, read_only=True)
        finally:
            writer.close()

    def test_read_only_archive_rejects_wal_header_even_without_sidecars(self):
        db = str(Path(self.temp.name) / "wal-header.sqlite")
        writer = sqlite3.connect(db)
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("CREATE TABLE sample(value TEXT)")
        writer.commit()
        writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        writer.close()
        for suffix in ("-wal", "-shm"):
            sidecar = Path(db + suffix)
            if sidecar.exists():
                sidecar.unlink()
        with self.assertRaisesRegex(ValueError, "uses WAL mode.*consistent backup"):
            CommonsStore(db, read_only=True)
        self.assertFalse(Path(db + "-wal").exists())
        self.assertFalse(Path(db + "-shm").exists())

    def test_checkpoint_and_delete_journal_mode_restore_read_only_cli(self):
        db = str(Path(self.temp.name) / "converted.sqlite")
        with CommonsStore(db) as store:
            Collective(store, MockBroker(), CHARTER, PEERS).run()
        writer = sqlite3.connect(db)
        self.assertEqual(writer.execute("PRAGMA journal_mode=WAL").fetchone()[0].lower(), "wal")
        writer.execute("UPDATE rounds SET charter=charter || ' checkpointed'")
        writer.commit()
        self.assertEqual(writer.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0], 0)
        self.assertEqual(writer.execute("PRAGMA journal_mode=DELETE").fetchone()[0].lower(), "delete")
        writer.close()
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main(["status", "--db", db]), 0)
        self.assertFalse(Path(db + "-wal").exists())
        self.assertFalse(Path(db + "-shm").exists())

    def test_read_only_transaction_holds_consistent_snapshot_without_sidecars(self):
        rid = self.store.create_round(CHARTER, [asdict(a) for a in PEERS], "demo")
        reader = CommonsStore(self.db, read_only=True)
        self.assertEqual(reader.round(rid)["charter"], CHARTER)
        writer = sqlite3.connect(self.db, timeout=0.1)
        writer.execute("UPDATE rounds SET charter='writer update' WHERE id=?", (rid,))
        with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
            writer.commit()
        self.assertEqual(reader.round(rid)["charter"], CHARTER)
        reader.close()
        writer.commit()
        writer.close()
        with contextlib.closing(sqlite3.connect(self.db)) as check:
            self.assertEqual(check.execute("SELECT charter FROM rounds WHERE id=?", (rid,)).fetchone()[0],
                             "writer update")
        self.assertFalse(Path(self.db + "-wal").exists())
        self.assertFalse(Path(self.db + "-shm").exists())
        self.assertFalse(Path(self.db + "-journal").exists())

    def test_resume_requires_original_policy(self):
        c = Collective(self.store, MockBroker(), CHARTER, PEERS, max_calls=12, web_search=False)
        rid = c.run(stop_after="propose")
        with self.assertRaisesRegex(ValueError, "round policy changed"):
            Collective(self.store, MockBroker(), CHARTER, PEERS, max_calls=11).run(resume=True)
        with self.assertRaisesRegex(ValueError, "round policy changed"):
            Collective(self.store, MockBroker(), CHARTER, PEERS, max_calls=12, web_search=True).run(resume=True)
        self.assertEqual(self.store.round(rid)["max_calls"], 12)

    def test_reopen_live_round_preserves_search_cap_and_already_used_calls(self):
        # Exercise the persisted live-mode policy using only an in-memory broker.
        first = SpyBroker()
        rid = Collective(self.store, first, CHARTER, PEERS, mode="live",
                         max_calls=12, web_search=True).run(stop_after="propose")
        self.assertEqual(len(first.calls), 4)
        self.store.close()
        self.store = CommonsStore(self.db)
        next_broker = SpyBroker()
        for search, cap in ((False, 12), (True, 11), (True, 13)):
            with self.subTest(search=search, cap=cap):
                with self.assertRaisesRegex(ValueError, "round policy changed"):
                    Collective(self.store, next_broker, CHARTER, PEERS, mode="live",
                               max_calls=cap, web_search=search).run(resume=True)
                self.assertEqual(self.store.attempt_count(rid), 4)
                self.assertFalse(next_broker.calls)
        runner = Collective(self.store, next_broker, CHARTER, PEERS, mode="live", max_calls=12,
                            web_search=True, invocation_allowance=8)
        self.assertEqual(runner.run(resume=True), rid)
        self.assertEqual(self.store.attempt_count(rid), 12)
        self.assertEqual([kind for _, kind, _, web in next_broker.calls if web], ["finding"]*4)
        self.assertEqual(len(next_broker.calls), 8)

    def test_legacy_demo_migrates_and_remains_resumable(self):
        rid = self.store.create_round(CHARTER, [asdict(a) for a in PEERS], "demo")
        self.store.conn.execute("UPDATE rounds SET web_search=NULL,max_calls=NULL WHERE id=?", (rid,))
        self.store.conn.commit()
        self.assertEqual(Collective(self.store, MockBroker(), CHARTER, PEERS, max_calls=12).run(resume=True), rid)
        row = self.store.round(rid)
        self.assertEqual((row["web_search"], row["max_calls"]), (None, 12))

    def test_legacy_live_resume_fails_closed(self):
        rid = self.store.create_round(CHARTER, [asdict(a) for a in PEERS], "live")
        self.store.conn.execute("UPDATE rounds SET web_search=NULL,max_calls=NULL WHERE id=?", (rid,))
        self.store.conn.commit()
        with self.assertRaisesRegex(ValueError, "legacy live round"):
            Collective(self.store, MockBroker(), CHARTER, PEERS, mode="live").run(resume=True)

    def test_open_legacy_schema_is_upgraded(self):
        legacy = str(Path(self.temp.name) / "legacy.sqlite")
        rid = "legacy123"
        conn = sqlite3.connect(legacy)
        conn.execute("""CREATE TABLE rounds (id TEXT PRIMARY KEY, created_at TEXT NOT NULL,
            completed_at TEXT, status TEXT NOT NULL, charter TEXT NOT NULL,
            agents_json TEXT NOT NULL, mode TEXT NOT NULL)""")
        conn.execute("INSERT INTO rounds VALUES (?,?,?,?,?,?,?)", (rid, "2020-01-01", None,
            "open", CHARTER, json.dumps([asdict(a) for a in PEERS]), "demo"))
        conn.commit()
        conn.close()
        with CommonsStore(legacy) as migrated:
            self.assertIn("web_search", {r[1] for r in migrated.conn.execute("PRAGMA table_info(rounds)")})
            self.assertIn("max_calls", {r[1] for r in migrated.conn.execute("PRAGMA table_info(rounds)")})
            self.assertEqual(Collective(migrated, MockBroker(), CHARTER, PEERS).run(resume=True), rid)

    def test_concurrent_runner_is_rejected_before_broker_request(self):
        entered = threading.Event()
        release = threading.Event()

        class BlockingBroker(SpyBroker):
            def generate(self, researcher, kind, prompt, *, web_search=False):
                entered.set()
                release.wait(2)
                return super().generate(researcher, kind, prompt, web_search=web_search)

        errors = []
        broker = BlockingBroker()
        first_errors = []
        def run_first():
            with CommonsStore(self.db) as first_store:
                try:
                    Collective(first_store, broker, CHARTER, PEERS).run(stop_after="propose")
                except Exception as exc:
                    first_errors.append(exc)
        first = threading.Thread(target=run_first)
        first.start()
        self.assertTrue(entered.wait(2))
        second_store = CommonsStore(self.db)
        try:
            with self.assertRaisesRegex(RuntimeError, "already running"):
                Collective(second_store, SpyBroker(), CHARTER, PEERS).run()
        finally:
            release.set()
            first.join(3)
            second_store.close()
        self.assertFalse(first.is_alive())
        self.assertEqual(first_errors, [])
        self.assertEqual(len(broker.calls), 4)

    def test_independent_process_lock_and_crash_recovery(self):
        context = multiprocessing.get_context("spawn")
        acquired = context.Event()
        stop = context.Event()
        owner = context.Process(target=_hold_database_lock, args=(self.db, acquired, stop))
        owner.start()
        self.assertTrue(acquired.wait(10))
        broker = SpyBroker()
        with self.assertRaisesRegex(RuntimeError, "already running"):
            Collective(self.store, broker, CHARTER, PEERS).run()
        self.assertEqual(broker.calls, [])

        # Terminating a process releases the OS lock; no stale owner record needs clearing.
        owner.terminate()
        owner.join(10)
        self.assertFalse(owner.is_alive())
        rid = Collective(self.store, broker, CHARTER, PEERS).run(stop_after="propose")
        self.assertEqual(len(self.store.artifacts(rid, "proposal")), 4)

    def test_cli_close_and_multiround_admission_respect_runner_lock(self):
        rid = Collective(self.store, MockBroker(), CHARTER, PEERS).run(stop_after="propose")
        cfg = Path(self.temp.name) / "agents.json"
        cfg.write_text(json.dumps({"charter": CHARTER, "researchers": [
            {"id": r.id, "name": r.name, "model": r.model, "perspective": r.perspective}
            for r in PEERS]}))
        context = multiprocessing.get_context("spawn")
        acquired, stop = context.Event(), context.Event()
        owner = context.Process(target=_hold_database_lock, args=(self.db, acquired, stop))
        owner.start()
        self.assertTrue(acquired.wait(10))
        errors = io.StringIO()
        try:
            with contextlib.redirect_stderr(errors):
                self.assertEqual(main(["close", "--db", self.db, "--reason", "test close"]), 2)
                self.assertEqual(main(["cycle", "--db", self.db, "--config", str(cfg), "--rounds", "2",
                                       "--max-total-calls", "24"]), 2)
            self.assertIn("already running", errors.getvalue())
        finally:
            stop.set()
            owner.join(10)
        self.assertFalse(owner.is_alive())
        self.assertIsNone(self.store.round(rid)["closed_at"])
        self.assertEqual(self.store.conn.execute("SELECT COUNT(*) FROM rounds").fetchone()[0], 1)

    def test_process_crash_during_broker_call_resumes_unknown_attempt(self):
        context = multiprocessing.get_context("spawn")
        entered = context.Event()
        worker = context.Process(target=_crash_during_generation, args=(self.db, entered))
        worker.start()
        self.assertTrue(entered.wait(10))
        worker.join(10)
        self.assertEqual(worker.exitcode, 77)
        with CommonsStore(self.db) as recovered:
            rid = recovered.latest_open_round()["id"]
            started = [attempt for attempt in recovered.attempts(rid) if attempt["status"] == "started"]
            self.assertEqual(len(started), 1)
            self.assertEqual(started[0]["phase"], "proposal")
            self.assertEqual(len(recovered.artifacts(rid)), 0)
            self.assertEqual(Collective(recovered, MockBroker(), CHARTER, PEERS,
                                       max_calls=13).run(resume=True), rid)
            self.assertEqual(recovered.attempt_count(rid), 13)
            self.assertEqual(len(recovered.artifacts(rid)), 12)
            self.assertEqual(recovered.round(rid)["status"], "completed")
            self.assertEqual(recovered.round(rid)["max_calls"], 13)

    def test_independent_process_mock_broker_cannot_duplicate_requests(self):
        context = multiprocessing.get_context("spawn")
        entered = context.Event()
        release = context.Event()
        results = context.Queue()
        owner = context.Process(target=_run_blocked_collective,
                                args=(self.db, entered, release, results))
        owner.start()
        self.assertTrue(entered.wait(10))

        broker = SpyBroker()
        with self.assertRaisesRegex(RuntimeError, "already running"):
            Collective(self.store, broker, CHARTER, PEERS).run()
        self.assertEqual(broker.calls, [])
        release.set()
        owner.join(10)
        self.assertFalse(owner.is_alive())
        self.assertEqual(owner.exitcode, 0)
        self.assertEqual(results.get(timeout=2)[0], "ok")

    def test_simultaneous_first_open_serializes_legacy_migration(self):
        legacy = str(Path(self.temp.name) / "concurrent-legacy.sqlite")
        conn = sqlite3.connect(legacy)
        conn.execute("""CREATE TABLE rounds (id TEXT PRIMARY KEY, created_at TEXT NOT NULL,
            completed_at TEXT, status TEXT NOT NULL, charter TEXT NOT NULL,
            agents_json TEXT NOT NULL, mode TEXT NOT NULL)""")
        conn.commit()
        conn.close()

        context = multiprocessing.get_context("spawn")
        results = context.Queue()
        workers = [context.Process(target=_open_database, args=(legacy, results)) for _ in range(2)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(10)
            self.assertFalse(worker.is_alive())
            self.assertEqual(worker.exitcode, 0)
        self.assertEqual([results.get(timeout=2) for _ in workers], ["ok", "ok"])
        with CommonsStore(legacy) as migrated:
            names = {row[1] for row in migrated.conn.execute("PRAGMA table_info(rounds)")}
            self.assertTrue({"web_search", "max_calls"}.issubset(names))

    def test_solo_baseline_has_no_fake_peer_critiques(self):
        c = Collective(self.store, MockBroker(), CHARTER, PEERS[:1], max_calls=2)
        rid = c.run()
        self.assertEqual(len(self.store.artifacts(rid, "critique")), 0)
        self.assertEqual(self.store.attempt_count(rid), 2)

    def test_peer_reports_feed_next_round_not_same_round(self):
        broker = SpyBroker()
        c = Collective(self.store, broker, CHARTER, PEERS, max_calls=12, include_unverified_context=True)
        c.run()
        broker.calls.clear()
        rid = c.run(stop_after="propose")
        self.assertEqual(len(self.store.artifacts(rid, "proposal")), 4)
        self.assertTrue(any("DEMO ONLY: simulated investigation" in call[2] for call in broker.calls))

    def test_unverified_prior_findings_are_excluded_by_default(self):
        broker = SpyBroker()
        c = Collective(self.store, broker, CHARTER, PEERS)
        c.run()
        broker.calls.clear()
        c.run(stop_after="propose")
        self.assertFalse(any("DEMO ONLY: simulated investigation" in call[2] for call in broker.calls))

    def test_unknown_or_mismatched_resume_is_rejected(self):
        c = Collective(self.store, MockBroker(), CHARTER, PEERS)
        with self.assertRaisesRegex(ValueError, "no open round"):
            c.run(resume=True)
        c.run(stop_after="propose")
        with self.assertRaisesRegex(ValueError, "config changed"):
            Collective(self.store, MockBroker(), CHARTER + " changed", PEERS).run(resume=True)
        with self.assertRaisesRegex(ValueError, "incomplete round"):
            c.run()

    def test_no_fake_verification_from_model_sources(self):
        result = validate_artifact("finding", {"summary": "Observation", "method": "Reported browse",
            "result": "Claim", "limitations": "May be wrong", "next_question": "Try again?",
            "sources": [{"url": "https://example.com/study", "supports": "something"}]})
        self.assertEqual(result["verification"], "unverified_agent_report")
        self.assertEqual(result["sources"][0]["verification"], "agent_reported_unchecked")
        with self.assertRaises(InvalidResearchArtifact):
            validate_artifact("finding", {"summary": "yes", "method": "yes", "result": "yes",
                "limitations": "yes", "next_question": "yes", "sources": [{"url": "file:///etc/passwd", "supports": "x"}]})

    def test_json_validation(self):
        self.assertEqual(parse_json_response('```json\n{"a":1}\n```')["a"], 1)
        with self.assertRaises(InvalidResearchArtifact):
            parse_json_response("Some text: {\"a\": 1}")
        with self.assertRaises(InvalidResearchArtifact):
            validate_artifact("proposal", {"title": "Only a title"})

    def test_config_duplicate_ids(self):
        cfg = Path(self.temp.name) / "config.json"
        cfg.write_text(json.dumps({"charter": "OK", "researchers": [
            {"id": "same", "name": "A", "model": "m1", "perspective": "x"},
            {"id": "same", "name": "B", "model": "m2", "perspective": "y"}]}))
        with self.assertRaisesRegex(ValueError, "unique"):
            load_config(str(cfg))

    def test_cli_exports_and_never_enables_web_in_demo(self):
        cfg = Path(self.temp.name) / "config.json"
        cfg.write_text(json.dumps({"charter": CHARTER, "researchers": [
            {"id": r.id, "name": r.name, "model": r.model, "perspective": r.perspective} for r in PEERS]}))
        self.assertEqual(main(["cycle", "--db", self.db, "--config", str(cfg)]), 0)
        output = str(Path(self.temp.name) / "report.md")
        self.assertEqual(main(["export", "--db", self.db, "--output", output]), 0)
        self.assertIn("SIMULATED ONLY", Path(output).read_text())
        self.assertTrue(Path(output).with_suffix(".json").is_file())


class MultipleRoundTests(unittest.TestCase):
    def test_resume_budget_includes_remaining_open_work_and_fresh_rounds(self):
        with tempfile.TemporaryDirectory() as temp:
            database = str(Path(temp) / "cycle.sqlite")
            cfg = Path(temp) / "agents.json"
            cfg.write_text(json.dumps({"charter": CHARTER, "researchers": [
                {"id": r.id, "name": r.name, "model": r.model, "perspective": r.perspective} for r in PEERS]}))
            main(["cycle", "--db", database, "--config", str(cfg), "--stop-after", "debate"])
            with CommonsStore(database) as store:
                self.assertEqual(store.attempt_count(store.latest_open_round()["id"]), 8)
            self.assertEqual(main(["cycle", "--db", database, "--config", str(cfg), "--resume",
                                   "--rounds", "2", "--max-total-calls", "15"]), 2)
            with CommonsStore(database) as store:
                self.assertEqual(store.attempt_count(store.latest_open_round()["id"]), 8)
                self.assertEqual(store.conn.execute("SELECT COUNT(*) FROM rounds").fetchone()[0], 1)
            self.assertEqual(main(["cycle", "--db", database, "--config", str(cfg), "--resume",
                                   "--rounds", "2", "--max-total-calls", "16"]), 0)
            with CommonsStore(database) as store:
                rows = store.conn.execute("SELECT id,status FROM rounds ORDER BY created_at").fetchall()
                self.assertEqual(len(rows), 2)
                self.assertTrue(all(row["status"] == "completed" for row in rows))
                self.assertEqual(sum(store.attempt_count(row["id"]) for row in rows), 24)

    def test_multi_round_simulation_only_with_explicit_total_cap(self):
        with tempfile.TemporaryDirectory() as temp:
            database = str(Path(temp) / "cycle.sqlite")
            cfg = Path(temp) / "agents.json"
            cfg.write_text(json.dumps({"charter": CHARTER, "researchers": [
                {"id": r.id, "name": r.name, "model": r.model, "perspective": r.perspective} for r in PEERS]}))
            self.assertEqual(main(["cycle", "--db", database, "--config", str(cfg),
                                   "--rounds", "2", "--max-total-calls", "24"]), 0)
            with CommonsStore(database) as store:
                rows = store.conn.execute("SELECT * FROM rounds").fetchall()
                self.assertEqual(len(rows), 2)
                self.assertTrue(all(r["status"] == "completed" for r in rows))
                self.assertEqual(sum(store.attempt_count(r["id"]) for r in rows), 24)

class HttpAdapterTests(unittest.TestCase):
    def test_live_provider_requires_a_key(self):
        from unittest.mock import patch
        from commons_lab.providers import OpenRouterBroker
        with patch.dict("os.environ", {"OPENROUTER_API_KEY": ""}):
            with self.assertRaisesRegex(RuntimeError, "OPENROUTER_API_KEY"):
                OpenRouterBroker()

    def test_web_search_option_is_only_in_explicit_request(self):
        import io
        from unittest.mock import patch
        from commons_lab.providers import OpenRouterBroker

        fake = {"choices": [{"finish_reason": "stop", "message": {"content": json.dumps({
            "summary": "This is exploratory.", "method": "Used a test fixture.",
            "result": "No real evidence.", "limitations": "Mocked API response.",
            "next_question": "What would real sources show?", "sources": []
        })}}], "usage": {"prompt_tokens": 123, "completion_tokens": 45, "cost": 0.0001}}
        recorded = []
        def fake_urlopen(req, timeout):
            recorded.append(json.loads(req.data.decode("utf-8")))
            self.assertEqual(req.full_url, "https://openrouter.ai/api/v1/chat/completions")
            return io.BytesIO(json.dumps(fake).encode())

        with patch.dict("os.environ", {"OPENROUTER_API_KEY": "test-secret"}):
            with patch("commons_lab.providers._send_openrouter", side_effect=fake_urlopen):
                broker = OpenRouterBroker()
                r = Researcher("gpt", "GPT", "openai/gpt-6-luna", "Optional")
                no_web = broker.generate(r, "finding", "Test", web_search=False)
                yes_web = broker.generate(r, "finding", "Test", web_search=True)
        self.assertNotIn("tools", recorded[0])
        self.assertEqual(recorded[1]["tools"], [{"type": "openrouter:web_search"}])
        self.assertEqual(no_web.artifact["verification"], "unverified_agent_report")
        self.assertEqual(yes_web.usage["cost"], 0.0001)
        self.assertEqual(recorded[0]["model"], "openai/gpt-6-luna")

    def test_invalid_provider_artifact_is_rejected(self):
        import io
        from unittest.mock import patch
        from commons_lab.providers import OpenRouterBroker
        fake = {"choices": [{"message": {"content": '{"title":"Unsupported and incomplete"}'}}]}
        with patch.dict("os.environ", {"OPENROUTER_API_KEY": "test"}):
            with patch("commons_lab.providers._send_openrouter", return_value=io.BytesIO(json.dumps(fake).encode())):
                with self.assertRaisesRegex(RuntimeError, "Unusable proposal"):
                    OpenRouterBroker().generate(PEERS[0], "proposal", "Anything")


if __name__ == "__main__":
    unittest.main()
