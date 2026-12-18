"""Rebuildable usage totals. A reservation limits turns, never dollars."""
from __future__ import annotations

from collections import defaultdict
from math import isfinite

_FIELDS = {
    "input_tokens": ("input_tokens", "prompt_tokens"),
    "output_tokens": ("output_tokens", "completion_tokens"),
    "reasoning_tokens": ("reasoning_tokens",),
    "tool_calls": ("tool_calls",),
    "cost": ("cost", "cost_usd", "reported_cost_usd"),
}


def meter(raw):
    """Retain only bounded numbers from supported provider fields."""
    if not isinstance(raw, dict):
        return None
    result = {}
    for field, aliases in _FIELDS.items():
        value = next((raw[key] for key in aliases if key in raw), None)
        if type(value) is int and 0 <= value < 2**63:
            result[field] = value
        elif field == "cost" and type(value) is float and isfinite(value) and value >= 0:
            result[field] = value
    return result or None


def _totals(rows):
    usages = [meter(row.get("usage")) or {} for row in rows]
    missing = {k: sum(k not in usage for usage in usages) for k in _FIELDS}
    known = {k: sum(usage.get(k, 0) for usage in usages) for k in _FIELDS}
    if not isfinite(known["cost"]):
        raise ValueError("reported cost exceeds the supported range")
    return {
        "attempts": len(rows),
        "charges": sum(row["charge"] for row in rows),
        "unresolved": sum(row.get("outcome") in {"started", "start_fenced", "running", "unknown"}
                          for row in rows),
        "missing_usage": sum("input_tokens" not in u or "output_tokens" not in u for u in usages),
        "missing": missing,
        "known": {k: v if missing[k] < len(rows) else None for k, v in known.items()},
        **{k: v if not missing[k] else None for k, v in known.items()},
    }


def summarize(attempts):
    """Group durable actions once each. Preserve missing and zero independently."""
    groups = defaultdict(list)
    seen = set()
    rows = list(attempts)
    for row in rows:
        if type(row["charge"]) is not int or row["charge"] not in (0, 1):
            raise ValueError("an action consumes zero or one reservation")
        key = row.get("action_id")
        if key is not None:
            if key in seen:
                raise ValueError("duplicate attempt in usage totals")
            seen.add(key)
        groups[row["stage"]].append(row)
    return {"total": _totals(rows), "stages": {k: _totals(v) for k, v in groups.items()}}
