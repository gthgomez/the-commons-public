import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from commons_lab.codex_worker import CodexOutcome
from commons_lab.providers import CodexBroker, _native_codex_executable
from commons_lab.schema import Researcher, load_config


PROPOSAL = {
    "title": "Test the evidence boundary",
    "question": "Which check separates assertion from evidence?",
    "hypothesis": "A deterministic check is more reliable than a second opinion.",
    "why_worthy": "It tests a concrete trust boundary.",
    "falsification_test": "Compare a matching and a mismatching assertion.",
    "next_step": "Run the mismatching control.",
}
RESEARCHER = Researcher("protocol", "Protocol Researcher", "gpt-6-luna", "Test the boundary.")


class FakeWorker:
    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.preflight_args = None
        self.thread = None
        self.prompt = None

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return None

    def preflight(self, model, effort):
        self.preflight_args = (model, effort)

    def create_thread(self, model, effort):
        self.thread = "thread"
        return self.thread

    def start_turn(self, thread, prompt):
        self.prompt = prompt
        return "turn-1"

    def reconcile(self, thread, turn_id=None):
        return self.outcomes.pop(0) if len(self.outcomes) > 1 else self.outcomes[0]


class CodexBrokerTests(unittest.TestCase):
    def test_proposal_uses_isolated_codex_and_validates_json(self):
        with TemporaryDirectory() as home:
            workers = []

            def factory(**kwargs):
                worker = FakeWorker([
                    CodexOutcome("running", "thread", "turn-1"),
                    CodexOutcome("completed", "thread", "turn-1", json.dumps(PROPOSAL),
                                 usage={"input_tokens": 12, "output_tokens": 4,
                                        "cost_usd": None}),
                ])
                workers.append(worker)
                return worker

            broker = CodexBroker(codex_home=home, worker_factory=factory)
            generated = broker.generate(RESEARCHER, "proposal", "independent prompt")
        self.assertEqual(generated.artifact, PROPOSAL)
        self.assertEqual(generated.usage, {"prompt_tokens": 12, "completion_tokens": 4})
        self.assertEqual(generated.origin["kind"], "codex_app_server")
        self.assertEqual(workers[0].preflight_args, ("gpt-6-luna", "low"))
        self.assertIn("You are an equal-status", workers[0].prompt)

    def test_web_search_and_failed_turns_fail_closed(self):
        with TemporaryDirectory() as home:
            broker = CodexBroker(codex_home=home)
            with self.assertRaisesRegex(RuntimeError, "no web search"):
                broker.generate(RESEARCHER, "proposal", "prompt", web_search=True)

            def failed_factory(**kwargs):
                return FakeWorker([CodexOutcome("permanent_failure", "thread", "turn-1",
                                                error="provider failure")])

            broker = CodexBroker(codex_home=home, worker_factory=failed_factory)
            with self.assertRaisesRegex(RuntimeError, "ended permanent_failure"):
                broker.generate(RESEARCHER, "proposal", "prompt")

    def test_unusable_output_is_not_retained(self):
        with TemporaryDirectory() as home:
            def invalid_factory(**kwargs):
                return FakeWorker([CodexOutcome("completed", "thread", "turn-1", "{not json")])

            broker = CodexBroker(codex_home=home, worker_factory=invalid_factory)
            with self.assertRaisesRegex(RuntimeError, "Unusable proposal output"):
                broker.generate(RESEARCHER, "proposal", "prompt")

    def test_timeout_closes_the_worker(self):
        with TemporaryDirectory() as home:
            closed = []

            class TimeoutWorker(FakeWorker):
                def __exit__(self, *exc_info):
                    closed.append(True)
                    return None

                def reconcile(self, thread, turn_id=None):
                    return CodexOutcome("running", thread, turn_id)

            broker = CodexBroker(codex_home=home, timeout=0.01, poll_seconds=0.001,
                                 worker_factory=lambda **kwargs: TimeoutWorker([]))
            with self.assertRaisesRegex(RuntimeError, "timed out"):
                broker.generate(RESEARCHER, "proposal", "prompt")
        self.assertEqual(closed, [True])

    def test_cli_codex_boundaries(self):
        from commons_lab import cli
        with TemporaryDirectory() as folder:
            db = str(Path(folder) / "cli.sqlite")
            with self.assertRaises(SystemExit) as caught:
                cli.main(["cycle", "--codex", "--live", "--db", db])
            self.assertEqual(caught.exception.code, 2)
            with self.assertRaises(SystemExit) as caught:
                cli.main(["cycle", "--codex", "--web-search", "--db", db])
            self.assertEqual(caught.exception.code, 2)
            self.assertEqual(cli.main([
                "cycle", "--codex", "--codex-home", str(Path.home() / ".codex"), "--db", db,
            ]), 2)

    def test_codex_model_override_is_explicit_and_preserves_perspectives(self):
        from commons_lab import cli
        with TemporaryDirectory() as folder, patch.object(cli, "CodexBroker") as broker:
            args = ["cycle", "--db", str(Path(folder) / "test.db")]
            with self.assertRaises(SystemExit):
                cli.main(args + ["--codex-model", "native"])
            args += ["--codex", "--codex-home", folder]
            self.assertEqual(cli.main(args), 2)
            broker.assert_not_called()
            with patch.object(cli, "Collective", side_effect=RuntimeError("offline")) as collective:
                self.assertEqual(cli.main(args + ["--codex-model", "native"]), 2)
            agents = collective.call_args.args[3]
            defaults = load_config(cli.DEFAULT_CONFIG)[1]
            self.assertEqual([a.model for a in agents], ["native"] * len(defaults))
            self.assertEqual([a.perspective for a in agents], [a.perspective for a in defaults])

    def test_native_executable_is_preferred_over_npm_shim(self):
        with TemporaryDirectory() as appdata:
            vendor = (Path(appdata) / "npm" / "node_modules" / "@openai" / "codex" / "node_modules"
                      / "@openai" / "codex-win32-x64" / "vendor" / "x86_64-pc-windows-msvc"
                      / "bin" / "codex.exe")
            vendor.parent.mkdir(parents=True)
            vendor.write_text("", encoding="utf-8")
            with patch.dict(os.environ, {"APPDATA": appdata}):
                self.assertEqual(_native_codex_executable("codex"), str(vendor))

    def test_profile_with_global_config_is_rejected(self):
        with TemporaryDirectory() as home:
            Path(home, "config.toml").write_text("model = 'global'\n", encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "config.toml"):
                CodexBroker(codex_home=home)

    def test_live_config_uses_two_equal_codex_agents(self):
        charter, agents = load_config(str(Path(__file__).resolve().parents[1] / "config" / "commons-codex.json"))
        self.assertIn("preserve the distinction", charter)
        self.assertEqual([agent.id for agent in agents], ["protocol", "human"])
        self.assertTrue(all(agent.model == "gpt-6-luna" for agent in agents))


if __name__ == "__main__":
    unittest.main()
