"""Deterministic, unmistakably simulated sample workspace.

The demo uses the real ledger, assignment, qualification and report path with a
local worker that never starts a provider process. It lives under ``demo/`` and
is labelled ``mode: demo`` so live runs cannot be confused with it.
"""

from __future__ import annotations

from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory

from ..codex_worker import CodexOutcome
from ..collective import Collective
from ..project import run_project, start_project
from ..project_store import ProjectStore
from ..providers import MockBroker
from ..schema import load_config
from ..store import CommonsStore

DEMO_REVISION = "demo-v1"
SOURCE_ID = "bench-note"
SOURCE_TEXT = """# Synthetic field note — coastal sensor calibration

This note is a deterministic fixture, not a real field record.

The reference sensor drift is 0.4 percent per year under the recorded bench
conditions. The field unit drifted more (about four percent per year), which is
consistent with a housing seal problem. The bench observation is limited to one
unit and one year; it does not establish the fleet-wide drift.

No independent laboratory reproduced these numbers. Treat them as an
illustration of claim-level evidence, not as a scientific finding.
"""
SOURCE_SHA256 = hashlib.sha256(SOURCE_TEXT.encode("utf-8")).hexdigest()
CLAIM = {
    "id": "reference-drift",
    "statement": "The reference sensor drift is 0.4 percent per year.",
    "source": SOURCE_ID,
    "method": {
        "kind": "exact-text",
        "value": "0.4 percent per year",
        "support": "drift is 0.4 percent per year",
        "contradiction": None,
    },
    "negative_control": "9.9 percent per year",
}


def demo_charter():
    return {
        "schema": "commons-project/1",
        "id": "demo-sensor-calibration",
        "title": "How stable is the reference sensor?",
        "question": "How stable is the reference sensor, and what does the evidence actually support?",
        "charter": (
            "Investigate the stability of the reference sensor using only the frozen synthetic "
            "bench note. Separate the bench observation from the field observation, identify the "
            "limits of a one-unit, one-year record, and preserve the possibility that the numbers "
            "are illustrative rather than scientific. The registered claim is a reproducibility "
            "control for this sample, not proof about a real fleet."
        ),
        "profile": "verified",
        "mode": "demo",
        "memory": "none",
        "strategy": "fixed-solo",
        "workers": {
            "investigator": {"model": "demo-investigator", "effort": "low"},
            "reviewer": {"model": "demo-reviewer", "effort": "low"},
        },
        "allowance": {"turns": 3, "rounds": 1, "attempts_per_assignment": 1},
        "sources": [{
            "id": SOURCE_ID,
            "urls": ["https://example.com/commons-demo-bench-note"],
            "sha256": SOURCE_SHA256,
            "text": SOURCE_TEXT,
        }],
        "qualification": {"schema": "commons-qualification-policy/1", "claims": [CLAIM]},
    }


AGENDA = {
    "objective": "Separate the bench observation from the field observation and state its limits.",
    "question": "What does the frozen bench note support about reference-sensor drift?",
    "experiment": "Compare the registered drift passage with the field observation and enumerate the scope limits.",
    "hypotheses": [
        {"hypothesis": "The bench note supports a 0.4 percent per year reference drift.",
         "prediction": "The registered passage contains the exact drift statement."},
        {"hypothesis": "The bench note supports a fleet-wide stability claim.",
         "prediction": "The note contains a fleet-level measurement, which it does not."},
    ],
    "fallback": "Check whether the note distinguishes a bench unit from a field unit.",
}

REPORT = {
    "report": (
        "The frozen synthetic note reports that the reference sensor drift is 0.4 percent per "
        "year under the recorded bench conditions. It also reports a larger field drift of about "
        "four percent per year. The registered claim is reproduced exactly. This is a single "
        "bench unit and one year of observation; it does not establish fleet-wide behaviour."
    ),
    "limitations": (
        "One synthetic unit, one year, no independent laboratory reproduction, and no raw "
        "measurements. The note itself is a fixture."
    ),
    "negative_results": (
        "No fleet-level measurement or multi-year trend is present. The field observation does "
        "not support the bench value as a general rate."
    ),
    "alternatives": (
        "A housing-seal problem could explain the field unit. The bench value could be a "
        "calibration artifact rather than a stable physical property."
    ),
    "claims": [{
        "id": CLAIM["id"],
        "statement": CLAIM["statement"],
        "source": CLAIM["source"],
        "asserted": "0.4 percent per year",
    }],
}

REVIEW = {
    "claims": [{
        "id": CLAIM["id"],
        "disposition": "supported",
        "quote": "The reference sensor drift is 0.4 percent per year",
        "rationale": (
            "The exact registered passage is present in the frozen source. The claim is limited "
            "to the bench condition and this sample; it does not generalize to the field unit."
        ),
    }],
    "severe_failures": [],
    "follow_up": None,
}


class DemoWorker:
    """Offline worker used only for the sample workspace. Never opens a provider."""

    def __init__(self):
        self._threads = {}
        self._counter = 0

    def preflight(self, model, effort):
        return {"route": "offline-demo", "model": model, "effort": effort,
                "paid_credits_available": False, "live": False}

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return None

    def create_thread(self, model, effort):
        self._counter += 1
        thread = f"demo-thread-{self._counter}"
        self._threads[thread] = {"model": model, "effort": effort, "turn": None, "output": None}
        return thread

    def start_turn(self, thread, prompt, *, output_schema=None):
        if thread not in self._threads:
            raise RuntimeError("unknown demo thread")
        context = json.loads(prompt.split("\n\n")[-1])
        assignment = context.get("assignment", "")
        if assignment == "agenda":
            output = AGENDA
        elif assignment.startswith("investigate"):
            output = REPORT
        else:
            output = REVIEW
        turn = f"demo-turn-{self._counter}"
        self._threads[thread]["turn"] = turn
        self._threads[thread]["output"] = json.dumps(output, sort_keys=True)
        return turn

    def reconcile(self, thread_id, turn_id=None):
        item = self._threads.get(thread_id)
        if not item or not item["turn"]:
            return CodexOutcome("unknown", thread_id, turn_id, error="demo thread not found")
        return CodexOutcome("completed", thread_id, item["turn"], output=item["output"],
                            usage={"input_tokens": 0, "output_tokens": 0,
                                   "reasoning_tokens": 0, "tool_calls": 0,
                                   "inference_ms": None, "cost_usd": None})

    def interrupt(self, thread_id, turn_id):
        return None


def ensure_demo(root):
    """Create the sample project once, atomically. Returns its database path."""
    root = Path(root)
    target = root / "demo" / f"{DEMO_REVISION}.sqlite"
    if target.is_file() and target.stat().st_size > 0:
        return target
    target.parent.mkdir(parents=True, exist_ok=True)
    resource = Path(__file__).resolve().parent.parent / "resources" / "demo" / f"{DEMO_REVISION}.sqlite"
    if resource.is_file():
        temporary = target.with_name(f".{target.name}.{os.getpid()}.tmp")
        shutil.copyfile(resource, temporary)
        os.replace(temporary, target)
        return target
    with TemporaryDirectory(dir=target.parent, prefix=".demo-") as stage:
        database = Path(stage) / "demo.sqlite"
        with closing(ProjectStore(database, initialize=True)) as store:
            start_project(store, json.dumps(demo_charter(), sort_keys=True).encode("utf-8"))
        with closing(ProjectStore(database)) as store:
            result = run_project(store, DemoWorker(), wait_seconds=30, poll_seconds=0)
        if result != "completed":
            raise RuntimeError(f"demo project did not complete: {result}")
        os.replace(database, target)
    return target


def ensure_demo_collective(root):
    """Create a clearly simulated collective round in its own database."""
    root = Path(root)
    target = root / "demo" / f"collective-{DEMO_REVISION}.sqlite"
    if target.is_file() and target.stat().st_size > 0:
        return target
    target.parent.mkdir(parents=True, exist_ok=True)
    resource = Path(__file__).resolve().parent.parent / "resources" / "demo" / f"collective-{DEMO_REVISION}.sqlite"
    if resource.is_file():
        temporary = target.with_name(f".{target.name}.{os.getpid()}.tmp")
        shutil.copyfile(resource, temporary)
        os.replace(temporary, target)
        return target
    config = Path(__file__).resolve().parent.parent / "resources" / "researchers.json"
    charter, agents = load_config(str(config))
    with TemporaryDirectory(dir=target.parent, prefix=".collective-") as stage:
        database = Path(stage) / "collective.sqlite"
        with closing(CommonsStore(str(database))) as store:
            collective = Collective(store, MockBroker(), charter, agents, mode="demo",
                                    max_calls=12, invocation_allowance=12)
            collective.run()
        os.replace(database, target)
    return target
