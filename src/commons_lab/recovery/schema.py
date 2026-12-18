"""Portable data, never executable instructions or an external grant."""
from __future__ import annotations

from hashlib import sha256
import json
import re

from commons_lab import strict_json

VERSION = "commons-recovery/1"
ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,95}")
PIN = re.compile(r"[0-9a-f]{64}")
UNITS = ("search", "check")
KINDS = {
    "start": "objective scope target search check historical",
    "artifact": "scope source lineage method parent content sha256 verified authorized origin_ticket",
    "claim": "scope statement units assumptions value support rebuttal universal citations",
    "opportunity": ("scope question rival test prediction falsifier consequence reason needs "
                    "blockers cost priority expires authorized"),
    "decision": ("basis available eligible selected deferred cutoff remaining rule tie_seed "
                 "slate_sha256 trigger"),
    "reserve": "ticket option cost inputs",
    "settle": "ticket outcome spent result",
    "verification": ("ticket verdict method implementation data model answer_visible "
                     "subject_sha256 detail"),
    "change": "target effect replacement reason",
    "review": "subject change disposition reason",
    "pause": "reason",
    "resume": "reason",
}
EFFECTS = {"metadata", "withdraw", "challenge", "revoke"}
OUTCOMES = {"completed", "failed", "timeout", "inconclusive", "resource_limited", "unknown"}
VERDICTS = {"pass", "fail", "inconclusive"}
REASONS = {"incumbent", "capacity", "redundant", "out_of_scope", "inconclusive", "unapproved"}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def encode(value):
    """UTF-8 sorted compact JSON. Preserve original code points and exact integers."""
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
                      allow_nan=False).encode("utf-8")


def digest(value):
    return sha256(encode(value)).hexdigest()


def parse(raw):
    require(isinstance(raw, bytes) and len(raw) <= 16_777_216, "invalid record size")
    return strict_json.loads(raw.decode("utf-8"))


def valid_id(value):
    return isinstance(value, str) and bool(ID.fullmatch(value))


def _text(value):
    return isinstance(value, str) and 0 < len(value) <= 12_000 and bool(value.strip())


def _number(value):
    return type(value) is int and 0 <= value <= 2**31 - 1


def _ids(value):
    return (isinstance(value, list) and all(valid_id(item) for item in value)
            and len(value) == len(set(value)))


def amount(value):
    return isinstance(value, dict) and value.keys() == set(UNITS) and all(map(_number, value.values()))


def validate(row):
    """Closed shapes. Semantic checks (including ticket identity) belong to the fold."""
    require(isinstance(row, dict) and valid_id(row.get("id")), "invalid event identity")
    kind = row.get("kind")
    require(isinstance(kind, str) and kind in KINDS, "unknown event kind")
    fields = set(KINDS[kind].split())
    require(row.keys() == fields | {"kind", "id"}, "unexpected or missing event field")
    for name in fields:
        v = row[name]
        if name in {"cost", "spent", "remaining"}:
            ok = amount(v) or (name == "spent" and v is None)
        elif name in {"historical", "needs", "blockers", "citations", "inputs", "available",
                      "eligible", "basis"}:
            ok = _ids(v)
        elif name in {"support", "rebuttal"}:
            ok = isinstance(v, list) and all(group and _ids(group) for group in v)
        elif name in {"authorized", "verified", "universal"}:
            ok = type(v) is bool
        elif name == "answer_visible":
            ok = v is None or type(v) is bool
        elif name in {"sha256", "subject_sha256", "slate_sha256"}:
            ok = isinstance(v, str) and PIN.fullmatch(v)
        elif name in {"search", "check", "expires", "priority", "tie_seed", "cutoff"}:
            ok = _number(v)
        elif name in {"replacement", "parent", "selected", "origin_ticket"}:
            ok = v is None or valid_id(v)
        elif name == "target":
            ok = (_number(v) and v > 0) if kind == "start" else valid_id(v)
        elif name in {"subject", "scope", "change", "ticket", "option", "lineage"}:
            ok = valid_id(v)
        elif name == "value":
            ok = v is None or _number(v)
        elif name == "deferred":
            ok = isinstance(v, list) and all(
                isinstance(d, dict) and d.keys() == {"option", "reason", "blocked_by"}
                and valid_id(d["option"]) and _ids(d["blocked_by"])
                and isinstance(d["reason"], str) and d["reason"] in REASONS for d in v)
        elif name in {"model", "implementation", "data", "result"}:
            ok = v is None or _text(v)
        else:
            ok = _text(v)
        require(ok, f"invalid {kind}.{name}")
    if kind == "artifact":
        require(sha256(row["content"].encode()).hexdigest() == row["sha256"], "changed evidence")
    elif kind == "opportunity":
        require(sum(row["cost"].values()) > 0, "empty reservation")
    elif kind == "change":
        require(row["effect"] in EFFECTS, "unknown correction")
        require(row["replacement"] is None or row["effect"] == "withdraw", "ambiguous replacement")
    elif kind == "settle":
        require(row["outcome"] in OUTCOMES, "unknown attempt result")
        require((row["spent"] is None) == (row["outcome"] == "unknown"), "ambiguous expenditure")
        require(row["outcome"] != "completed" or row["result"] is not None, "result missing")
    elif kind == "verification":
        require(row["verdict"] in VERDICTS, "unknown verification verdict")
    elif kind == "review":
        require(row["disposition"] in {"retain", "hold", "reconsider", "decline"}, "unknown disposition")
    require(len(encode(row)) <= 131072, "event too large")


def envelope(program, actor, row, sequence, previous):
    require(valid_id(program) and valid_id(actor), "invalid program or actor")
    require(type(sequence) is int and sequence >= 1, "invalid sequence")
    require(isinstance(previous, str) and PIN.fullmatch(previous), "invalid parent digest")
    validate(row)
    return {"schema": VERSION, "program": program, "actor": actor, "sequence": sequence,
            "previous": previous, "payload_sha256": digest(row), "payload": row}


def unpack(events, expected):
    """Verify the entire chain against a separately retained terminal digest."""
    previous, program, records, seen = "0" * 64, None, [], set()
    require(isinstance(events, list) and events, "missing history")
    for seq, event in enumerate(events, 1):
        require(isinstance(event, dict), "invalid history")
        if seq == 1:
            program = event.get("program")
        item = envelope(program, event.get("actor"), event.get("payload"), seq, previous)
        require(encode(event) == encode(item), "history or version mismatch")
        row = item["payload"]
        require(row["id"] not in seen, "duplicate event")
        seen.add(row["id"])
        records.append(row)
        previous = digest(item)
    require(previous == expected, "terminal digest mismatch")
    return records
