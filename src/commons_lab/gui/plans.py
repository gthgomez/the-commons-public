"""Local review and single-use, version-bound remote planning."""
from __future__ import annotations

from contextlib import contextmanager
from hashlib import sha256
import json

from .. import planning
from ..accounting import summarize
from ..store import acquire_runner_lock, release_runner_lock
from .errors import GuiError, conflict
from .intake import _build_prompt, material_manifest

POLICY = "commons-planning-consent/2"


@contextmanager
def editing(workspace, key):
    with workspace._lock:
        path = workspace._draft_path(key).with_suffix(".lock")
        handle = acquire_runner_lock(path, blocking=True)
        try:
            yield
        finally:
            release_runner_lock(handle)


def version(draft, expected):
    if draft.get("project_id"):
        raise conflict("ALREADY_STARTED", "This draft has already become a project.")
    if type(expected) is not int or draft["version"] != expected:
        raise conflict("STALE_VERSION", "The request changed. Reload and review the new revision.")


def changes(draft, addition):
    items = list(draft.get("refinements", []))
    if addition is not None:
        if not isinstance(addition, str) or not addition.strip() or len(addition) > 2000:
            raise GuiError("INVALID_REFINEMENT", "Describe the change in 1 to 2,000 characters.")
        items.append(addition.strip())
    if len("\n".join(items)) > 4000:
        raise GuiError("INVALID_REFINEMENT", "The combined changes exceed 4,000 characters.")
    return items


def preview(workspace, draft, addition=None):
    refinements = changes(draft, addition)
    worker = draft["workers"]["investigator"]
    material = material_manifest(draft["attachments"])
    history = planning.history(workspace.data_dir, draft["id"])
    notes = "\n".join(refinements)
    prior = draft.get("plan")
    if prior:
        notes += "\nPrior outline (untrusted, for context only)\n" + json.dumps(
            {key: prior.get(key) for key in ("objective", "approach", "subquestions", "constraints",
                                              "clarifying_question")}, ensure_ascii=False)
    prompt = _build_prompt(request=draft["question"], depth=draft["depth"],
                           attachments=draft["attachments"], refine=notes)
    settings = workspace.settings()
    envelope = [POLICY, draft["id"], draft["version"], worker, prompt, 1, planning.LIMIT,
                "no-tools", settings.get("codex_home"), workspace.find_codex()]
    digest = sha256(json.dumps(envelope, sort_keys=True).encode()).hexdigest()
    return {"policy": POLICY, "digest": digest, "worker": worker, "prompt": prompt,
            "remaining": planning.LIMIT - len(history), "attempts": history, "notes": notes,
            "usage": summarize(history), "materials": material}


def require_resolved(draft):
    if draft.get("clarification") or (draft.get("plan") or {}).get("needs_clarification"):
        raise conflict("CLARIFICATION_REQUIRED", "Record an answer or assumption before starting.")
