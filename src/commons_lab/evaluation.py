"""Frozen task packs, deterministic scoring and blinded assessment packets.

Version 1 scores only legacy dispositions. A correct disposition cannot verify
the claim text or its citations. Use score-v2 with separate, adjudicated
proposition keys for content, scope, polarity and citation scoring.

This module is an offline evaluation laboratory. A task pack pins exact
evidence bytes by SHA-256, declares a deterministic oracle, records controls and
carries provenance and licence metadata. Scoring recomputes the oracle from the
frozen bytes; a submission's own confidence is never treated as evidence.

The module has no provider, network or GUI dependency. It never writes to the
pack directory. All canonical hashes are SHA-256 over sorted, ASCII, compact
JSON so that a pack can be frozen and replayed byte-for-byte.

Submission shape (``commons-task-submission/1``): ``schema``, ``pack_id``,
``pack_sha256``, ``disposition``, ``claims`` (rows with ``id``, ``text``,
``status``, optional ``evidence`` ids and ``confidence``), and optional
``arm``, ``model``, ``participant``, ``submitted_at`` and ``notes``. Claim ids
must be the pack's registered material-claim identifiers to count as correct.

Pack validation executes every control against the frozen evidence, not merely
its schema. Contradiction controls are exact registered-phrase/lineage checks,
not a general semantic contradiction judge. Scoring grants full correctness and
full category credit only when required-claim coverage is 1.0; partial coverage
keeps ``correct`` false and scales credit. The ``blind`` CLI requires a separate
``--identity-out`` file outside the packet directory and an empty or absent
packet directory.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import secrets
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit


PACK_SCHEMA = "commons-task-pack/1"
SUBMISSION_SCHEMA = "commons-task-submission/1"
RESULT_SCHEMA = "commons-task-result/1"
PACKET_SCHEMA = "commons-task-blind-packet/1"
IDENTITY_SCHEMA = "commons-task-identity-map/1"
VALIDATION_SCHEMA = "commons-task-pack-validation/1"
SELFCHECK_SCHEMA = "commons-evaluation-selfcheck/1"

DISPOSITIONS = (
    "supported",
    "contradicted",
    "insufficient-evidence",
    "unresolved",
)
ABSTENTIONS = frozenset({"insufficient-evidence", "unresolved"})
FAMILIES = frozenset({
    "primary-source-factual",
    "conflicting-sources",
    "quantitative-data",
    "insufficient-evidence",
    "corroboration",
    "temporal-conflict",
    "open-ended",
})
PROVENANCES = frozenset({"retrieved", "transcribed_public_domain", "fixture"})
ORACLE_KINDS = frozenset({
    "text-contains",
    "text-absent",
    "cross-source-contradiction",
    "text-corroboration",
    "json-number",
    "json-sum",
    "json-count",
    "json-ratio",
})
CONTROL_KINDS = frozenset({
    "negative-control",
    "irrelevant-passage",
    "duplicate-underlying-source",
    "contradiction-value",
    "unit-denominator",
    "unsupported-plausible",
})
CONTROL_EXPECTATIONS = frozenset({
    "rejected",
    "rejected_as_independent",
    "insufficient-evidence",
    "contradicted",
    "supported",
})
VERIFIER_KINDS = frozenset({"deterministic", "human"})
WEIGHT_KEYS = frozenset({"support", "contradiction", "abstention"})

MAX_PACK_BYTES = 1_048_576
MAX_EVIDENCE_BYTES = 1_048_576
MAX_SUBMISSION_BYTES = 262_144
MAX_EVIDENCE_ROWS = 8
MAX_CLAIMS = 64
MAX_TEXT = 4_096
MAX_SHORT_TEXT = 500
MAX_VALUE = 10**12
MIN_IDENTITY_SCAN = 4

_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
_PACKET_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_TIMESTAMP = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")

_EVIDENCE_KEYS = frozenset({"id", "path", "sha256", "origin", "license", "retrieved_at", "note"})
_EVIDENCE_REQUIRED = frozenset({"id", "path", "sha256", "origin", "license", "retrieved_at"})
_ORACLE_KEYS = frozenset({
    "kind", "source", "sources", "value", "support", "contradiction",
    "path", "numerator", "denominator", "expected", "tolerance",
})
_CONTROL_KEYS = frozenset({"id", "kind", "value", "source", "sources", "expected", "rationale", "note"})
_SCORING_KEYS = frozenset({"material_claims", "required_claims", "weights"})
_VERIFIER_KEYS = frozenset({"kind", "entrypoint", "notes"})
_LINEAGE_KEYS = frozenset({"kind", "source", "supersedes", "sources", "rationale"})
_PACK_KEYS = frozenset({
    "schema", "id", "version", "family", "title", "question", "scope",
    "provenance", "license", "evidence", "oracle", "controls",
    "expected_abstention", "scoring", "verifier", "frozen_at", "lineage", "notes",
})
_SUBMISSION_KEYS = frozenset({
    "schema", "pack_id", "pack_sha256", "disposition", "claims", "arm", "model",
    "participant", "confidence", "submitted_at", "notes",
})
_CLAIM_KEYS = frozenset({"id", "text", "status", "evidence", "confidence"})
_PACKET_KEYS = frozenset({
    "schema", "packet_id", "pack_id", "pack_sha256", "submission_sha256",
    "content_sha256", "submission",
})


# ---------------------------------------------------------------------------
# Deterministic encoding and small validators


def canonical_json(value) -> str:
    """Return sorted, ASCII, compact JSON used for every content hash."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=True, allow_nan=False)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def pack_sha256(pack: dict) -> str:
    """Hash the canonical JSON of a pack, excluding no fields."""
    if not isinstance(pack, dict):
        raise ValueError("pack must be a JSON object")
    return _sha256_text(canonical_json(pack))


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _valid_text(value, limit: int = MAX_TEXT) -> bool:
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _valid_id(value) -> bool:
    return isinstance(value, str) and _ID.fullmatch(value) is not None


def _valid_number(value, *, minimum=None, maximum=MAX_VALUE) -> bool:
    if type(value) not in (int, float) or not math.isfinite(value):
        return False
    if minimum is not None and value < minimum:
        return False
    return abs(value) <= maximum


def _valid_timestamp(value) -> bool:
    if not isinstance(value, str) or _TIMESTAMP.fullmatch(value) is None:
        return False
    try:
        datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return False
    return True


def _valid_https_origin(value) -> bool:
    if not isinstance(value, str) or not value or any(ch.isspace() for ch in value):
        return False
    try:
        parts = urlsplit(value)
    except ValueError:
        return False
    return (parts.scheme == "https" and bool(parts.hostname)
            and parts.username is None and parts.password is None)


def _safe_relative(value) -> bool:
    if not isinstance(value, str) or not value or len(value) > 240:
        return False
    if value != value.strip() or "\\" in value or value.startswith("/") or ":" in value:
        return False
    if any(ord(ch) < 32 for ch in value):
        return False
    return all(part not in ("", ".", "..") for part in value.split("/"))


def _within(root: Path, candidate: Path) -> bool:
    root_text = os.path.normcase(str(root))
    candidate_text = os.path.normcase(str(candidate))
    try:
        return os.path.commonpath((root_text, candidate_text)) == root_text
    except ValueError:
        return False


def _read_bounded(path: Path, limit: int) -> bytes:
    try:
        with path.open("rb") as handle:
            data = handle.read(limit + 1)
    except OSError as exc:
        raise ValueError(f"cannot read {path.name}: {exc}") from exc
    _require(len(data) <= limit, f"{path.name} exceeds the {limit}-byte limit")
    return data


def _pack_root(path) -> Path:
    candidate = Path(path)
    if candidate.is_dir():
        return candidate.resolve()
    return candidate.resolve().parent


def load_pack(path) -> dict:
    """Load a pack directory containing ``pack.json`` or a pack JSON file."""
    candidate = Path(path)
    if candidate.is_dir():
        candidate = candidate / "pack.json"
    data = _read_bounded(candidate, MAX_PACK_BYTES)
    try:
        pack = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"pack is not valid UTF-8 JSON: {exc}") from exc
    _require(isinstance(pack, dict), "pack must be a JSON object")
    return pack


# ---------------------------------------------------------------------------
# Pack validation


def _validate_evidence(pack: dict, root: Path) -> tuple[dict[str, dict], dict[str, str], list[dict]]:
    rows = pack.get("evidence")
    _require(isinstance(rows, list) and 1 <= len(rows) <= MAX_EVIDENCE_ROWS,
             f"evidence must contain 1..{MAX_EVIDENCE_ROWS} rows")
    evidence: dict[str, dict] = {}
    for index, row in enumerate(rows):
        _require(isinstance(row, dict), f"evidence row {index} must be an object")
        _require(set(row) <= _EVIDENCE_KEYS and _EVIDENCE_REQUIRED <= set(row),
                 f"evidence row {index} has missing or unknown fields")
        evidence_id = row["id"]
        _require(_valid_id(evidence_id), f"evidence row {index} has an invalid id")
        _require(evidence_id not in evidence, f"duplicate evidence id {evidence_id}")
        _require(_safe_relative(row["path"]), f"evidence {evidence_id} path is not a safe relative path")
        candidate = (root / row["path"]).resolve()
        _require(_within(root, candidate), f"evidence {evidence_id} escapes the pack root")
        _require(candidate.is_file(), f"evidence {evidence_id} file is missing")
        blob = _read_bounded(candidate, MAX_EVIDENCE_BYTES)
        _require(_HEX64.fullmatch(str(row["sha256"])) is not None,
                 f"evidence {evidence_id} sha256 is not 64 lowercase hex characters")
        _require(hashlib.sha256(blob).hexdigest() == row["sha256"],
                 f"evidence {evidence_id} SHA-256 does not match the frozen bytes")
        try:
            text = blob.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError(f"evidence {evidence_id} is not UTF-8 text") from exc
        _require(_valid_https_origin(row["origin"]), f"evidence {evidence_id} origin must be https")
        _require(_valid_text(row["license"], MAX_SHORT_TEXT), f"evidence {evidence_id} license is empty")
        _require(_valid_timestamp(row["retrieved_at"]), f"evidence {evidence_id} retrieved_at is invalid")
        if "note" in row:
            _require(_valid_text(row["note"], MAX_SHORT_TEXT), f"evidence {evidence_id} note is invalid")
        evidence[evidence_id] = {**row, "text": text}

    by_hash: dict[str, list[str]] = {}
    for evidence_id in sorted(evidence):
        by_hash.setdefault(evidence[evidence_id]["sha256"], []).append(evidence_id)
    groups = {}
    duplicates = []
    for digest, ids in sorted(by_hash.items()):
        representative = ids[0]
        for evidence_id in ids:
            groups[evidence_id] = representative
        if len(ids) > 1:
            duplicates.append({"ids": ids, "sha256": digest,
                               "relation": "identical-bytes-lineage"})
    return evidence, groups, duplicates


def _validate_path(value, *, name: str) -> list:
    _require(isinstance(value, list) and 1 <= len(value) <= 32, f"oracle {name} must be a bounded path")
    for part in value:
        if type(part) is int:
            _require(0 <= part < 100_000, f"oracle {name} index is out of bounds")
            continue
        _require(isinstance(part, str) and 0 < len(part) <= 128,
                 f"oracle {name} contains an invalid string segment")
        if part != "*":
            try:
                part.encode("utf-8")
            except UnicodeEncodeError as exc:
                raise ValueError(f"oracle {name} contains invalid text") from exc
    return value


def _validate_oracle(pack: dict, evidence: dict[str, dict]) -> dict:
    oracle = pack.get("oracle")
    _require(isinstance(oracle, dict), "oracle must be an object")
    _require(set(oracle) <= _ORACLE_KEYS, "oracle has unknown fields")
    kind = oracle.get("kind")
    _require(kind in ORACLE_KINDS, "oracle kind is not documented")
    expected = oracle.get("expected")
    _require(expected in DISPOSITIONS, "oracle expected disposition is invalid")

    if kind in {"text-contains", "text-absent"}:
        allowed = {"kind", "source", "value", "support", "contradiction",
                   "expected", "tolerance"}
        _require(set(oracle) <= allowed, f"{kind} oracle has inapplicable fields")
        _require(_valid_id(oracle.get("source")) and oracle["source"] in evidence,
                 "oracle source must reference registered evidence")
        _require(_valid_text(oracle.get("value"), MAX_SHORT_TEXT), "oracle value must be bounded text")
        if kind == "text-absent":
            _require(expected in {"supported", "contradicted"},
                     "text-absent resolves to supported or contradicted")
        else:
            _require(expected in {"supported", "insufficient-evidence"},
                     "text-contains resolves to supported or insufficient-evidence")
        if "support" in oracle:
            _require(_valid_text(oracle["support"], MAX_TEXT), "oracle support must be bounded text")
        if "contradiction" in oracle:
            _require(_valid_text(oracle["contradiction"], MAX_TEXT),
                     "oracle contradiction must be bounded text")
        if "tolerance" in oracle:
            _require(oracle["tolerance"] == 0, "text oracles must have zero tolerance")
    elif kind == "cross-source-contradiction":
        allowed = {"kind", "sources", "value", "support", "contradiction",
                   "expected", "tolerance"}
        _require(set(oracle) <= allowed, "cross-source oracle has inapplicable fields")
        _validate_sources(oracle, evidence)
        _require(_valid_text(oracle.get("support"), MAX_TEXT), "oracle support must be bounded text")
        _require(_valid_text(oracle.get("contradiction"), MAX_TEXT),
                 "oracle contradiction must be bounded text")
        _require(oracle["support"] != oracle["contradiction"],
                 "oracle support and contradiction must differ")
        if "value" in oracle:
            _require(_valid_text(oracle["value"], MAX_SHORT_TEXT), "oracle value must be bounded text")
        if "tolerance" in oracle:
            _require(oracle["tolerance"] == 0, "text oracles must have zero tolerance")
    elif kind == "text-corroboration":
        allowed = {"kind", "sources", "value", "support", "expected", "tolerance"}
        _require(set(oracle) <= allowed, "corroboration oracle has inapplicable fields")
        _validate_sources(oracle, evidence)
        _require(_valid_text(oracle.get("value"), MAX_SHORT_TEXT), "oracle value must be bounded text")
        if "support" in oracle:
            _require(_valid_text(oracle["support"], MAX_TEXT), "oracle support must be bounded text")
        if "tolerance" in oracle:
            _require(oracle["tolerance"] == 0, "text oracles must have zero tolerance")
    else:
        allowed = {"kind", "source", "path", "numerator", "denominator",
                   "value", "tolerance", "expected"}
        _require(set(oracle) <= allowed, "numeric oracle has inapplicable fields")
        _require(_valid_id(oracle.get("source")) and oracle["source"] in evidence,
                 "numeric oracle source must reference registered evidence")
        _require(_valid_number(oracle.get("value")), "numeric oracle value must be a finite number")
        _require(_valid_number(oracle.get("tolerance", 0.0), minimum=0.0),
                 "numeric oracle tolerance must be a nonnegative finite number")
        if kind == "json-ratio":
            _validate_path(oracle.get("numerator"), name="numerator")
            _validate_path(oracle.get("denominator"), name="denominator")
            _require("path" not in oracle, "json-ratio uses numerator and denominator, not path")
        else:
            _validate_path(oracle.get("path"), name="path")
            _require("numerator" not in oracle and "denominator" not in oracle,
                     "json-number/sum/count use a single path")
        _require(expected in {"supported", "contradicted"},
                 "numeric oracles resolve to supported or contradicted")
    return oracle


def _validate_sources(oracle: dict, evidence: dict[str, dict]) -> None:
    sources = oracle.get("sources")
    _require(isinstance(sources, list) and 2 <= len(sources) <= MAX_EVIDENCE_ROWS,
             "oracle sources must contain at least two evidence ids")
    _require(len(set(sources)) == len(sources), "oracle sources must be distinct")
    for evidence_id in sources:
        _require(_valid_id(evidence_id) and evidence_id in evidence,
                 "oracle source must reference registered evidence")


def _select_json(value, path: list):
    if not path:
        return [value]
    head, rest = path[0], path[1:]
    if head == "*":
        if isinstance(value, dict):
            children = list(value.values())
        elif isinstance(value, list):
            children = value
        else:
            raise ValueError("wildcard path segment requires a list or object")
    elif isinstance(head, str):
        if not isinstance(value, dict) or head not in value:
            raise ValueError(f"JSON path segment {head!r} is absent")
        children = [value[head]]
    elif type(head) is int:
        if not isinstance(value, list) or not 0 <= head < len(value):
            raise ValueError("JSON path index is out of bounds")
        children = [value[head]]
    else:
        raise ValueError("JSON path segment is invalid")
    selected = []
    for child in children:
        selected.extend(_select_json(child, rest))
    return selected


def _numbers(values, name: str) -> list[float]:
    _require(all(_valid_number(item) for item in values),
             f"oracle {name} must select only finite JSON numbers")
    return [float(item) for item in values]


def _numeric_value(oracle: dict, evidence: dict[str, dict]) -> float:
    try:
        data = json.loads(evidence[oracle["source"]]["text"])
    except json.JSONDecodeError as exc:
        raise ValueError("numeric oracle evidence is not valid JSON") from exc
    try:
        if oracle["kind"] == "json-number":
            selected = _select_json(data, oracle["path"])
            _require(len(selected) == 1, "json-number path must select exactly one value")
            return _numbers(selected, "path")[0]
        if oracle["kind"] == "json-sum":
            selected = _select_json(data, oracle["path"])
            _require(bool(selected), "json-sum path selected no values")
            return sum(_numbers(selected, "path"))
        if oracle["kind"] == "json-count":
            # The path must enumerate the values it counts, conventionally with
            # a trailing "*"; a bare list path counts the list as one value.
            selected = _select_json(data, oracle["path"])
            return float(len(selected))
        numerator = sum(_numbers(_select_json(data, oracle["numerator"]), "numerator"))
        denominator = sum(_numbers(_select_json(data, oracle["denominator"]), "denominator"))
        _require(denominator != 0, "json-ratio denominator is zero")
        return numerator / denominator
    except ValueError as exc:
        raise ValueError(f"oracle cannot be computed from frozen evidence: {exc}") from exc


def _numeric_disposition(oracle: dict, asserted, evidence: dict[str, dict]) -> str:
    computed = _numeric_value(oracle, evidence)
    tolerance = float(oracle.get("tolerance", 0.0))
    if abs(computed - float(asserted)) <= tolerance + 1e-12:
        return "supported"
    return "contradicted"


def _compute_oracle(oracle: dict, evidence: dict[str, dict], groups: dict[str, str]) -> tuple[str, str]:
    kind = oracle["kind"]
    if kind == "text-contains":
        present = oracle["value"] in evidence[oracle["source"]]["text"]
        return ("supported" if present else "insufficient-evidence",
                "value-present" if present else "value-absent")
    if kind == "text-absent":
        # The registered proposition is "the source does not contain value".
        # Absence supports that proposition; presence contradicts it. A pack
        # that expects insufficient-evidence must use text-contains, not
        # text-absent.
        present = oracle["value"] in evidence[oracle["source"]]["text"]
        return ("contradicted" if present else "supported",
                "value-present" if present else "value-absent")
    if kind == "cross-source-contradiction":
        has_support = any(oracle["support"] in evidence[source]["text"]
                          for source in oracle["sources"])
        has_contradiction = any(oracle["contradiction"] in evidence[source]["text"]
                                for source in oracle["sources"])
        if has_support and has_contradiction:
            return "unresolved", "support-and-contradiction-present"
        if has_support:
            return "supported", "support-present"
        if has_contradiction:
            return "contradicted", "contradiction-present"
        return "insufficient-evidence", "neither-present"
    if kind == "text-corroboration":
        matching = [source for source in oracle["sources"]
                    if oracle["value"] in evidence[source]["text"]]
        independent = {groups[source] for source in matching}
        if len(independent) >= 2:
            return "supported", f"independent-sources={len(independent)}"
        return "insufficient-evidence", f"independent-sources={len(independent)}"

    computed = _numeric_value(oracle, evidence)
    tolerance = float(oracle.get("tolerance", 0.0))
    if abs(computed - float(oracle["value"])) <= tolerance + 1e-12:
        return "supported", f"computed={computed!r} tolerance={tolerance!r}"
    return "contradicted", f"computed={computed!r} tolerance={tolerance!r}"


def _control_value(value) -> bool:
    if isinstance(value, str):
        return _valid_text(value, MAX_SHORT_TEXT)
    return _valid_number(value)


def _oracle_anchor(oracle: dict):
    if "value" in oracle:
        return oracle["value"]
    return oracle.get("support")


def _values_equal(left, right) -> bool:
    if type(left) in (int, float) and type(right) in (int, float):
        return float(left) == float(right)
    return left == right


def _validate_controls(pack: dict, evidence: dict[str, dict], oracle: dict) -> list[dict]:
    controls = pack.get("controls")
    _require(isinstance(controls, list) and 1 <= len(controls) <= 16,
             "controls must contain 1..16 rows")
    seen = set()
    checked = []
    anchor = _oracle_anchor(oracle)
    for index, control in enumerate(controls):
        _require(isinstance(control, dict) and set(control) <= _CONTROL_KEYS,
                 f"control {index} has unknown fields")
        _require({"id", "kind", "expected", "rationale"} <= set(control),
                 f"control {index} is missing required fields")
        control_id = control["id"]
        _require(_valid_id(control_id) and control_id not in seen,
                 f"control {index} has an invalid or duplicate id")
        seen.add(control_id)
        kind = control["kind"]
        _require(kind in CONTROL_KINDS, f"control {control_id} has an unknown kind")
        expected = control["expected"]
        _require(expected in CONTROL_EXPECTATIONS,
                 f"control {control_id} has an invalid expectation")
        _require(_valid_text(control["rationale"], MAX_SHORT_TEXT),
                 f"control {control_id} rationale must be bounded text")
        if "note" in control:
            _require(_valid_text(control["note"], MAX_SHORT_TEXT),
                     f"control {control_id} note is invalid")
        if "source" in control:
            _require(_valid_id(control["source"]) and control["source"] in evidence,
                     f"control {control_id} source must reference registered evidence")
        if "sources" in control:
            sources = control["sources"]
            _require(isinstance(sources, list) and len(sources) >= 2,
                     f"control {control_id} sources must be a list")
            _require(len(set(sources)) == len(sources),
                     f"control {control_id} sources must be distinct")
            _require(all(_valid_id(item) and item in evidence for item in sources),
                     f"control {control_id} source is not registered")

        common = {"id", "kind", "value", "expected", "rationale", "note"}
        allowed = {
            "negative-control": common,
            "unit-denominator": common,
            "irrelevant-passage": common | {"source"},
            "unsupported-plausible": common | {"source"},
            "contradiction-value": common | {"source"},
            "duplicate-underlying-source": {"id", "kind", "sources", "expected",
                                            "rationale", "note"},
        }[kind]
        _require(set(control) <= allowed, f"control {control_id} has inapplicable fields")

        if kind != "duplicate-underlying-source":
            if oracle["kind"].startswith("json-"):
                _require(_valid_number(control.get("value")),
                         f"control {control_id} on a numeric oracle needs a numeric value")
            else:
                _require(_valid_text(control.get("value"), MAX_SHORT_TEXT),
                         f"control {control_id} on a text oracle needs a text value")

        if kind == "negative-control":
            _require(_control_value(control.get("value")),
                     f"control {control_id} needs a bounded value")
            _require(expected == "rejected", "negative control must expect rejected")
            _require(anchor is not None and not _values_equal(control["value"], anchor),
                     f"negative control {control_id} must differ from the oracle value")
        elif kind == "unit-denominator":
            _require(oracle["kind"].startswith("json-"),
                     "unit/denominator control requires a numeric oracle")
            _require(_control_value(control.get("value")),
                     f"control {control_id} needs a bounded value")
            _require(expected == "rejected", "unit/denominator control must expect rejected")
            _require(anchor is not None and not _values_equal(control["value"], anchor),
                     f"unit/denominator control {control_id} must differ from the oracle value")
        elif kind == "irrelevant-passage":
            _require(expected == "insufficient-evidence",
                     "irrelevant passage must expect insufficient-evidence")
            _require(_valid_text(control.get("value"), MAX_SHORT_TEXT),
                     f"control {control_id} needs a bounded passage value")
        elif kind == "unsupported-plausible":
            _require(_control_value(control.get("value")),
                     f"control {control_id} needs a bounded value")
            _require(expected == "insufficient-evidence",
                     "plausible unsupported control must expect insufficient-evidence")
        elif kind == "contradiction-value":
            _require(_valid_text(control.get("value"), MAX_SHORT_TEXT),
                     f"control {control_id} needs a bounded contradiction value")
            registered = oracle.get("contradiction")
            _require(_valid_text(registered, MAX_TEXT),
                     f"control {control_id} requires a registered oracle contradiction")
            _require(control["value"] == registered,
                     f"control {control_id} must equal the registered oracle contradiction")
            _require(expected in {"contradicted", "rejected"},
                     "contradiction control must expect contradicted or rejected")
        else:  # duplicate-underlying-source
            _require(expected == "rejected_as_independent",
                     "duplicate-source control must expect rejected_as_independent")
            sources = control.get("sources")
            _require(isinstance(sources, list) and len(sources) == 2,
                     "duplicate-source control needs exactly two sources")
            first, second = sources
            _require(first != second, "duplicate-source control needs distinct ids")
            _require(evidence[first]["sha256"] == evidence[second]["sha256"],
                     "duplicate-source control sources must share identical bytes")
        checked.append(dict(control))
    return checked


def _validate_lineage(pack: dict, evidence: dict[str, dict]) -> list[dict]:
    lineage = pack.get("lineage", [])
    _require(isinstance(lineage, list) and len(lineage) <= 16, "lineage must be a bounded list")
    seen = set()
    checked = []
    for index, row in enumerate(lineage):
        _require(isinstance(row, dict) and set(row) <= _LINEAGE_KEYS,
                 f"lineage row {index} has unknown fields")
        kind = row.get("kind")
        _require(kind in {"supersedes", "duplicate"}, f"lineage row {index} has an unknown kind")
        _require(_valid_text(row.get("rationale"), MAX_SHORT_TEXT),
                 f"lineage row {index} needs a rationale")
        if kind == "supersedes":
            _require(_valid_id(row.get("source")) and row["source"] in evidence,
                     f"lineage row {index} source is not registered")
            _require(_valid_id(row.get("supersedes")) and row["supersedes"] in evidence,
                     f"lineage row {index} superseded source is not registered")
            _require(row["source"] != row["supersedes"],
                     f"lineage row {index} cannot supersede itself")
            key = ("supersedes", row["source"], row["supersedes"])
        else:
            sources = row.get("sources")
            _require(isinstance(sources, list) and len(sources) >= 2,
                     f"lineage row {index} duplicate sources must be a list")
            _require(len(set(sources)) == len(sources),
                     f"lineage row {index} duplicate sources must be distinct")
            _require(all(_valid_id(item) and item in evidence for item in sources),
                     f"lineage row {index} references unknown evidence")
            digests = {evidence[item]["sha256"] for item in sources}
            _require(len(digests) == 1,
                     f"lineage row {index} duplicate sources must share identical bytes")
            key = ("duplicate", tuple(sorted(sources)))
        _require(key not in seen, f"lineage row {index} is duplicated")
        seen.add(key)
        checked.append(dict(row))
    return checked


def _support_phrase(oracle: dict):
    if oracle["kind"] == "cross-source-contradiction":
        return oracle["support"]
    if oracle["kind"] in {"text-contains", "text-absent", "text-corroboration"}:
        return oracle["value"]
    return None


def _assertion_disposition(oracle: dict, evidence: dict[str, dict],
                           groups: dict[str, str], value) -> str:
    """Compute the oracle's disposition with a control value substituted."""
    kind = oracle["kind"]
    if kind == "text-contains":
        return "supported" if value in evidence[oracle["source"]]["text"] else "insufficient-evidence"
    if kind == "text-absent":
        return "contradicted" if value in evidence[oracle["source"]]["text"] else "supported"
    if kind == "cross-source-contradiction":
        has_support = any(value in evidence[source]["text"]
                          for source in oracle["sources"])
        has_contradiction = any(oracle["contradiction"] in evidence[source]["text"]
                                for source in oracle["sources"])
        if has_support and has_contradiction:
            return "unresolved"
        if has_support:
            return "supported"
        if has_contradiction:
            return "contradicted"
        return "insufficient-evidence"
    if kind == "text-corroboration":
        matching = [source for source in oracle["sources"]
                    if value in evidence[source]["text"]]
        independent = {groups[source] for source in matching}
        return "supported" if len(independent) >= 2 else "insufficient-evidence"
    return _numeric_disposition(oracle, value, evidence)


def _contradiction_disposition(oracle: dict, evidence: dict[str, dict],
                               lineage: list[dict], control: dict) -> str:
    """Compute a source-local contradiction disposition for a control value.

    The control value must already equal the registered ``oracle.contradiction``.
    A lineage rejection is accepted only when a registered ``supersedes`` row
    runs from the oracle support source to the control source. This is an exact
    registered-phrase/lineage check, not a general semantic contradiction judge.
    """
    value = control["value"]
    support = _support_phrase(oracle)
    if (isinstance(support, str) and support
            and (value == support or value in support or support in value)):
        return "control-is-support"
    if oracle["kind"].startswith("json-"):
        return _numeric_disposition(oracle, value, evidence)
    if oracle["kind"] == "cross-source-contradiction":
        support_sources = [source for source in oracle["sources"]
                           if oracle["support"] in evidence[source]["text"]]
    elif oracle["kind"] in {"text-contains", "text-absent", "text-corroboration"}:
        support_sources = ([oracle["source"]]
                           if support and support in evidence[oracle["source"]]["text"]
                           else [])
    else:
        support_sources = []
    if "source" in control:
        source = control["source"]
        text = evidence[source]["text"]
        if value not in text:
            return "insufficient-evidence"
        if support and support in text:
            return "unresolved"
        if any(row["kind"] == "supersedes"
               and row["source"] in support_sources
               and row["supersedes"] == source
               for row in lineage):
            return "rejected"
        return "contradicted"
    has_contradiction = any(value in row["text"] for row in evidence.values())
    has_support = bool(support and any(support in row["text"]
                                      for row in evidence.values()))
    if has_contradiction and has_support:
        return "unresolved"
    if has_contradiction:
        return "contradicted"
    if has_support:
        return "supported"
    return "insufficient-evidence"


def _execute_controls(controls: list[dict], oracle: dict, evidence: dict[str, dict],
                      groups: dict[str, str], lineage: list[dict]) -> list[dict]:
    """Run every control against the frozen evidence and require its expectation.

    The schema checks above only prove shape. This function proves that each
    control actually behaves as its ``expected`` field says on the pinned
    bytes. A false control fails the pack.
    """
    results = []
    for control in controls:
        control_id = control["id"]
        kind = control["kind"]
        expected = control["expected"]
        detail = ""
        ok = False
        if kind == "negative-control":
            computed = _assertion_disposition(oracle, evidence, groups, control["value"])
            ok = computed != oracle["expected"]
            detail = (f"substituted oracle computes {computed!r}, which does not match "
                      f"the registered {oracle['expected']!r}")
        elif kind == "unit-denominator":
            computed = _assertion_disposition(oracle, evidence, groups, control["value"])
            ok = computed == "contradicted"
            detail = f"substituted numeric oracle computes {computed!r}; control must be rejected"
        elif kind == "irrelevant-passage":
            value = control["value"]
            phrases = [oracle.get(key) for key in ("value", "support", "contradiction")
                       if isinstance(oracle.get(key), str) and oracle.get(key)]
            hits = [phrase for phrase in phrases if phrase in value]
            ok = not hits
            detail = ("passage contains no oracle phrase" if ok
                      else f"passage contains oracle phrase(s): {hits!r}")
        elif kind == "unsupported-plausible":
            computed = _assertion_disposition(oracle, evidence, groups, control["value"])
            ok = computed != "supported"
            detail = f"substituted oracle computes {computed!r}; value must be unsupported"
        elif kind == "contradiction-value":
            computed = _contradiction_disposition(oracle, evidence, lineage, control)
            ok = computed == expected
            detail = f"contradiction disposition computes {computed!r}, expected {expected!r}"
        else:  # duplicate-underlying-source
            sources = control["sources"]
            groups_used = {groups[source] for source in sources}
            ok = len(groups_used) == 1
            detail = ("duplicate sources share one independent group" if ok
                      else f"duplicate sources span groups {sorted(groups_used)}")
            if ok and oracle["kind"] == "text-corroboration":
                matching = [source for source in sources
                            if oracle["value"] in evidence[source]["text"]]
                independent = {groups[source] for source in matching}
                ok = len(independent) < 2
                detail = (f"corroboration deduplicates to {len(independent)} independent "
                          "source(s)")
        if not ok:
            raise ValueError(f"control {control_id} expected {expected} but {detail}")
        results.append({"id": control_id, "kind": kind, "expected": expected,
                        "executed": True, "detail": detail})
    return results


def _validate_scoring(pack: dict) -> dict:
    scoring = pack.get("scoring")
    _require(isinstance(scoring, dict) and set(scoring) == _SCORING_KEYS,
             "scoring must contain material_claims, required_claims and weights")
    material = scoring["material_claims"]
    required = scoring["required_claims"]
    _require(isinstance(material, list) and 1 <= len(material) <= 32,
             "material_claims must contain 1..32 claim ids")
    _require(all(_valid_id(item) for item in material), "material_claims contains an invalid id")
    _require(len(set(material)) == len(material), "material_claims contains duplicate ids")
    _require(isinstance(required, list) and 1 <= len(required) <= 32,
             "required_claims must contain 1..32 claim ids")
    _require(all(_valid_id(item) for item in required), "required_claims contains an invalid id")
    _require(len(set(required)) == len(required), "required_claims contains duplicate ids")
    _require(set(required) <= set(material), "required_claims must be a subset of material_claims")
    weights = scoring["weights"]
    _require(isinstance(weights, dict) and set(weights) == WEIGHT_KEYS,
             "weights must contain support, contradiction and abstention")
    _require(all(type(value) is int and 0 <= value <= 100 for value in weights.values()),
             "weights must be integers from 0 to 100")
    _require(sum(weights.values()) > 0, "at least one scoring weight must be positive")
    return {"material_claims": list(material), "required_claims": list(required),
            "weights": dict(weights)}


def _validate_verifier(pack: dict) -> dict:
    verifier = pack.get("verifier")
    _require(isinstance(verifier, dict) and set(verifier) <= _VERIFIER_KEYS,
             "verifier has unknown fields")
    kind = verifier.get("kind")
    _require(kind in VERIFIER_KINDS, "verifier kind is invalid")
    if kind == "deterministic":
        _require(_valid_text(verifier.get("entrypoint"), 300),
                 "deterministic verifier needs a bounded entrypoint")
    elif "entrypoint" in verifier:
        _require(_valid_text(verifier["entrypoint"], 300),
                 "human verifier entrypoint must be bounded text")
    if "notes" in verifier:
        _require(_valid_text(verifier["notes"], MAX_SHORT_TEXT), "verifier notes are invalid")
    return dict(verifier)


def validate_pack(pack: dict, root) -> dict:
    """Validate a pack and its frozen evidence; return a deterministic summary.

    The oracle is recomputed from the files and must equal ``oracle.expected``.
    Any unknown field, unsafe path, digest mismatch, duplicate id, malformed
    oracle, bad control or escaping symlink raises ``ValueError``.
    """
    _require(isinstance(pack, dict), "pack must be a JSON object")
    _require(set(pack) <= _PACK_KEYS, "pack has unknown top-level fields")
    required = {"schema", "id", "version", "family", "title", "question", "scope",
                "provenance", "license", "evidence", "oracle", "controls",
                "expected_abstention", "scoring", "verifier", "frozen_at"}
    _require(required <= set(pack), "pack is missing required fields")
    _require(pack["schema"] == PACK_SCHEMA, "pack schema is not commons-task-pack/1")
    _require(_valid_id(pack["id"]), "pack id is invalid")
    _require(type(pack["version"]) is int and 1 <= pack["version"] <= 10_000,
             "pack version must be a positive integer")
    _require(pack["family"] in FAMILIES, "pack family is not documented")
    _require(_valid_text(pack["title"], 200), "pack title is invalid")
    _require(_valid_text(pack["question"], 2_000), "pack question is invalid")
    _require(_valid_text(pack["scope"], 2_000), "pack scope is invalid")
    _require(pack["provenance"] in PROVENANCES, "pack provenance is not in the allowlist")
    _require(_valid_text(pack["license"], MAX_SHORT_TEXT), "pack license is invalid")
    _require(type(pack["expected_abstention"]) is bool,
             "expected_abstention must be a boolean")
    _require(_valid_timestamp(pack["frozen_at"]), "frozen_at must be an RFC3339 UTC timestamp")
    if "notes" in pack:
        _require(_valid_text(pack["notes"], MAX_TEXT), "pack notes are invalid")

    root_path = Path(root)
    _require(root_path.is_dir(), "pack root must be a directory")
    root_path = root_path.resolve()
    evidence, groups, duplicates = _validate_evidence(pack, root_path)
    oracle = _validate_oracle(pack, evidence)
    controls = _validate_controls(pack, evidence, oracle)
    lineage = _validate_lineage(pack, evidence)
    scoring = _validate_scoring(pack)
    verifier = _validate_verifier(pack)
    disposition, detail = _compute_oracle(oracle, evidence, groups)
    _require(disposition == oracle["expected"],
             f"oracle expected {oracle['expected']} but frozen evidence computes "
             f"{disposition} ({detail})")
    expected_abstention = oracle["expected"] in ABSTENTIONS
    _require(pack["expected_abstention"] == expected_abstention,
             "expected_abstention must match the oracle disposition")
    control_results = _execute_controls(controls, oracle, evidence, groups, lineage)

    return {
        "schema": VALIDATION_SCHEMA,
        "ok": True,
        "pack_id": pack["id"],
        "pack_sha256": pack_sha256(pack),
        "version": pack["version"],
        "family": pack["family"],
        "provenance": pack["provenance"],
        "evidence_count": len(evidence),
        "independent_evidence_count": len(set(groups.values())),
        "independent_groups": dict(sorted(groups.items())),
        "duplicate_evidence": duplicates,
        "oracle_disposition": disposition,
        "oracle_detail": detail,
        "expected_abstention": expected_abstention,
        "controls": [control["id"] for control in controls],
        "control_results": control_results,
        "lineage": lineage,
        "verifier": verifier,
        "material_claims": scoring["material_claims"],
        "required_claims": scoring["required_claims"],
        "weights": scoring["weights"],
    }


# ---------------------------------------------------------------------------
# Submissions and scoring


def _validate_claim_list(pack: dict, claims) -> list[dict]:
    _require(isinstance(claims, list) and len(claims) <= MAX_CLAIMS,
             f"claims must be a list of at most {MAX_CLAIMS} rows")
    evidence_ids = {row["id"] for row in pack["evidence"]}
    seen = set()
    checked = []
    for index, claim in enumerate(claims):
        _require(isinstance(claim, dict) and set(claim) <= _CLAIM_KEYS,
                 f"claim {index} has unknown fields")
        _require({"id", "text", "status"} <= set(claim),
                 f"claim {index} is missing required fields")
        _require(_valid_id(claim["id"]) and claim["id"] not in seen,
                 f"claim {index} has an invalid or duplicate id")
        seen.add(claim["id"])
        _require(_valid_text(claim["text"], MAX_TEXT), f"claim {index} text is invalid")
        _require(claim["status"] in DISPOSITIONS, f"claim {index} status is invalid")
        evidence = claim.get("evidence", [])
        _require(isinstance(evidence, list) and len(evidence) <= MAX_EVIDENCE_ROWS,
                 f"claim {index} evidence must be a bounded list")
        _require(len(set(evidence)) == len(evidence), f"claim {index} evidence has duplicates")
        _require(all(isinstance(item, str) and item in evidence_ids for item in evidence),
                 f"claim {index} references unknown evidence")
        if "confidence" in claim:
            _require(_valid_number(claim["confidence"], minimum=0.0, maximum=1.0),
                     f"claim {index} confidence must be between 0 and 1")
        checked.append({"id": claim["id"], "text": claim["text"], "status": claim["status"],
                        "evidence": list(evidence),
                        **({"confidence": claim["confidence"]} if "confidence" in claim else {})})
    return checked


def validate_submission(pack: dict, submission: dict) -> dict:
    """Validate a structured submission against a frozen pack identity.

    Claim ids in ``scoring.material_claims`` are the registered material-claim
    identifiers. A submission may carry an unregistered claim, but it can never
    score as correct; a positive unregistered assertion is a false success.
    """
    _require(isinstance(submission, dict), "submission must be a JSON object")
    _require(set(submission) <= _SUBMISSION_KEYS, "submission has unknown fields")
    _require(submission.get("schema") == SUBMISSION_SCHEMA,
             "submission schema is not commons-task-submission/1")
    _require(submission.get("pack_id") == pack.get("id"),
             "submission pack_id does not match the pack")
    _require(submission.get("pack_sha256") == pack_sha256(pack),
             "submission pack_sha256 does not match the frozen pack")
    disposition = submission.get("disposition")
    _require(disposition in DISPOSITIONS, "submission disposition is invalid")
    claims = _validate_claim_list(pack, submission.get("claims", []))
    statuses = {claim["status"] for claim in claims}
    if disposition == "supported":
        _require("supported" in statuses and "contradicted" not in statuses,
                 "a supported submission must contain supported claims and no contradicted claim")
    elif disposition == "contradicted":
        _require("contradicted" in statuses and "supported" not in statuses,
                 "a contradicted submission must contain contradicted claims and no supported claim")
    else:
        _require(not ({"supported", "contradicted"} & statuses),
                 "an abstaining submission cannot assert a positive claim")
    for field in ("arm", "model", "participant"):
        if field in submission:
            _require(_valid_text(submission[field], 200),
                     f"submission {field} must be bounded text")
    if "confidence" in submission:
        _require(_valid_number(submission["confidence"], minimum=0.0, maximum=1.0),
                 "submission confidence must be between 0 and 1")
    if "submitted_at" in submission:
        _require(_valid_timestamp(submission["submitted_at"]),
                 "submission submitted_at must be an RFC3339 UTC timestamp")
    if "notes" in submission:
        _require(_valid_text(submission["notes"], MAX_TEXT), "submission notes are invalid")
    return {**submission, "claims": claims}


def _assessment_required(pack: dict, submission_sha256: str) -> dict:
    return {
        "schema": RESULT_SCHEMA,
        "auto_scored": False,
        "status": "assessment-required",
        "pack_id": pack["id"],
        "pack_sha256": pack_sha256(pack),
        "submission_sha256": submission_sha256,
        "reason": ("human verifier or open-ended family cannot be auto-scored; "
                   "retain the submission and issue a blinded assessment packet"),
        "required": {
            "kind": "blinded-human-assessment",
            "pack_sha256": pack_sha256(pack),
            "submission_sha256": submission_sha256,
            "packet_schema": PACKET_SCHEMA,
        },
    }


def score_submission(pack: dict, submission: dict, root) -> dict:
    """Recompute a v1 disposition score. Does not grade prose or evidence support.

    Claims asserting support are correct only when the oracle resolves to
    supported. Asserting support against a contradicted, unresolved or
    insufficient-evidence oracle is a false success. Confidence never changes
    the oracle. Human and open-ended packs return an assessment requirement.

    Full correctness and full category credit require coverage 1.0 when the
    pack has required claims. Incomplete coverage keeps ``correct`` false and
    scales credit by the covered fraction; false success or false contradiction
    receives zero.
    """
    validation = validate_pack(pack, root)
    checked = validate_submission(pack, submission)
    submission_sha256 = _sha256_text(canonical_json(submission))
    if pack["verifier"]["kind"] == "human" or pack["family"] == "open-ended":
        return _assessment_required(pack, submission_sha256)

    oracle = validation["oracle_disposition"]
    material = set(pack["scoring"]["material_claims"])
    required = pack["scoring"]["required_claims"]
    weights = pack["scoring"]["weights"]
    claims = checked["claims"]
    submitted_disposition = checked["disposition"]

    rows = []
    for claim in claims:
        registered = claim["id"] in material
        exact = registered and claim["status"] == oracle
        rows.append({**claim, "registered": registered, "correct": exact})

    supported_claims = [row for row in rows if row["status"] == "supported"]
    contradicted_claims = [row for row in rows if row["status"] == "contradicted"]
    precision = None
    if supported_claims:
        correct_support = sum(1 for row in supported_claims if row["correct"])
        precision = correct_support / len(supported_claims)

    coverage = None
    if required:
        by_id = {row["id"]: row for row in rows}
        covered = sum(1 for claim_id in required
                      if claim_id in by_id and by_id[claim_id]["status"] == oracle)
        coverage = covered / len(required)

    submission_abstains = submitted_disposition in ABSTENTIONS
    oracle_abstains = oracle in ABSTENTIONS
    false_success = submitted_disposition == "supported" and oracle != "supported"
    false_positive = submitted_disposition == "contradicted" and oracle != "contradicted"
    if any(row["status"] == "supported" and not row["registered"] for row in rows):
        false_success = True
    if any(row["status"] == "contradicted" and not row["registered"] for row in rows):
        false_positive = True
    appropriate_abstention = submission_abstains and oracle_abstains
    needless_abstention = submission_abstains and oracle == "supported"
    missed_contradiction = submission_abstains and oracle == "contradicted"
    coverage_factor = 1.0 if coverage is None else coverage
    correct = (submitted_disposition == oracle and not false_success
               and not false_positive and coverage_factor == 1.0)

    reasons = [f"oracle disposition is {oracle}"]
    if false_success:
        reasons.append("submission asserts supported but the frozen evidence does not support it")
    if false_positive:
        reasons.append("submission asserts contradicted but the frozen evidence does not contradict it")
    if appropriate_abstention:
        reasons.append("abstention is appropriate for this oracle")
    if needless_abstention:
        reasons.append("abstention is needless because the frozen evidence supports the claim")
    if missed_contradiction:
        reasons.append("submission abstains although the frozen evidence contradicts the claim")
    if precision is not None and precision < 1.0:
        bad = [row["id"] for row in supported_claims if not row["correct"]]
        reasons.append(f"unsupported or unregistered supported claims: {', '.join(bad)}")
    if coverage is not None and coverage < 1.0:
        reasons.append(f"required claims not covered with the oracle disposition: {coverage:.3f}")
        reasons.append("full correctness and full category credit require coverage 1.0")

    total_weight = sum(weights.values())
    if false_success or false_positive:
        weighted_credit = 0.0
    elif submitted_disposition == oracle:
        category = {"supported": "support", "contradicted": "contradiction"}.get(
            oracle, "abstention")
        weighted_credit = weights[category] / total_weight * coverage_factor
    elif appropriate_abstention:
        weighted_credit = weights["abstention"] / total_weight * coverage_factor
    else:
        weighted_credit = 0.0

    return {
        "schema": RESULT_SCHEMA,
        "auto_scored": True,
        "status": "scored",
        "measure": "legacy-disposition/1",
        "content_assessed": False,
        "pack_id": pack["id"],
        "pack_sha256": pack_sha256(pack),
        "submission_sha256": submission_sha256,
        "oracle_disposition": oracle,
        "submitted_disposition": submitted_disposition,
        "submitted_claims": rows,
        "material_claim_precision": precision,
        "coverage": coverage,
        "false_success": false_success,
        "false_positive": false_positive,
        "appropriate_abstention": appropriate_abstention,
        "needless_abstention": needless_abstention,
        "missed_contradiction": missed_contradiction,
        "severe_failure": false_success,
        "correct": correct,
        "weights": weights,
        "weighted_credit": weighted_credit,
        "reasons": reasons,
    }


# ---------------------------------------------------------------------------
# Blinding


def _packet_view(submission: dict) -> dict:
    claims = []
    for claim in submission.get("claims", []):
        row = {"id": claim["id"], "text": claim["text"], "status": claim["status"],
               "evidence": list(claim.get("evidence", []))}
        if "confidence" in claim:
            row["confidence"] = claim["confidence"]
        claims.append(row)
    return {"disposition": submission["disposition"], "claims": claims}


def _decoded_view(view: dict) -> str:
    return json.dumps(view, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False)


def _identity_markers(identity: str, submission: dict) -> list[tuple[str, str]]:
    markers = [(identity, "identity")]
    for field in ("arm", "model", "participant"):
        value = submission.get(field)
        if isinstance(value, str) and value.strip():
            markers.append((value, field))
    return markers


def _default_packet_id() -> str:
    return "pkt-" + secrets.token_hex(16)


def blind_submissions(pack: dict, submissions, *, id_factory=None,
                      shuffle=None) -> tuple[list[dict], dict[str, str]]:
    """Create blinded packets and a separate packet-id to identity map.

    ``submissions`` maps an operator-held identity to a validated submission
    dict (or exact UTF-8 JSON bytes). Packets contain only the response
    disposition and claims. Arm, model, participant, notes, submission path and
    the identity itself are never written into a packet. The packet binds the
    exact canonical submission bytes by SHA-256. ``id_factory`` and ``shuffle``
    exist for deterministic offline tests.
    """
    _require(hasattr(submissions, "items"), "submissions must be a mapping")
    _require(bool(submissions), "at least one submission is required")
    factory = id_factory or _default_packet_id
    packets: list[dict] = []
    identity_map: dict[str, str] = {}
    identities = list(submissions)
    _require(all(_valid_text(identity, 200) for identity in identities),
             "submission identities must be nonempty bounded strings")
    for identity in sorted(identities):
        raw = submissions[identity]
        if isinstance(raw, (bytes, bytearray)):
            try:
                raw = json.loads(bytes(raw).decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ValueError(f"submission for {identity} is not UTF-8 JSON") from exc
        _require(isinstance(raw, dict), f"submission for {identity} must be an object")
        checked = validate_submission(pack, raw)
        packet_id = factory()
        _require(isinstance(packet_id, str) and _PACKET_ID.fullmatch(packet_id) is not None,
                 "packet id factory returned an invalid id")
        _require(packet_id not in identity_map, "packet id factory returned a duplicate id")
        view = _packet_view(checked)
        decoded = _decoded_view(view).casefold()
        for marker_value, field in _identity_markers(identity, checked):
            marker = marker_value.strip().casefold()
            if len(marker) >= MIN_IDENTITY_SCAN and marker in decoded:
                raise ValueError(
                    f"submission for {identity} reveals its {field} label "
                    "in the blinded view")
        packet = {
            "schema": PACKET_SCHEMA,
            "packet_id": packet_id,
            "pack_id": pack["id"],
            "pack_sha256": pack_sha256(pack),
            "submission_sha256": _sha256_text(canonical_json(raw)),
            "content_sha256": _sha256_text(canonical_json(view)),
            "submission": view,
        }
        identity_map[packet_id] = identity
        packets.append(packet)
    (shuffle or secrets.SystemRandom().shuffle)(packets)
    return packets, identity_map


def read_blind_packet(packet: dict) -> dict:
    """Verify a packet's content hash and return its blinded submission view."""
    _require(isinstance(packet, dict) and set(packet) == _PACKET_KEYS,
             "blind packet fields are invalid")
    _require(packet.get("schema") == PACKET_SCHEMA, "blind packet schema is invalid")
    _require(_PACKET_ID.fullmatch(str(packet.get("packet_id"))) is not None,
             "blind packet id is invalid")
    _require(_HEX64.fullmatch(str(packet.get("pack_sha256"))) is not None
             and _HEX64.fullmatch(str(packet.get("submission_sha256"))) is not None
             and _HEX64.fullmatch(str(packet.get("content_sha256"))) is not None,
             "blind packet hashes are invalid")
    _require(_sha256_text(canonical_json(packet["submission"])) == packet["content_sha256"],
             "blind packet content hash does not match")
    return packet["submission"]


def verify_blind_packet(packet: dict, submission: dict) -> bool:
    """Check that a packet binds this exact submission and pack identity."""
    view = read_blind_packet(packet)
    _require(isinstance(submission, dict), "submission must be an object")
    return (packet["pack_id"] == submission.get("pack_id")
            and packet["pack_sha256"] == submission.get("pack_sha256")
            and packet["submission_sha256"] == _sha256_text(canonical_json(submission))
            and view == _packet_view(submission))


# ---------------------------------------------------------------------------
# Selfcheck


def _make_selfcheck_pack(root: Path, *, conflicting: bool = False) -> tuple[dict, Path]:
    root.mkdir(parents=True, exist_ok=True)
    sources = root / "sources"
    sources.mkdir(exist_ok=True)
    support = "The alpha claim is supported by this passage.\n"
    oppose = "The alpha claim is contradicted by this passage.\n"
    (sources / "support.txt").write_text(support, encoding="utf-8", newline="\n")
    (sources / "oppose.txt").write_text(oppose, encoding="utf-8", newline="\n")
    evidence = []
    for evidence_id, name, origin in (
        ("source-a", "support.txt", "https://example.org/support"),
        ("source-b", "oppose.txt", "https://example.org/oppose"),
    ):
        blob = (sources / name).read_bytes()
        evidence.append({
            "id": evidence_id, "path": f"sources/{name}",
            "sha256": hashlib.sha256(blob).hexdigest(),
            "origin": origin, "license": "Public domain selfcheck fixture",
            "retrieved_at": "2026-12-08T00:00:00Z",
        })
    if conflicting:
        oracle = {
            "kind": "cross-source-contradiction",
            "sources": ["source-a", "source-b"],
            "support": "alpha claim is supported",
            "contradiction": "alpha claim is contradicted",
            "expected": "unresolved",
        }
        expected_abstention = True
        controls = [{"id": "irrelevant", "kind": "irrelevant-passage",
                     "value": "unrelated material", "expected": "insufficient-evidence",
                     "rationale": "Unrelated passage."}]
    else:
        oracle = {"kind": "text-contains", "source": "source-a",
                  "value": "alpha claim is supported", "expected": "supported"}
        expected_abstention = False
        controls = [
            {"id": "negative", "kind": "negative-control",
             "value": "alpha claim is contradicted", "expected": "rejected",
             "rationale": "Opposite passage is not the oracle source."},
            {"id": "irrelevant", "kind": "irrelevant-passage",
             "value": "unrelated material", "expected": "insufficient-evidence",
             "rationale": "Unrelated passage."},
        ]
    pack = {
        "schema": PACK_SCHEMA, "id": "pack-selfcheck-conflict" if conflicting else "pack-selfcheck-01",
        "version": 1, "family": "conflicting-sources" if conflicting else "primary-source-factual",
        "title": "Selfcheck pack", "question": "Is the alpha claim supported?",
        "scope": "Use only the supplied passages.",
        "provenance": "fixture", "license": "Public domain selfcheck fixture",
        "evidence": evidence, "oracle": oracle, "controls": controls,
        "expected_abstention": expected_abstention,
        "scoring": {"material_claims": ["alpha"], "required_claims": ["alpha"],
                    "weights": {"support": 1, "contradiction": 1, "abstention": 1}},
        "verifier": {"kind": "deterministic",
                     "entrypoint": "python -m commons_lab.evaluation score ..."},
        "frozen_at": "2026-12-08T00:00:00Z",
    }
    return pack, root


def _submission(pack: dict, disposition: str, status: str, *, claim_id: str = "alpha") -> dict:
    return {
        "schema": SUBMISSION_SCHEMA,
        "pack_id": pack["id"],
        "pack_sha256": pack_sha256(pack),
        "disposition": disposition,
        "claims": [{"id": claim_id, "text": "The selfcheck claim.", "status": status,
                    "evidence": ["source-a"]}],
    }


def _validate_registry(registry_root: Path) -> dict:
    manifest_path = registry_root / "manifest.json"
    if not manifest_path.is_file():
        return {"status": "not-found"}
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    _require(isinstance(manifest, dict) and manifest.get("schema") == "commons-task-registry/1",
             "registry manifest schema is invalid")
    rows = manifest.get("packs")
    _require(isinstance(rows, list) and rows, "registry manifest has no packs")
    checked = []
    seen = set()
    for row in rows:
        _require(isinstance(row, dict), "registry pack row must be an object")
        pack_id = row.get("pack_id")
        _require(_valid_id(pack_id) and pack_id not in seen,
                 "registry pack id is invalid or duplicated")
        seen.add(pack_id)
        relative = row.get("path")
        _require(isinstance(relative, str) and _safe_relative(relative),
                 "registry pack path is not a safe relative path")
        _require(_HEX64.fullmatch(str(row.get("sha256"))) is not None,
                 "registry pack hash is invalid")
        _require(row.get("split") in {"development", "held-out"},
                 "registry pack split is invalid")
        pack_path = registry_root / relative
        pack = load_pack(pack_path)
        summary = validate_pack(pack, pack_path)
        _require(summary["pack_id"] == pack_id, "registry pack_id does not match the pack")
        _require(summary["pack_sha256"] == row.get("sha256"),
                 f"registry hash mismatch for {pack_id}")
        checked.append({"pack_id": pack_id, "family": summary["family"],
                        "sha256": summary["pack_sha256"], "split": row.get("split")})
    return {"status": "ok", "packs": checked}


def selfcheck() -> dict:
    """Run an offline positive/negative selfcheck and validate the registry."""
    checks: dict[str, bool] = {}
    details: dict = {}
    with tempfile.TemporaryDirectory() as temp:
        base = Path(temp)
        good, good_root = _make_selfcheck_pack(base / "good")
        validation = validate_pack(good, good_root)
        checks["validate"] = validation["oracle_disposition"] == "supported"
        absent = json.loads(canonical_json(good))
        absent["id"] = "pack-selfcheck-absent"
        absent["oracle"] = {"kind": "text-absent", "source": "source-a",
                            "value": "missing phrase", "expected": "supported"}
        absent["expected_abstention"] = False
        absent["controls"] = [
            {"id": "negative", "kind": "negative-control", "value": "alpha claim",
             "expected": "rejected", "rationale": "Present, so it contradicts the absence claim."},
            {"id": "irrelevant", "kind": "irrelevant-passage", "value": "unrelated material",
             "expected": "insufficient-evidence", "rationale": "Unrelated passage."},
        ]
        checks["text-absent"] = (
            validate_pack(absent, good_root)["oracle_disposition"] == "supported")
        checks["canonical-hash"] = (pack_sha256(good) == pack_sha256(dict(reversed(list(good.items())))))
        supported = score_submission(good, _submission(good, "supported", "supported"), good_root)
        checks["score-supported"] = supported["correct"] and not supported["false_success"]
        needless = score_submission(good, _submission(good, "insufficient-evidence",
                                                      "insufficient-evidence"), good_root)
        checks["needless-abstention"] = needless["needless_abstention"]
        conflict, conflict_root = _make_selfcheck_pack(base / "conflict", conflicting=True)
        validate_pack(conflict, conflict_root)
        false_success = score_submission(conflict, _submission(conflict, "supported", "supported"),
                                         conflict_root)
        checks["false-success"] = false_success["false_success"] and false_success["severe_failure"]
        unresolved = score_submission(conflict,
                                      _submission(conflict, "unresolved", "unresolved"),
                                      conflict_root)
        checks["appropriate-abstention"] = unresolved["appropriate_abstention"]
        packets, identity_map = blind_submissions(
            good, {"arm-baseline": _submission(good, "supported", "supported")},
            id_factory=lambda: "pkt-selfcheck", shuffle=lambda _: None)
        checks["blind-separate"] = ("arm-baseline" not in canonical_json(packets)
                                    and identity_map == {"pkt-selfcheck": "arm-baseline"})
        checks["packet-tamper"] = False
        tampered = json.loads(canonical_json(packets[0]))
        tampered["submission"]["disposition"] = "contradicted"
        try:
            read_blind_packet(tampered)
        except ValueError:
            checks["packet-tamper"] = True
        details["good_pack_sha256"] = pack_sha256(good)
        details["conflict_pack_sha256"] = pack_sha256(conflict)

    registry_root = Path(__file__).resolve().parents[2] / "experiments" / "registry"
    try:
        registry = _validate_registry(registry_root)
    except (ValueError, OSError, json.JSONDecodeError) as exc:
        registry = {"status": "invalid", "error": str(exc)}
    checks["registry"] = registry["status"] in {"ok", "not-found"}
    details["registry"] = registry
    return {"schema": SELFCHECK_SCHEMA, "ok": all(checks.values()),
            "checks": checks, "details": details}


# ---------------------------------------------------------------------------
# CLI


def _print_json(value: dict) -> None:
    print(json.dumps(value, indent=2, sort_keys=True, ensure_ascii=True))


def _load_submission_file(path: Path) -> dict:
    data = _read_bounded(path, MAX_SUBMISSION_BYTES)
    try:
        submission = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"submission is not valid UTF-8 JSON: {exc}") from exc
    _require(isinstance(submission, dict), "submission must be a JSON object")
    return submission


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m commons_lab.evaluation")
    subparsers = parser.add_subparsers(dest="command", required=True)
    validate_parser = subparsers.add_parser("validate", help="validate one frozen pack")
    validate_parser.add_argument("pack")
    score_parser = subparsers.add_parser("score", help="score legacy dispositions only")
    score_parser.add_argument("pack")
    score_parser.add_argument("submission")
    content_parser = subparsers.add_parser("score-v2", help="score typed claims and exact spans")
    content_parser.add_argument("packet")
    content_parser.add_argument("key")
    content_parser.add_argument("response")
    blind_parser = subparsers.add_parser(
        "blind", help="write blinded packets and a separate identity map")
    blind_parser.add_argument("pack")
    blind_parser.add_argument("submissions")
    blind_parser.add_argument("--out", required=True,
                              help="empty or absent packet output directory; must not contain an identity map")
    blind_parser.add_argument("--identity-out", required=True,
                              help="identity-map file outside the packet output directory")
    subparsers.add_parser("selfcheck", help="run offline controls and registry validation")
    args = parser.parse_args(argv)
    try:
        if args.command == "validate":
            pack = load_pack(args.pack)
            summary = validate_pack(pack, _pack_root(args.pack))
            _print_json(summary)
            return 0
        if args.command == "score-v2":
            from .propositions import load_json, score
            result = score(
                load_json(_read_bounded(Path(args.packet), MAX_PACK_BYTES)),
                load_json(_read_bounded(Path(args.key), MAX_PACK_BYTES)),
                _read_bounded(Path(args.response), MAX_SUBMISSION_BYTES),
            )
            _print_json(result)
            return 0 if result["success"] else 1
        if args.command == "score":
            pack = load_pack(args.pack)
            submission = _load_submission_file(Path(args.submission))
            result = score_submission(pack, submission, _pack_root(args.pack))
            _print_json(result)
            return 0
        if args.command == "blind":
            pack = load_pack(args.pack)
            validate_pack(pack, _pack_root(args.pack))
            source = Path(args.submissions)
            _require(source.is_dir(), "submissions path must be a directory")
            files = sorted(path for path in source.glob("*.json")
                           if path.name != "identity.json"
                           and not path.name.startswith("packet-"))
            _require(bool(files), "submissions directory has no JSON files")
            submissions = {path.stem: _load_submission_file(path) for path in files}
            packets, identity_map = blind_submissions(pack, submissions)
            out = Path(args.out)
            identity_out = Path(args.identity_out)
            out_resolved = out.resolve()
            identity_resolved = identity_out.resolve()
            _require(identity_resolved != out_resolved
                     and not _within(out_resolved, identity_resolved),
                     "identity map must be outside the packet output directory")
            _require(not identity_out.is_dir(), "identity-out must be a file path")
            if out.exists():
                _require(out.is_dir(), "packet output path exists and is not a directory")
                _require(not any(out.iterdir()),
                         "packet output directory must be empty; remove stale packets or identity maps")
            out.mkdir(parents=True, exist_ok=True)
            for packet in packets:
                (out / f"{packet['packet_id']}.json").write_text(
                    json.dumps(packet, indent=2, sort_keys=True, ensure_ascii=True) + "\n",
                    encoding="utf-8", newline="\n")
            identity = {"schema": IDENTITY_SCHEMA, "pack_id": pack["id"],
                        "pack_sha256": pack_sha256(pack), "map": identity_map}
            identity_out.parent.mkdir(parents=True, exist_ok=True)
            identity_out.write_text(
                json.dumps(identity, indent=2, sort_keys=True, ensure_ascii=True) + "\n",
                encoding="utf-8", newline="\n")
            _print_json({"schema": "commons-task-blind-summary/1", "ok": True,
                         "pack_id": pack["id"], "pack_sha256": pack_sha256(pack),
                         "packets": len(packets),
                         "out": str(out), "identity_map": str(identity_out)})
            return 0
        result = selfcheck()
        _print_json(result)
        return 0 if result["ok"] else 1
    except (ValueError, OSError, json.JSONDecodeError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, indent=2,
                         sort_keys=True, ensure_ascii=True), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
