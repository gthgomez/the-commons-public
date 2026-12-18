"""Frozen, closed-answer content scoring for the offline laboratory.

Only the packet is worker-visible. The separately held key must come from
trusted adjudication. Exact registered spans test agreement with that key.
No substring or natural language entailment heuristic awards credit.
"""

from __future__ import annotations

from decimal import Decimal
from fractions import Fraction
import hashlib
import json
import re

PARSER = "commons-response/2"
RESULT = "commons-content-result/2"
UNKNOWN = ("insufficient-evidence", "unresolved")
STATES = ("supported", "contradicted", *UNKNOWN)


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def digest(value):
    return hashlib.sha256(encode(value)).hexdigest()


def _require(condition, reason):
    if not condition:
        raise ValueError(reason)


def _unique(items):
    value = dict(items)
    _require(len(items) == len(value), "duplicate key")
    return value


def _safe_float(token):
    value = float(token)
    _require(Decimal(token) == Decimal(str(value)), "loss of decimal precision")
    return value


def load_json(data):
    try:
        value = json.loads(data.decode("utf-8"), object_pairs_hook=_unique, parse_float=_safe_float)
        encode(value)  # Reject NaN, Infinity and overflow anywhere in the document.
        return value
    except (RecursionError, ValueError, ArithmeticError) as exc:
        raise ValueError("invalid JSON") from exc


def _fields(obj, names):
    _require(isinstance(obj, dict) and set(obj) == set(names.split()), "unexpected fields")


def _text(value, limit=4096):
    return isinstance(value, str) and 0 < len(value) <= limit and bool(value.strip()) and not any(
        0xD800 <= ord(c) <= 0xDFFF for c in value)


def _id(value):
    return isinstance(value, str) and re.fullmatch(r"[a-z0-9-]{1,64}", value)


def _number(value):
    return type(value) in (int, float) and abs(value) <= 10**12


def _spans(items):
    _require(isinstance(items, list) and len(items) <= 64, "invalid citations")
    for span in items:
        _require(isinstance(span, list) and len(span) == 3 and _id(span[0])
                 and type(span[1]) is int and type(span[2]) is int
                 and 0 <= span[1] < span[2] <= 1_048_576, "invalid span")
    result = set(map(tuple, items))
    _require(len(result) == len(items), "duplicate citation")
    return result


def _typed(value, kind):
    return ((kind == "number" and _number(value))
            or (kind == "polarity" and type(value) is bool)
            or (kind == "category" and _text(value)))


def validate(packet, key):
    """Validate the grading instrument before an invalid answer can mask a bad key."""
    _fields(packet, "schema question targets sources")
    _fields(key, "schema packet_sha256 targets")
    _require(packet["schema"] == "commons-question/2" and _text(packet["question"])
             and key["schema"] == "commons-key/2" and key["packet_sha256"] == digest(packet),
             "packet/key mismatch")
    sources, targets = packet["sources"], packet["targets"]
    _require(isinstance(sources, dict) and 1 <= len(sources) <= 64
             and all(_id(k) and _text(s, 1_048_576) for k, s in sources.items()),
             "invalid sources")
    _require(isinstance(targets, dict) and 1 <= len(targets) <= 64
             and isinstance(key["targets"], dict) and targets.keys() == key["targets"].keys(),
             "incomplete targets")
    for name, target in targets.items():
        _fields(target, "proposition scope kind unit")
        kind = target["kind"]
        _require(_id(name) and _text(target["proposition"]) and _text(target["scope"])
                 and kind in ("polarity", "number", "category")
                 and (_text(target["unit"], 100) if kind == "number" else target["unit"] is None),
                 "invalid proposition")
        item = key["targets"][name]
        _fields(item, "value tolerance status spans severe missing")
        status, value, tolerance = item["status"], item["value"], item["tolerance"]
        _require(type(item["severe"]) is bool and status in STATES and _number(tolerance)
                 and 0 <= tolerance <= (1 if kind == "number" else 0), "invalid grading rule")
        if status in UNKNOWN:
            _require(value is None and _text(item["missing"]), "unexplained uncertainty")
        else:
            _require(_typed(value, kind) and item["missing"] is None, "invalid answer type")
            if kind == "polarity":
                _require(value == (status == "supported"), "inconsistent reference polarity")
        spans = _spans(item["spans"])
        _require(spans and all(source in sources and end <= len(sources[source])
                               and sources[source][start:end].strip()
                               for source, start, end in spans), "reference span out of bounds")


def parse(packet, raw, *, critique=False):
    """One strict parser for all arms, one bounded UTF-8 object per transport."""
    _require(isinstance(raw, bytes) and 0 < len(raw) <= 131072, "invalid response size")
    obj = load_json(raw)
    _fields(obj, "schema packet_sha256 critique claims")
    _require(obj["schema"] == PARSER and obj["packet_sha256"] == digest(packet), "wrong packet")
    if critique:
        _require(_text(obj["critique"]) and obj["claims"] == [], "expected separate critique")
        return obj
    claims = obj["claims"]
    _require(obj["critique"] is None and isinstance(claims, list) and len(claims) <= 64,
             "invalid claim table")
    seen = set()
    for row in claims:
        _fields(row, "id scope value unit status spans missing confidence")
        _require(_id(row["id"]) and row["id"] not in seen and _text(row["scope"])
                 and (row["unit"] is None or _text(row["unit"], 100))
                 and (row["missing"] is None or _text(row["missing"]))
                 and row["status"] in STATES, "invalid claim")
        seen.add(row["id"])
        value, probability = row["value"], row["confidence"]
        _require(value is None or _number(value) or type(value) is bool or _text(value),
                 "invalid content type")
        _require(probability is None or (_number(probability) and 0 <= probability <= 1),
                 "invalid confidence")
        _spans(row["spans"])
    return obj


def _matches(value, reference, kind):
    if reference["status"] in UNKNOWN:
        return value is None
    if not _typed(value, kind):
        return False
    if kind == "number":
        # Finite shortest decimals are exact rationals. Even a 28-digit
        # Decimal context can round 1 + 1e-30 back inside tolerance.
        return abs(Fraction(str(value)) - Fraction(str(reference["value"]))) <= Fraction(
            str(reference["tolerance"]))
    return value == reference["value"]


def score(packet, key, raw):
    """Grade an attempt without dropping transport failures from the denominator."""
    validate(packet, key)
    result = {
        "schema": RESULT, "parser": PARSER, "packet_sha256": digest(packet),
        "key_sha256": digest(key), "response_sha256": hashlib.sha256(raw).hexdigest(),
        "success": False, "transport_valid": False, "severe_failure": None,
    }
    try:
        claims = parse(packet, raw)["claims"]
    except ValueError as exc:
        return {**result, "error": str(exc)}
    targets = packet["targets"]
    submitted = {row["id"] for row in claims}
    omitted = sorted(targets.keys() - submitted)
    volunteered = sorted(submitted - targets.keys())
    rows = []
    cited = entailed = 0
    for claim in claims:
        name = claim["id"]
        spans = _spans(claim["spans"])
        cited += len(spans)
        if name not in targets:
            rows.append({"id": name, "content": False, "supported": False,
                         "severe": None, "unregistered": True})
            continue
        target, expected = targets[name], key["targets"][name]
        matches = _matches(claim["value"], expected, target["kind"])
        scoped = claim["unit"] == target["unit"] and claim["scope"] == target["scope"]
        disposition = claim["status"] == expected["status"]
        content = matches and scoped and disposition and claim["missing"] == expected["missing"]
        required = _spans(expected["spans"])
        if content:
            entailed += len(required & spans)
        p = claim["confidence"]
        rows.append({
            "id": name, "content": content, "value_correct": matches, "scope_and_unit": scoped,
            "disposition": disposition, "supported": content and spans == required,
            "missing_spans": sorted(required - spans), "unexpected_spans": sorted(spans - required),
            "severe": expected["severe"] and not content and (
                claim["status"] not in UNKNOWN or claim["value"] is not None),
            "confidence": p, "brier": None if p is None else (p - int(content)) ** 2,
        })
    verified = sum(r["supported"] for r in rows)
    correct = sum(r["content"] for r in rows)
    severe = any(r["severe"] for r in rows)
    return {
        **result, "transport_valid": True, "rows": rows, "omitted": omitted,
        "volunteered": volunteered, "needs_adjudication": bool(volunteered),
        "submitted_count": len(rows), "target_count": len(targets),
        "unsupported_claims": [r["id"] for r in rows if not r["supported"]],
        "evidence_basis": "agreement with adjudicated Unicode code-point spans",
        "content_precision": correct / len(rows) if rows else None,
        "content_recall": correct / len(targets), "citation_coverage": verified / len(targets),
        "citation_entailment": entailed / cited if cited else None,
        "severe_failure": None if (volunteered or omitted) and not severe else severe,
        "success": not (omitted or volunteered) and verified == len(targets),
    }
