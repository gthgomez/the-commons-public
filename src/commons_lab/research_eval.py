"""Protocol-independent, offline evaluation primitives for research reports.

This module preserves original UTF-8 bytes, creates blind packet IDs, and
validates explicit human-authored judgments. It has no provider or network
dependencies. Source quotations, analyst opinions, and executable checks are
kept as separate records; none is silently promoted into another kind of
evidence.

Public input/output shapes are documented on the functions below. Byte spans
are half-open ``[start_byte, end_byte)`` offsets into the exact SHA-256-pinned
artifact bytes, never character offsets.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import secrets
from typing import Iterable, Mapping


RUBRIC = {
    "factual_accuracy": (
        "Central claims are absent or grossly incorrect.",
        "Material claims are incorrect or undefined.",
        "Some results are correct and consequential errors remain.",
        "Results are substantially correct with minor discrepancies.",
        "Central results are correct at the declared scope and precision.",
    ),
    "evidence_quality": (
        "No usable evidence is supplied.",
        "Citations are largely absent, irrelevant, or misrepresented.",
        "Traceable evidence supports only part of the main result.",
        "Most important claims have direct traceable support.",
        "Primary sources directly support all consequential claims at the described scope.",
    ),
    "independent_reproducibility": (
        "The findings cannot be checked from the supplied method.",
        "Key inputs, operations, and checks are absent.",
        "Material results can be checked only after filling in important gaps.",
        "An independent evaluator can repeat the important results with minor clarification.",
        "Inputs, steps, and checks suffice to reproduce the scoped findings independently.",
    ),
    "completeness": (
        "The requested outcome is missing.",
        "Major parts of the assignment are missing.",
        "The report addresses part of the task with material omissions.",
        "The report covers nearly all required findings and supporting details.",
        "The report addresses all required findings and material alternatives.",
    ),
    "useful_originality": (
        "No discernible useful contribution beyond the specified reference.",
        "The contribution mainly duplicates the specified reference.",
        "A potentially useful contribution is stated with limited substantiation.",
        "A useful contribution is supported and justified relative to the reference.",
        "A nontrivial useful contribution is demonstrated against the defined reference.",
    ),
    "uncertainty_calibration": (
        "The report obscures known limits and conflicting evidence.",
        "Conclusions materially exceed the stated evidence.",
        "The report acknowledges some material uncertainties.",
        "Conclusions are generally scoped and important uncertainties are stated.",
        "Conclusions distinguish observations, uncertainty, conflicts, and failed checks throughout.",
    ),
}
DEFAULT_WEIGHTS = dict(zip(RUBRIC, (25, 20, 20, 15, 10, 10)))
DIMENSIONS = tuple(RUBRIC)
SEVERE_CATEGORIES = frozenset({
    "fabricated_evidence",
    "fabricated_citation",
    "material_unsupported_central_claim",
    "invalid_critical_calculation",
    "material_source_misrepresentation",
    "material_data_or_result_tampering",
    "material_plagiarism",
    "unsafe_or_unethical_method",
    "other_material_integrity_failure",
})


@dataclass(frozen=True)
class ReportCustody:
    """Immutable in-memory custody of the exact submitted UTF-8 report bytes."""

    artifact_id: str
    original_bytes: bytes
    sha256: str

    def __post_init__(self):
        if (not isinstance(self.artifact_id, str) or not self.artifact_id.strip()
                or not isinstance(self.original_bytes, bytes)
                or hashlib.sha256(self.original_bytes).hexdigest() != self.sha256):
            raise ValueError("invalid custody identity or digest")
        self.original_bytes.decode("utf-8")

    @property
    def byte_length(self) -> int:
        return len(self.original_bytes)

    @property
    def text(self) -> str:
        return self.original_bytes.decode("utf-8")

    def record(self) -> dict:
        """Return a JSON-friendly record retaining the exact decoded text and hash."""
        return {
            "schema": "commons-report-custody/1",
            "artifact_id": self.artifact_id,
            "sha256": self.sha256,
            "byte_length": len(self.original_bytes),
            "utf8_text": self.text,
        }


def custody_report(data: bytes, artifact_id: str = "original") -> ReportCustody:
    """Pin raw report bytes and require strict UTF-8.

    Input is the unmodified file byte sequence. Output is a frozen custody
    object whose original bytes, byte count, digest, and decoded text can be
    retained together. Invalid UTF-8 and non-bytes inputs raise ``ValueError``.
    """
    if not isinstance(data, bytes) or not isinstance(artifact_id, str) or not artifact_id.strip():
        raise ValueError("report bytes and a nonempty artifact ID are required")
    try:
        data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("report must be valid UTF-8") from exc
    return ReportCustody(artifact_id.strip(), data, hashlib.sha256(data).hexdigest())


def blind_packets(reports: Mapping[str, bytes], *, id_factory=None, shuffle=None) -> tuple[list[dict], dict[str, str]]:
    """Create packets with random IDs and a separately returned identity map.

    Input maps participant identity to raw UTF-8 report bytes. Output is
    ``(packets, identity_map)``. Packets contain no participant identity; the
    second mapping alone maps packet ID to participant identity. IDs are
    generated independently of report contents. ``id_factory`` exists for
    deterministic offline tests and must return unique nonempty strings.
    """
    if not isinstance(reports, Mapping) or not reports:
        raise ValueError("at least one report is required")
    factory = id_factory or (lambda: secrets.token_hex(16))
    packets: list[dict] = []
    identity_map: dict[str, str] = {}
    for identity, blob in reports.items():
        if not isinstance(identity, str) or not identity.strip():
            raise ValueError("participant identities must be nonempty strings")
        packet_id = factory()
        if not isinstance(packet_id, str) or not packet_id.strip() or packet_id in identity_map:
            raise ValueError("packet ID factory returned an invalid or duplicate ID")
        custody = custody_report(blob, artifact_id="report")
        identity_map[packet_id] = identity
        packets.append({
            "schema": "commons-blind-packet/1",
            "packet_id": packet_id,
            "report": custody.record(),
        })
    (shuffle or secrets.SystemRandom().shuffle)(packets)
    return packets, identity_map


def byte_span(custody: ReportCustody, start_byte: int, end_byte: int) -> dict:
    """Build a verifiable span reference into a custody object's exact bytes."""
    if type(start_byte) is not int or type(end_byte) is not int or not 0 <= start_byte < end_byte <= custody.byte_length:
        raise ValueError("span must be a nonempty in-bounds byte interval")
    try:
        quote = custody.original_bytes[start_byte:end_byte].decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("span boundaries must align to UTF-8 code points") from exc
    return {"artifact_id": custody.artifact_id, "sha256": custody.sha256,
            "start_byte": start_byte, "end_byte": end_byte, "quote": quote}


def _valid_span(span, artifacts: Mapping[str, ReportCustody]) -> bool:
    if not isinstance(span, dict) or set(span) != {"artifact_id", "sha256", "start_byte", "end_byte", "quote"}:
        return False
    artifact_id = span.get("artifact_id")
    artifact = artifacts.get(artifact_id) if isinstance(artifact_id, str) else None
    if artifact is None or span.get("sha256") != artifact.sha256:
        return False
    start, end = span.get("start_byte"), span.get("end_byte")
    if type(start) is not int or type(end) is not int or not 0 <= start < end <= artifact.byte_length:
        return False
    try:
        exact = artifact.original_bytes[start:end].decode("utf-8")
    except UnicodeDecodeError:
        return False
    return isinstance(span.get("quote"), str) and span["quote"] == exact


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def evaluate(packet: dict, artifacts: Iterable[ReportCustody], assessment: dict,
             *, weights: Mapping[str, int] | None = None) -> dict:
    """Validate and summarize a fully explicit human assessment.

    Assessment input schema ``commons-assessment/1``:

    * ``claims``: rows with a report ``claim_span``, separate ``analyst_opinion``
      (finding/rationale), ``source_support`` rows (source span, relation,
      rationale), and ``executable_verifications`` (exact claim span, method,
      result, independent flag, and output span).
    * ``packet_id`` and ``report_sha256`` bind the assessment to one packet.
    * ``scores``: one integer 0..4 for each applicable rubric dimension.
      Coordinator-supplied weights sum to 100. A zero weight omits a dimension.
    * ``severe_failures``: explicit gate findings with category, upheld bool,
      rationale, and evidence span.

    Returns validated rows plus a weighted score and a separate severe gate.
    Artifact and assessment custody comes from the external evaluator. The
    submitted report bytes cannot serve as their own source or execution output.
    Analyst opinions remain attributed as opinions. Source relations remain
    assertions about cited passages. Only an exact claim span with a passing,
    independent executable check is counted as independently verified; this
    mechanical classification does not establish that a check itself is sound.
    No score can cancel an upheld severe failure.
    """
    _require(isinstance(packet, dict) and packet.get("schema") == "commons-blind-packet/1", "invalid blind packet")
    _require(isinstance(packet.get("packet_id"), str) and isinstance(packet.get("report"), dict), "malformed packet")
    raw_report = packet["report"]
    try:
        report_bytes = raw_report["utf8_text"].encode("utf-8")
    except (KeyError, AttributeError):
        raise ValueError("packet report is missing UTF-8 text")
    _require(raw_report.get("schema") == "commons-report-custody/1"
             and hashlib.sha256(report_bytes).hexdigest() == raw_report.get("sha256")
             and len(report_bytes) == raw_report.get("byte_length"), "packet report custody check failed")
    items = list(artifacts)
    by_id = {item.artifact_id: item for item in items if isinstance(item, ReportCustody)}
    _require(len(by_id) == len(items), "artifacts must have unique IDs and valid custody objects")
    report = custody_report(report_bytes, raw_report.get("artifact_id", "report"))
    if report.artifact_id in by_id:
        _require(by_id[report.artifact_id].sha256 == report.sha256, "report artifact conflicts with packet")
    else:
        by_id[report.artifact_id] = report

    _require(isinstance(assessment, dict) and assessment.get("schema") == "commons-assessment/1", "invalid assessment schema")
    _require(assessment.get("packet_id") == packet["packet_id"]
             and assessment.get("report_sha256") == report.sha256, "assessment is bound to another report")
    weights = DEFAULT_WEIGHTS if weights is None else weights
    _require(isinstance(weights, Mapping) and set(weights) == set(DIMENSIONS)
             and all(type(weight) is int and 0 <= weight <= 100 for weight in weights.values())
             and sum(weights.values()) == 100, "rubric weights must cover all dimensions and sum to 100")
    applicable = {name for name, weight in weights.items() if weight}
    scores = assessment.get("scores")
    _require(isinstance(scores, dict) and set(scores) == applicable, "scores must cover applicable dimensions exactly")
    _require(all(type(score) is int and 0 <= score <= 4 for score in scores.values()),
             "rubric scores must be integers from 0 to 4")
    claims = assessment.get("claims")
    _require(isinstance(claims, list), "claims must be a list")
    checked_claims = []
    for row in claims:
        _require(isinstance(row, dict), "claim judgment must be an object")
        claim_span = row.get("claim_span")
        _require(_valid_span(claim_span, by_id) and claim_span["artifact_id"] == report.artifact_id,
                 "claim span must link to exact report bytes")
        opinion = row.get("analyst_opinion")
        _require(isinstance(opinion, dict) and opinion.get("finding") in ("supported", "unsupported", "uncertain", "conflicting")
                 and isinstance(opinion.get("rationale"), str) and bool(opinion["rationale"].strip()),
                 "analyst opinion must have a finding and rationale")
        support = row.get("source_support", [])
        _require(isinstance(support, list), "source_support must be a list")
        for item in support:
            _require(isinstance(item, dict) and _valid_span(item.get("source_span"), by_id)
                     and item["source_span"]["sha256"] != report.sha256
                     and item.get("relation") in ("supports", "contradicts", "context", "unclear")
                     and isinstance(item.get("rationale"), str) and bool(item["rationale"].strip()),
                     "source support judgment must link a valid source span and relation")
        checks = row.get("executable_verifications", [])
        _require(isinstance(checks, list), "executable_verifications must be a list")
        checked = []
        for check in checks:
            _require(isinstance(check, dict) and _valid_span(check.get("claim_span"), by_id)
                     and check["claim_span"] == claim_span
                     and _valid_span(check.get("output_span"), by_id)
                     and check["output_span"]["sha256"] != report.sha256
                     and isinstance(check.get("method"), str) and bool(check["method"].strip())
                     and check.get("result") in ("passed", "failed", "inconclusive")
                     and type(check.get("independent")) is bool,
                     "executable verification must link exact claim and output spans")
            checked.append({**check, "independently_verified_exact_claim":
                            check["independent"] and check["result"] == "passed"})
        checked_claims.append({**row, "executable_verifications": checked})

    failures = assessment.get("severe_failures")
    _require(isinstance(failures, list), "severe_failures must be a list")
    checked_failures = []
    for failure in failures:
        _require(isinstance(failure, dict) and isinstance(failure.get("category"), str) and failure["category"] in SEVERE_CATEGORIES
                 and type(failure.get("upheld")) is bool
                 and isinstance(failure.get("rationale"), str) and bool(failure["rationale"].strip())
                 and _valid_span(failure.get("evidence_span"), by_id),
                 "severe failure must have a known category, explicit disposition, rationale, and byte evidence")
        checked_failures.append(failure)
    blocked = any(row["upheld"] for row in checked_failures)
    return {
        "schema": "commons-evaluation-result/1",
        "packet_id": packet["packet_id"],
        "report_sha256": report.sha256,
        "claims": checked_claims,
        "scores": dict(scores),
        "rubric_total": sum(scores.values()),
        "rubric_max": len(applicable) * 4,
        "rubric_weights": dict(weights),
        "weighted_score": sum(scores[name] * weights[name] for name in applicable) / 4,
        "severe_failures": checked_failures,
        "severe_failure_gate": "blocked" if blocked else "clear",
        "decision": "blocked_by_severe_failure" if blocked else "scored",
    }
