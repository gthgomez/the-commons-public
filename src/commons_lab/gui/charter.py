"""Server-side charter proposals and validation for the graphical workspace.

Suggestions are deterministic templates. They are proposals, not execution
authority, and never spend model calls. The frozen charter is validated by the
same parser used by the CLI before a project database is created.
"""

from __future__ import annotations

import json
import re

from ..project_store import parse_charter
from . import GUI_SCHEMA

MAX_QUESTION = 4000
MAX_CHARTER = 12000
DRAFT_SCHEMA = "commons-gui-draft/1"
DEFAULT_ALLOWANCE = {"turns": 8, "rounds": 3, "attempts_per_assignment": 2}
EXPLORATORY_POLICY = {"schema": "commons-qualification-policy/2", "profile": "exploratory", "claims": []}
IDENTIFIER = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.:/-]{0,127}")
MODEL_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.:/-]{0,127}")


def _text(value, label, limit):
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValueError(f"{label} must be nonempty text up to {limit} characters")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError(f"{label} must be valid UTF-8") from None
    return value.strip()


def title_from_question(question: str) -> str:
    cleaned = " ".join(question.split())
    if len(cleaned) <= 72:
        return cleaned.rstrip(" ?!.") or "New investigation"
    cut = cleaned[:72].rsplit(" ", 1)[0]
    return (cut.rstrip(" ,;:") or cleaned[:72]) + "…"


def default_charter_text(question: str, profile: str, allowance: dict) -> str:
    text = (
        f"Investigate this question: {question}\n\n"
        "Work only from the registered evidence and the bounded investigation allowance. "
        "Distinguish what was observed from what was inferred. Preserve negative results, "
        "alternative explanations and unresolved uncertainty. Do not claim external access, "
        "tools or verification that the record does not contain.\n\n"
    )
    if profile == "exploratory":
        text += (
            "This is an exploratory investigation. No claim checks are preregistered, so every "
            "conclusion remains agent-reported and unverified. Do not present completion as proof.\n\n"
        )
    else:
        text += (
            "This project has preregistered claim checks. Address only the registered scope for "
            "those claims; the reviewer checks the computation and source independently.\n\n"
        )
    text += (
        f"The hard allowance is {allowance['turns']} worker turns over at most "
        f"{allowance['rounds']} reviewed round(s). A turn is a durable dispatch reservation, "
        "not a token or dollar guarantee. Stop when the registered evidence can no longer "
        "distinguish the competing explanations."
    )
    return text


def build_charter(*, project_id, question, title, profile, workers, allowance,
                  sources, qualification, parent=None, mode="live", charter_text=None, materials=None, planning=None):
    project_id = _text(project_id, "project id", 128)
    if not IDENTIFIER.fullmatch(project_id):
        raise ValueError("invalid project id")
    question = _text(question, "question", MAX_QUESTION)
    title = _text(title, "title", 200)
    if profile not in ("exploratory", "verified"):
        raise ValueError("unsupported project profile")
    if mode not in ("live", "demo"):
        raise ValueError("unsupported project mode")
    if profile == "exploratory":
        if qualification != EXPLORATORY_POLICY:
            raise ValueError("exploratory projects cannot carry registered claim checks")
    elif not isinstance(qualification, dict) or not qualification.get("claims"):
        raise ValueError("verified projects require at least one registered claim")
    workers = {
        "investigator": {"model": _model(workers["investigator"]["model"]),
                         "effort": _model(workers["investigator"]["effort"])},
        "reviewer": {"model": _model(workers["reviewer"]["model"]),
                     "effort": _model(workers["reviewer"]["effort"])},
    }
    allowance = validate_allowance(allowance)
    if charter_text is None:
        charter_text = default_charter_text(question, profile, allowance)
    else:
        charter_text = _text(charter_text, "charter", MAX_CHARTER)
    charter = {
        "schema": "commons-project/1",
        "id": project_id,
        "title": title,
        "question": question,
        "charter": charter_text,
        "profile": profile,
        "mode": mode,
        "memory": "none",
        "strategy": "fixed-solo",
        "workers": workers,
        "allowance": allowance,
        "sources": sources or [],
        "qualification": qualification,
    }
    if mode == "live":
        charter["continuation"] = "discriminating-test/1"
    if materials:
        charter["supplied_material"] = materials
    if planning:
        charter["planning"] = planning
    if parent:
        charter["parent"] = _text(parent, "parent project", 128)
    raw = json.dumps(charter, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    if len(raw) > 1_048_576:
        raise ValueError("proposed charter exceeds the byte limit")
    parse_charter(raw)
    return charter, raw


def validate_allowance(allowance):
    if not isinstance(allowance, dict):
        raise ValueError("allowance must be an object")
    try:
        turns = int(allowance.get("turns"))
        rounds = int(allowance.get("rounds"))
        attempts = int(allowance.get("attempts_per_assignment", 2))
    except (TypeError, ValueError):
        raise ValueError("allowance values must be integers") from None
    if not 3 <= turns <= 20:
        raise ValueError("turns must be between 3 and 20 for the graphical workspace")
    if not 1 <= rounds <= 6:
        raise ValueError("rounds must be between 1 and 6")
    if not 1 <= attempts <= 3:
        raise ValueError("attempts per assignment must be between 1 and 3")
    return {"turns": turns, "rounds": rounds, "attempts_per_assignment": attempts}


def _model(value):
    value = _text(value, "model setting", 128)
    if not MODEL_ID.fullmatch(value):
        raise ValueError("invalid model or effort identifier")
    return value


def make_draft_payload(*, draft_id, project_id, question, title, workers, allowance,
                       profile="exploratory", sources=None, qualification=None,
                       parent=None, mode="live", depth="deep", plan=None,
                       plan_status="none", plan_meta=None, original_request=None,
                       attachments=None, planning_authorized=False):
    question = _text(question, "question", MAX_QUESTION)
    title = title or title_from_question(question)
    allowance = validate_allowance(allowance)
    profile = profile if profile in ("exploratory", "verified") else "exploratory"
    qualification = qualification if profile == "verified" else dict(EXPLORATORY_POLICY)
    sources = list(sources or [])
    charter, raw = build_charter(
        project_id=project_id, question=question, title=title, profile=profile,
        workers=workers, allowance=allowance, sources=sources, qualification=qualification,
        parent=parent, mode=mode,
    )
    return {
        "schema": DRAFT_SCHEMA,
        "id": draft_id,
        "version": 1,
        "created_at": None,
        "updated_at": None,
        "question": question,
        "title": title,
        "profile": profile,
        "mode": mode,
        "workers": charter["workers"],
        "allowance": allowance,
        "sources": sources,
        "qualification": qualification,
        "charter_text": charter["charter"],
        "parent": parent,
        "planned_project_id": project_id,
        "suggested_charter_sha256": _sha(raw),
        "approved": None,
        "preflight": None,
        "project_id": None,
        "depth": depth,
        "original_request": original_request or question,
        "attachments": list(attachments or []),
        "planning_authorized": bool(planning_authorized),
        "plan": plan,
        "plan_status": plan_status,
        "plan_meta": plan_meta,
        "consent": None,
    }


def _sha(data: bytes) -> str:
    import hashlib
    return hashlib.sha256(data).hexdigest()


def sanitize_draft(raw):
    """Reject a corrupted or edited draft file rather than guessing its meaning."""
    if not isinstance(raw, dict) or raw.get("schema") != DRAFT_SCHEMA:
        raise ValueError("invalid draft record")
    for field in ("id", "question", "title", "charter_text"):
        if not isinstance(raw.get(field), str) or not raw[field].strip():
            raise ValueError("draft is missing required text")
    if not IDENTIFIER.fullmatch(raw["id"]):
        raise ValueError("invalid draft identity")
    if not isinstance(raw.get("planned_project_id"), str) or not IDENTIFIER.fullmatch(raw["planned_project_id"]):
        raise ValueError("invalid planned project identity")
    if type(raw.get("version")) is not int or raw["version"] < 1:
        raise ValueError("invalid draft version")
    # Optional intent-first fields: older drafts remain readable with defaults.
    raw.setdefault("depth", "deep")
    if raw["depth"] not in ("quick", "deep", "extended"):
        raise ValueError("invalid depth")
    if not isinstance(raw.get("original_request"), str) or not raw["original_request"].strip():
        raw["original_request"] = raw["question"]
    if not isinstance(raw.get("attachments"), list):
        raw["attachments"] = []
    raw.setdefault("planning_authorized", False)
    raw.setdefault("plan", None)
    if raw.get("plan_status") not in ("none", "pending", "ready", "failed", "provisional"):
        raw["plan_status"] = "ready" if isinstance(raw.get("plan"), dict) else "none"
    raw.setdefault("plan_meta", None)
    raw.setdefault("consent", None)
    return raw
