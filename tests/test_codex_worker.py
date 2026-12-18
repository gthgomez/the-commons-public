import unittest
from io import BytesIO
import os
import tempfile
from pathlib import Path
from threading import Event
from unittest.mock import patch

from commons_lab.codex_worker import (
    CodexRpcError,
    CodexTransportError,
    CodexUnavailable,
    CodexWorker,
    _launcher_command,
)


class StubCodex(CodexWorker):
    def __init__(self, responses=()):
        super().__init__(cwd=".")
        self.responses = dict(responses)
        self.calls = []

    def _rpc(self, method, params=None):
        self.calls.append((method, params))
        response = self.responses[method]
        if isinstance(response, Exception):
            raise response
        return response


def _included_account():
    return {
        "account/read": {"account": {"type": "chatgpt", "planType": "plus"}},
        "account/rateLimits/read": {
            "ordinaryUsageAllowed": True,
            "rateLimits": {"credits": {"hasCredits": False, "unlimited": False}},
        },
        "model/list": {"data": [{"id": "gpt-6-luna", "supportedReasoningEfforts": [
            {"reasoningEffort": "low"}, {"reasoningEffort": "high"},
        ]}]},
    }


def _thread_start():
    return {
        "thread": {"id": "thread", "ephemeral": False},
        "model": "gpt-6-luna", "reasoningEffort": "low", "modelProvider": "openai",
        "serviceTier": "default", "approvalPolicy": "never",
        "sandbox": {"type": "readOnly", "networkAccess": False}, "instructionSources": [],
    }


def _turn(status="completed", items=None, error=None):
    return {"id": "turn", "status": status, "durationMs": 31, "error": error,
            "items": [] if items is None else items}


class CodexWorkerTests(unittest.TestCase):
    def test_accepts_only_confirmed_included_usage_for_advertised_effort(self):
        responses = _included_account()
        self.assertFalse(StubCodex(responses).preflight("gpt-6-luna", "low")["paid_credits_available"])
        with self.assertRaisesRegex(CodexUnavailable, "Unsupported single-worker"):
            StubCodex(responses).preflight("gpt-6-luna", "ultra")
        for update in ({"ordinaryUsageAllowed": None}, {"rateLimits": {"credits": None}},
                       {"rateLimitsByLimitId": {"extra": {"credits": {"hasCredits": True}}}},
                       {"rateLimitsByLimitId": {"extra": {"credits": None}}},
                       {"rateLimitsByLimitId": {"extra": {}}},
                       {"rateLimitsByLimitId": [{"extra": "malformed"}]}):
            with self.subTest(update=update):
                responses = _included_account()
                responses["account/rateLimits/read"].update(update)
                with self.assertRaises(CodexUnavailable):
                    StubCodex(responses).preflight("gpt-6-luna", "low")

    def test_auth_error_preserves_preflight_diagnostic_and_does_not_allocate_thread(self):
        responses = _included_account()
        responses.update({
            "config/read": {"config": {}}, "thread/start": _thread_start(),
            "account/rateLimits/read": CodexRpcError(
                "account/rateLimits/read", -32603, "unexpected status 401 Unauthorized\nprivate-marker",
            ),
        })
        worker = StubCodex(responses)
        with self.assertRaisesRegex(CodexUnavailable, "account/rateLimits/read.*HTTP 401") as failure:
            worker.preflight("gpt-6-luna", "low")
        self.assertNotIn("private-marker", str(failure.exception))
        with self.assertRaisesRegex(CodexUnavailable, "Check included usage"):
            worker.create_thread("gpt-6-luna", "low")
        self.assertEqual([method for method, _ in worker.calls], ["account/read", "account/rateLimits/read"])

    def test_refuses_inherited_tools_or_a_thread_with_weaker_sandbox(self):
        responses = _included_account()
        responses["config/read"] = {"config": {"mcp_servers": {"unexpected": {}}}}
        worker = StubCodex(responses)
        worker.preflight("gpt-6-luna", "low")
        with self.assertRaisesRegex(CodexUnavailable, "MCP servers"):
            worker.create_thread("gpt-6-luna", "low")
        self.assertNotIn("thread/start", [method for method, _ in worker.calls])
        started = _thread_start()
        started["sandbox"]["networkAccess"] = True
        responses.update({"config/read": {"config": {}}, "thread/start": started})
        worker = StubCodex(responses)
        worker.preflight("gpt-6-luna", "low")
        with self.assertRaisesRegex(CodexUnavailable, "isolated research thread"):
            worker.create_thread("gpt-6-luna", "low")

    def test_reports_inherited_instruction_sources_without_disclosing_paths(self):
        responses = _included_account()
        started = {**_thread_start(), "instructionSources": ["/private/profile/AGENTS.md"]}
        responses.update({"config/read": {"config": {}}, "thread/start": started})
        worker = StubCodex(responses)
        worker.preflight("gpt-6-luna", "low")
        with self.assertRaisesRegex(CodexUnavailable, "^Codex loaded inherited instructions"):
            worker.create_thread("gpt-6-luna", "low")

    def test_lost_start_response_never_replays_turn(self):
        responses = _included_account()
        responses.update({
            "config/read": {"config": {}}, "thread/start": _thread_start(),
            "turn/start": CodexTransportError("lost response"),
            "thread/turns/list": {"data": []},
        })
        worker = StubCodex(responses)
        worker.preflight("gpt-6-luna", "low")
        thread_id = worker.create_thread("gpt-6-luna", "low")
        with self.assertRaisesRegex(CodexTransportError, "lost response"):
            worker.start_turn(thread_id, "original prompt")
        self.assertEqual(worker.reconcile(thread_id).state, "unknown")
        with self.assertRaisesRegex(CodexUnavailable, "fresh, unused"):
            worker.start_turn(thread_id, "duplicate")
        self.assertEqual(sum(method == "turn/start" for method, _ in worker.calls), 1)
        self.assertEqual(sum(method == "account/rateLimits/read" for method, _ in worker.calls), 1)

    def test_reopened_worker_recovers_final_from_persisted_history(self):
        result = {"thread": {"id": "thread", "turns": [_turn(items=[
            {"id": "comment", "type": "agentMessage", "phase": "commentary", "text": "Working"},
            {"id": "final", "type": "agentMessage", "phase": "final_answer", "text": "  Result\n"},
        ])]}}
        worker = StubCodex({
            "thread/turns/list": CodexRpcError("thread/turns/list", -32600, "thread not loaded"),
            "thread/read": result,
        })
        outcome = worker.reconcile("thread")
        self.assertEqual((outcome.state, outcome.turn_id, outcome.output), ("completed", "turn", "  Result\n"))
        self.assertIsNone(outcome.raw_usage)
        self.assertIsNone(outcome.usage["input_tokens"])
        self.assertEqual(outcome.messages, ("Working", "  Result\n"))
        self.assertEqual(worker.reconcile("thread", "wrong").state, "unknown")

    def test_keeps_ambiguous_history_unknown_and_diagnoses_confirmed_capture_failure(self):
        commentary = {"id": "comment", "type": "agentMessage", "phase": "commentary", "text": "Working"}
        partial = {"id": "partial", "type": "agentMessage", "phase": "partial_answer", "text": "Draft"}
        for history in ([], [_turn(), _turn()]):
            with self.subTest(history=history):
                worker = StubCodex({"thread/turns/list": {"data": history}})
                self.assertEqual(worker.reconcile("thread").state, "unknown")
        worker = StubCodex({"thread/turns/list": {"data": [_turn(items=[commentary, partial])]}})
        outcome = worker.reconcile("thread")
        self.assertEqual(outcome.state, "capture_failed")
        self.assertEqual(outcome.messages, ("Working", "Draft"))

    def test_missing_live_final_is_recovered_from_history(self):
        output = {"id": "final", "type": "agentMessage", "phase": "final_answer", "text": "Recovered"}
        worker = StubCodex({"thread/turns/list": {"data": [_turn(items=[output])]}})
        worker._observe({"method": "turn/completed", "params": {"threadId": "thread", "turn": _turn()}})
        outcome = worker.reconcile("thread", "turn")
        self.assertEqual((outcome.state, outcome.output), ("completed", "Recovered"))

    def test_reports_available_usage_and_classifies_terminal_failure(self):
        outcomes = [
            ("rateLimitExceeded", "retryable_failure"),
            ("badRequest", "permanent_failure"),
            ("usageLimitExceeded", "permanent_failure"),
            ({"responseStreamDisconnected": {"httpStatusCode": 503}}, "unknown"),
            ({"httpConnectionFailed": {"httpStatusCode": 401}}, "permanent_failure"),
        ]
        for code, state in outcomes:
            with self.subTest(code=code):
                turn = _turn("failed", error={"codexErrorInfo": code, "message": "Failed"})
                worker = StubCodex({"thread/turns/list": {"data": [turn]}})
                usage = {"total": {"totalTokens": 220, "inputTokens": 150, "outputTokens": 70,
                                   "reasoningOutputTokens": 40}}
                worker._observe({"method": "thread/tokenUsage/updated", "params": {
                    "threadId": "thread", "turnId": "turn", "tokenUsage": usage,
                }})
                outcome = worker.reconcile("thread", "turn")
                self.assertEqual((outcome.state, outcome.duration_ms), (state, 31))
                self.assertEqual(outcome.raw_usage, usage)
                self.assertEqual(outcome.usage, {"input_tokens": 150, "output_tokens": 70,
                                               "reasoning_tokens": 40, "tool_calls": 0,
                                               "inference_ms": None, "cost_usd": None})

    def test_out_of_scope_tool_evidence_blocks_an_otherwise_completed_turn(self):
        worker = StubCodex({"thread/turns/list": {"data": [_turn(items=[
            {"id": "tool", "type": "mcpToolCall"},
            {"id": "final", "type": "agentMessage", "phase": "final_answer", "text": "Result"},
        ])]}})
        outcome = worker.reconcile("thread", "turn")
        self.assertEqual((outcome.state, outcome.error_code, outcome.tool_operations),
                         ("permanent_failure", "out_of_scope_tool", 1))
        self.assertEqual(outcome.output, "Result")

    def test_reader_delivers_protocol_responses_and_observes_notifications(self):
        worker = CodexWorker(cwd=".")
        stream = BytesIO(b'{"method":"turn/started","params":{"threadId":"thread",'
                         b'"turn":{"id":"turn","status":"inProgress","items":[]}}}\n'
                         b'{"id":1,"result":{"ok":true}}\n')
        worker._read(stream)
        self.assertEqual(worker._inbox.get_nowait()["result"], {"ok": True})
        self.assertEqual(worker._observed_turns["thread"]["id"], "turn")
        self.assertTrue(worker._closed.is_set())

    def test_wedged_stdin_write_times_out_and_ends_the_local_worker(self):
        stopped = Event()

        class WedgedStream:
            def write(self, data):
                stopped.wait()
                raise BrokenPipeError

        class Process:
            stdin = WedgedStream()

            def kill(self):
                stopped.set()

        worker = CodexWorker(cwd=".", timeout=0.01)
        worker._process = Process()
        with self.assertRaisesRegex(CodexTransportError, "Timed out writing"):
            worker._write({"method": "turn/start"})
        self.assertTrue(stopped.is_set())


class CodexEnvironmentTests(unittest.TestCase):
    def test_worker_environment_strips_credentials_and_uses_isolated_home(self):
        class Process:
            stdin = BytesIO()
            stdout = BytesIO(b"")

            def wait(self, timeout=None):
                return 0

            def terminate(self):
                return None

            def kill(self):
                return None

        with tempfile.TemporaryDirectory() as home, tempfile.TemporaryDirectory() as cwd:
            with patch.dict(os.environ, {
                "OPENAI_API_KEY": "secret-openai",
                "OPENROUTER_API_KEY": "secret-openrouter",
                "SOME_TOKEN": "secret-other",
                "CODEX_HOME": "ambient-should-not-be-used",
            }, clear=False), patch("commons_lab.codex_worker.subprocess.Popen",
                                   return_value=Process()) as popen, \
                    patch.object(CodexWorker, "_rpc", return_value={"userAgent": "test"}):
                worker = CodexWorker(executable="codex-not-installed", cwd=cwd, codex_home=home)
                worker.__enter__()
                worker.__exit__(None, None, None)
        command = popen.call_args.args[0]
        self.assertIn("web_search='disabled'", command)
        self.assertIn("model_provider='openai'", command)
        shim = _launcher_command(["codex.cmd", *command[1:]])
        self.assertNotIn(chr(92) + '"', shim[-1])
        environment = popen.call_args.kwargs["env"]
        self.assertEqual(environment["CODEX_HOME"], str(Path(home).resolve()))
        self.assertNotIn("OPENAI_API_KEY", environment)
        self.assertNotIn("OPENROUTER_API_KEY", environment)
        self.assertNotIn("SOME_TOKEN", environment)
        self.assertFalse(any("secret" in value for value in environment.values()))

    def test_npm_and_powershell_shims_use_explicit_launchers(self):
        cmd = _launcher_command([r"C:\tools\codex.cmd", "app-server"])
        self.assertEqual(cmd[0].lower(), os.environ.get("COMSPEC", "cmd.exe").lower())
        self.assertIn("codex.cmd", cmd[-1])
        ps1 = _launcher_command([r"C:\tools\codex.ps1", "app-server"])
        self.assertEqual(ps1[0], "powershell.exe")
        self.assertIn("-File", ps1)


if __name__ == "__main__":
    unittest.main()
