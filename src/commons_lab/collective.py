"""Equal peer orchestration: independent agendas, rotating critique, self-directed inquiry."""
from __future__ import annotations
from dataclasses import asdict
import json
import hashlib

from .collective_evidence import packet_prompt, validate_packet
from .prompts import proposal_prompt, critique_prompt, finding_prompt
from .providers import Broker, CodexBroker, Generated, MockBroker, RejectedResponse, UncertainDispatch
from .schema import Researcher, validate_artifact
from .store import CommonsStore


class CallBudgetExceeded(RuntimeError):
    pass


class Collective:
    def __init__(self, store: CommonsStore, broker: Broker, charter: str,
                 researchers: list[Researcher], *, mode: str = "demo", max_calls: int = 12,
                 web_search: bool = False, invocation_allowance: int | None = None,
                 include_unverified_context: bool = False, input_identity: str | None = None,
                 grant: dict | None = None, evidence: list | None = None):
        if mode not in ("demo", "live", "imported"):
            raise ValueError("unknown research execution mode")
        if max_calls < 1:
            raise ValueError("max_calls must be positive")
        self.store = store
        self.broker = broker
        self.charter = charter
        self.researchers = researchers
        self.mode = mode
        self.max_calls = max_calls
        self.web_search = web_search
        self.include_unverified_context = include_unverified_context
        self.input_identity = input_identity
        self.grant = grant or {}
        self.evidence = validate_packet(evidence)
        if self.evidence and (web_search or include_unverified_context or not input_identity):
            raise ValueError("A shared packet needs a frozen scope with browsing and prior context off")
        if invocation_allowance is not None and invocation_allowance < 0:
            raise ValueError("invocation allowance cannot be negative")
        self.invocation_allowance = invocation_allowance
        self.invocation_calls = 0

    def _invoke(self, round_id: str, agent: Researcher, kind: str, prompt: str,
                *, web: bool = False, target: str | None = None) -> None:
        # Durable check against new calls, including calls attempted before a restart.
        if self.store.attempt_count(round_id) >= self.max_calls:
            raise CallBudgetExceeded(f"round has reached its hard request-count cap ({self.max_calls}); "
                                     "the open round remains available for an explicit operator close; "
                                     "web search charges inside a request are NOT capped")
        if (self.invocation_allowance is not None and
                self.invocation_calls >= self.invocation_allowance):
            raise CallBudgetExceeded("this command has reached its invocation-wide model-call allowance")
        if self.grant or self.evidence:
            prompt += packet_prompt(self.evidence, kind)
        codex = isinstance(self.broker, CodexBroker)
        effective = f"{self.broker.SYSTEM}\n\n{prompt}" if codex else prompt
        dispatch = {
            "schema": "commons-dispatch/1", "purpose": kind, "target": target,
            "prompt_sha256": hashlib.sha256(effective.encode()).hexdigest(),
            "charter_sha256": hashlib.sha256(self.charter.encode()).hexdigest(),
            "provider": "codex-app-server" if codex else type(self.broker).__name__,
            "effort": self.broker.effort_by_id.get(agent.id, self.broker.effort) if codex else None,
            "web_search": web, "max_calls": self.max_calls, "grant": self.grant,
        }
        attempt_id = self.store.start_attempt(round_id, agent.id, kind, agent.model, dispatch=dispatch)
        self.invocation_calls += 1
        response = None
        options = {}
        if codex:
            def bind(thread_id, turn_id=None):
                self.store.bind_remote(round_id, attempt_id, thread_id, turn_id)
            options["bind_remote"] = bind
        try:
            response = self.broker.generate(agent, kind, prompt, web_search=web, **options)
            payload = validate_artifact(kind, response.artifact)
            if self.mode == "demo" and isinstance(self.broker, MockBroker) and "numeric_claim" in response.artifact:
                payload["numeric_claim"] = response.artifact["numeric_claim"]
            if response.origin is not None:
                if self.mode == "imported":
                    basis = next((item["payload"]["origin"]["original_sha256"]
                                  for item in self.store.artifacts(round_id, "proposal")
                                  if item["id"] == target), None)
                    if response.origin["basis"] != basis:
                        raise ValueError("portable record does not match the linked proposal commitment")
                payload["origin"] = response.origin
        except (UncertainDispatch, TimeoutError, ConnectionError):
            # A lost response is not a failed request. Preserve the start fence.
            raise
        except RejectedResponse as exc:
            self.store.fail_attempt(round_id, attempt_id, exc.usage)
            raise
        except Exception:
            self.store.fail_attempt(round_id, attempt_id, response.usage if isinstance(response, Generated) else {})
            raise
        self.store.add_artifact(round_id, kind, agent.id, payload, target,
                                attempt_id=attempt_id, usage=response.usage)

    def _get_or_create_round(self, resume: bool, stop_after: str) -> str:
        if resume:
            row = self.store.latest_open_round()
            if not row:
                raise ValueError("no open round to resume")
            old_agents = json.loads(row["agents_json"])
            if row["charter"] != self.charter or old_agents != [asdict(a) for a in self.researchers]:
                raise ValueError("config changed since round started; resume with the original config")
            if row["mode"] != self.mode:
                raise ValueError("cannot resume a round with a different demo/live mode or imported mode")
            if row["input_identity"] != self.input_identity:
                raise ValueError("cannot resume with a different study manifest")
            if row["web_search"] is None or row["max_calls"] is None:
                if self.mode == "live":
                    raise ValueError("cannot resume a legacy live round without its original web-search and call-cap policy")
                if self.web_search:
                    raise ValueError("cannot enable web search when resuming a legacy demo round")
                if row["max_calls"] is not None and row["max_calls"] != self.max_calls:
                    raise ValueError("round policy changed since it started; resume with the original --max-calls")
                # The new cap is enforceable; the historical web setting is still unknown.
                if row["max_calls"] is None:
                    with self.store.conn:
                        self.store.conn.execute("UPDATE rounds SET max_calls=? WHERE id=?",
                                                (self.max_calls, row["id"]))
            elif bool(row["web_search"]) != self.web_search or row["max_calls"] != self.max_calls:
                raise ValueError("round policy changed since it started; resume with the original web-search setting and --max-calls")
            if self.mode == "live" and any(a["status"] == "started" for a in self.store.attempts(row["id"])):
                raise ValueError("An earlier attempt needs reconciliation. No request was sent.")
            return str(row["id"])
        if self.store.latest_open_round():
            raise ValueError("there is an incomplete round; use --resume before creating a new one")
        required = len(self.researchers)
        if stop_after == "debate":
            required *= 1 if len(self.researchers) == 1 else 2
        elif stop_after == "full":
            required *= 2 if len(self.researchers) == 1 else 3
        if self.max_calls < required:
            raise ValueError(f"request cap {self.max_calls} cannot complete the selected {stop_after} stage; {required} requests are required")
        return self.store.create_round(self.charter, [asdict(a) for a in self.researchers], self.mode,
                                       self.web_search, self.max_calls, self.input_identity)

    def run(self, *, resume: bool = False, stop_after: str = "full") -> str:
        if stop_after not in {"propose", "debate", "full"}:
            raise ValueError("unknown stop_after value")
        lock = self.store.runner_lock()
        try:
            return self.run_locked(resume=resume, stop_after=stop_after)
        finally:
            self.store.release_runner_lock(lock)

    def run_locked(self, *, resume: bool = False, stop_after: str = "full") -> str:
        """Run while the caller holds this store's runner lock."""
        if stop_after not in {"propose", "debate", "full"}:
            raise ValueError("unknown stop_after value")
        required = self._pending_calls(resume=resume, stop_after=stop_after)
        if self.invocation_allowance is not None and required > self.invocation_allowance:
            raise CallBudgetExceeded(f"requested stage needs {required} calls but this command has only "
                                     f"{self.invocation_allowance} available; no work was started")
        return self._run_locked(resume=resume, stop_after=stop_after)

    def _pending_calls(self, *, resume: bool, stop_after: str) -> int:
        stages = ["proposal"]
        if stop_after != "propose" and len(self.researchers) > 1:
            stages.append("critique")
        if stop_after == "full":
            stages.append("finding")
        round_row = self.store.latest_open_round() if resume else None
        if resume and round_row is None:
            return 0  # _get_or_create_round returns the user-facing missing-round error.
        return sum(1 for stage in stages for agent in self.researchers
                   if not round_row or not self.store.has_artifact(round_row["id"], stage, agent.id))

    def _run_locked(self, *, resume: bool, stop_after: str) -> str:
        round_id = self._get_or_create_round(resume, stop_after)
        shared_prior = self.store.commons_memory() if self.include_unverified_context else []
        for agent in self.researchers:
            if not self.store.has_artifact(round_id, "proposal", agent.id):
                history = self.store.prior_history(agent.id) if self.include_unverified_context else []
                prompt = proposal_prompt(agent, self.charter, history, shared_prior)
                self._invoke(round_id, agent, "proposal", prompt)
        if stop_after == "propose":
            return round_id

        proposals = {a["author"]: a for a in self.store.artifacts(round_id, "proposal")}
        if len(proposals) != len(self.researchers):
            raise RuntimeError("cannot debate before independent proposals are complete")
        if len(self.researchers) > 1:
            # Every researcher critiques exactly one other peer. Every proposal gets one critique.
            # Rotating assignment in subsequent rounds prevents a permanent leader or judge.
            # Counter is stable across resumes because completed round count is persisted.
            round_number = self.store.conn.execute("SELECT COUNT(*) FROM rounds WHERE created_at < (SELECT created_at FROM rounds WHERE id=?)", (round_id,)).fetchone()[0]
            shift = 1 + (round_number % (len(self.researchers) - 1))
            for i, agent in enumerate(self.researchers):
                if not self.store.has_artifact(round_id, "critique", agent.id):
                    target = self.researchers[(i + shift) % len(self.researchers)]
                    self._invoke(round_id, agent, "critique", critique_prompt(agent, proposals[target.id]["payload"]),
                                 target=proposals[target.id]["id"])
        if stop_after == "debate":
            return round_id

        critiques = self.store.artifacts(round_id, "critique")
        for agent in self.researchers:
            if not self.store.has_artifact(round_id, "finding", agent.id):
                own_proposal = proposals[agent.id]
                comments = [c["payload"] for c in critiques if c["target"] == own_proposal["id"]]
                prompt = finding_prompt(agent, self.charter, own_proposal["payload"], comments, self.web_search)
                self._invoke(round_id, agent, "finding", prompt, web=self.web_search, target=own_proposal["id"])
        if len(self.store.artifacts(round_id, "finding")) == len(self.researchers):
            self.store.finish_round(round_id)
        return round_id
