"""CLI and GUI must identify the same project, charter and attempts."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from commons_lab.gui.service import Workspace


class CliGuiIdentityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.workspace = Workspace(self.root / "data")
        draft = self.workspace.create_draft("Does the CLI see the same project?")
        charter, raw = self.workspace._draft_charter(draft)
        draft["preflight"] = {
            "ok": True, "charter_sha256": hashlib.sha256(raw).hexdigest(),
            "checked_at": "2026-12-08T00:00:00+00:00",
            "expires_at": "2030-01-01T00:00:00+00:00", "workers": {},
            "codex_home": self.workspace.settings().get("codex_home"),
            "executable": self.workspace.find_codex(),
        }
        self.workspace._atomic_json(self.workspace._draft_path(draft["id"]), draft)
        approved = self.workspace.approve_draft(
            draft["id"], draft["version"],
            {"scope": True, "privacy": True, "allowance": True, "provider": True},
        )
        self.summary = self.workspace.start_draft(draft["id"], approved["version"])
        self.database = self.workspace.projects_dir / f"{self.summary['id']}.sqlite"

    def _cli(self, *args):
        environment = dict(os.environ)
        environment["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
        result = subprocess.run(
            [sys.executable, "-m", "commons_lab", *args],
            capture_output=True, text=True, timeout=30, env=environment,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_cli_status_reports_the_gui_identity(self):
        status = self._cli("project", "--db", str(self.database), "status")
        self.assertEqual(status["id"], self.summary["id"])
        self.assertEqual(status["state"], self.summary["state"])
        self.assertEqual(status["charter_sha256"], self.summary["charter_sha256"])
        self.assertEqual(status["turns_reserved"], 0)

    def test_cli_verify_reads_the_gui_record_without_migration(self):
        before = hashlib.sha256(self.database.read_bytes()).hexdigest()
        result = self._cli("project", "--db", str(self.database), "verify")
        self.assertEqual(result["qualification_receipts_reproduced"], 0)
        after = hashlib.sha256(self.database.read_bytes()).hexdigest()
        self.assertEqual(before, after, "read-only verification changed the project database")
