"""Deterministic, provider-grounded model selection for the graphical workspace.

The catalogue comes from the configured Codex account. Selection only ever
chooses an advertised model/effort pair; it never invents availability and
never introduces a provider fallback.
"""

from __future__ import annotations

MAX_MODELS = 100


def catalog_models(options: list[dict]) -> list[dict]:
    """Copy only the fields the interface may display."""
    clean = []
    seen = set()
    for entry in options[:MAX_MODELS]:
        if not isinstance(entry, dict):
            continue
        model = entry.get("id")
        if not isinstance(model, str) or not model or model in seen:
            continue
        efforts = []
        for value in entry.get("efforts") or []:
            if isinstance(value, str) and value and value != "ultra" and value not in efforts:
                efforts.append(value)
        if not efforts:
            continue
        seen.add(model)
        clean.append({
            "id": model,
            "display_name": str(entry.get("display_name") or model)[:120],
            "description": str(entry.get("description") or "")[:400],
            "efforts": efforts,
            "default_effort": entry.get("default_effort") if entry.get("default_effort") in efforts else efforts[0],
            "input_modalities": [value for value in entry.get("input_modalities") or []
                                 if isinstance(value, str)][:8],
            "is_default": entry.get("is_default") is True,
        })
    return clean


def choose_model(models: list[dict], requested: str | None = None,
                 requested_effort: str | None = None) -> dict:
    """Automatic means provider default or first offered. Pins never drift."""
    if not models:
        raise ValueError("No advertised models are available.")
    if requested is None:
        entry = next((m for m in models if m["is_default"]), models[0])
        reason = "provider-default" if entry["is_default"] else "first-advertised"
    else:
        entry = next((m for m in models if m["id"] == requested), None)
        if entry is None:
            raise ValueError("The selected model is unavailable. Review provider settings.")
        reason = "requested"
    effort = entry["default_effort"] if requested_effort is None else requested_effort
    if effort not in entry["efforts"]:
        raise ValueError("The selected effort is unavailable. Review provider settings.")
    return {"model": entry["id"], "effort": effort, "reason": reason,
            "display_name": entry["display_name"]}
