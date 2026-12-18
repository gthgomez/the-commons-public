"""Recompute one deterministic numeric claim from a completed demo round export."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
from pathlib import Path
from typing import Any

from .evidence import load_manifest
from .propositions import load_json

DATASET_DIRECTORY = "round-finding"
DATASET_FILENAME = "latency-observations.json"
DATASET_ID = "demo-latency/v1"
CLAIM_SCHEMA = "commons-numeric-claim/v1"
DATASET_SCHEMA = "commons-numeric-dataset/v1"
MAX_DATASET_BYTES = 65536
ROUND_DATASET_MANIFEST_SHA256 = "c00060b703137d3dc450e04ff50f2a8dbc34a85f23dc4a47ed6d552d9e191f02"
CHECK_NAME = "pinned_demo_latency_arithmetic_mean_v1"
TARGET_AUTHOR = "deepseek"


def _dataset_receipt(sha256: str | None = None, pinned_sha256: str | None = None,
                     origin: str | None = None) -> dict[str, Any]:
    return {
        "path": f"{DATASET_DIRECTORY}/{DATASET_FILENAME}",
        "dataset_id": DATASET_ID,
        "sha256": sha256,
        "pinned_sha256": pinned_sha256,
        "origin": origin,
    }


def _under(root: Path, candidate: Path) -> bool:
    try:
        return os.path.commonpath((os.path.normcase(str(root)),
                                   os.path.normcase(str(candidate)))) == os.path.normcase(str(root))
    except ValueError:
        return False


def _read_dataset(corpus_root: Path, *, trusted_manifest_sha256: str = ROUND_DATASET_MANIFEST_SHA256
                  ) -> tuple[dict[str, Any] | None, dict[str, Any], str | None]:
    corpus = corpus_root.resolve()
    dataset_root = (corpus / DATASET_DIRECTORY).resolve()
    if not _under(corpus, dataset_root):
        return None, _dataset_receipt(), "dataset_unsafe"
    manifest, error = load_manifest(dataset_root, trusted_manifest_sha256=trusted_manifest_sha256)
    if error or manifest is None:
        return None, _dataset_receipt(), "dataset_manifest_invalid"
    pin = manifest.get(DATASET_FILENAME)
    if pin is None:
        return None, _dataset_receipt(), "dataset_not_pinned"
    candidate = (dataset_root / DATASET_FILENAME).resolve()
    if not _under(dataset_root, candidate):
        return None, _dataset_receipt(pinned_sha256=pin["sha256"], origin=pin["origin"]), "dataset_unsafe"
    if not candidate.exists():
        return None, _dataset_receipt(pinned_sha256=pin["sha256"], origin=pin["origin"]), "dataset_missing"
    if not candidate.is_file():
        return None, _dataset_receipt(pinned_sha256=pin["sha256"], origin=pin["origin"]), "dataset_invalid"
    try:
        with candidate.open("rb") as handle:
            blob = handle.read(MAX_DATASET_BYTES + 1)
    except OSError:
        return None, _dataset_receipt(pinned_sha256=pin["sha256"], origin=pin["origin"]), "dataset_unreadable"
    if len(blob) > MAX_DATASET_BYTES:
        return None, _dataset_receipt(pinned_sha256=pin["sha256"], origin=pin["origin"]), "dataset_too_large"
    actual = hashlib.sha256(blob).hexdigest()
    receipt = _dataset_receipt(actual, pin["sha256"], pin["origin"])
    if actual != pin["sha256"]:
        return None, receipt, "dataset_changed"
    try:
        payload = load_json(blob)
    except ValueError:
        return None, receipt, "dataset_invalid"
    if not isinstance(payload, dict) or set(payload) != {
        "schema", "dataset_id", "field", "unit", "observations"
    }:
        return None, receipt, "dataset_invalid"
    observations = payload.get("observations")
    if (payload.get("schema") != DATASET_SCHEMA or payload.get("dataset_id") != DATASET_ID
            or payload.get("field") != "latency" or payload.get("unit") != "ms"
            or not isinstance(observations, list) or not observations or len(observations) > 1000):
        return None, receipt, "dataset_invalid"
    identifiers: set[str] = set()
    values: list[int] = []
    for row in observations:
        if not isinstance(row, dict) or set(row) != {"id", "latency"}:
            return None, receipt, "dataset_invalid"
        identifier, value = row["id"], row["latency"]
        if (not isinstance(identifier, str) or not identifier or identifier in identifiers
                or type(value) is not int or value < 0):
            return None, receipt, "dataset_invalid"
        identifiers.add(identifier)
        values.append(value)
    if sum(values) % len(values):
        return None, receipt, "dataset_invalid"
    return {"computed_value": sum(values) // len(values), "unit": payload["unit"]}, receipt, None


def _claim_error(claim: Any) -> str | None:
    if not isinstance(claim, dict) or set(claim) != {
        "schema", "dataset_id", "metric", "field", "unit", "reported_value"
    }:
        return "claim_malformed"
    if claim.get("schema") != CLAIM_SCHEMA:
        return "claim_malformed"
    if (claim.get("dataset_id") != DATASET_ID or claim.get("metric") != "arithmetic_mean"
            or claim.get("field") != "latency" or claim.get("unit") != "ms"):
        return "claim_out_of_scope"
    value = claim.get("reported_value")
    if (type(value) not in (int, float) or
            (isinstance(value, float) and not math.isfinite(value))):
        return "claim_malformed"
    return None


def _result(report_hash: str, round_id: str, finding: dict[str, Any] | None, dissent: dict[str, Any] | None,
            claim: Any, dataset: dict[str, Any], *, outcome: str, reason: str,
            computed_value: int | None = None) -> dict[str, Any]:
    return {
        "schema": "commons-round-evidence/v1",
        "scope": "one finding and its linked critique only",
        "round_id": round_id,
        "report_sha256": report_hash,
        "report_hash_note": "SHA-256 identifies the supplied report bytes; it does not establish export provenance or authenticity.",
        "original_finding": {
            "artifact": finding,
            "verification": finding.get("payload", {}).get("verification") if finding else None,
        },
        "dissent": dissent,
        "numeric_check": {
            "name": CHECK_NAME,
            "reproduced_calculation": outcome == "verified_match",
            "independent_replication": False,
            "review_agreement_checked": False,
            "outcome": outcome,
            "reason": reason,
            "claim": claim,
            "reported_value": claim.get("reported_value") if isinstance(claim, dict) else None,
            "computed_value": computed_value,
            "unit": claim.get("unit") if isinstance(claim, dict) else None,
            "dataset": dataset,
            "interpretation": "Synthetic arithmetic only; the mock value is independent of the research agenda and is not research evidence.",
        },
    }


def verify_round_export(report_bytes: bytes, corpus_root: Path, *,
                        trusted_manifest_sha256: str = ROUND_DATASET_MANIFEST_SHA256) -> dict[str, Any]:
    """Return a receipt for the sole supported numeric claim in a demo export.

    The round and agent artifact remain simulated/unverified. Only the exact
    mean-latency claim is compared with one pinned, local synthetic dataset.
    """
    report_hash = hashlib.sha256(report_bytes).hexdigest()
    try:
        report = load_json(report_bytes)
    except ValueError as exc:
        raise ValueError("round export must be UTF-8 JSON") from exc
    if not isinstance(report, dict) or not isinstance(report.get("round"), dict):
        raise ValueError("round export must contain a round object")
    round_info = report["round"]
    if round_info.get("mode") != "demo" or round_info.get("status") != "completed":
        raise ValueError("checker accepts completed demo round exports only")
    artifacts = report.get("artifacts")
    if not isinstance(artifacts, list):
        raise ValueError("round export must contain an artifacts list")
    if any(not isinstance(row, dict) for row in artifacts):
        raise ValueError("round export contains a malformed artifact")
    artifact_ids = [row.get("id") for row in artifacts]
    if any(not isinstance(identifier, str) or not identifier for identifier in artifact_ids):
        raise ValueError("round export contains an artifact with an invalid id")
    if len(artifact_ids) != len(set(artifact_ids)):
        raise ValueError("round export contains duplicate artifact ids")
    round_id = round_info.get("id")
    if not isinstance(round_id, str) or not round_id:
        raise ValueError("round export must contain a valid round id")
    agents = round_info.get("agents")
    if not isinstance(agents, list) or not agents or any(not isinstance(agent, dict) or
                                            not isinstance(agent.get("id"), str) or not agent["id"]
                                            for agent in agents):
        raise ValueError("round export must contain configured participant ids")
    participant_ids = [agent["id"] for agent in agents]
    if len(participant_ids) != len(set(participant_ids)):
        raise ValueError("round export contains duplicate participant ids")
    findings = [row for row in artifacts if isinstance(row, dict)
                and row.get("kind") == "finding" and row.get("author") == TARGET_AUTHOR]
    if not findings:
        return _result(report_hash, round_id, None, None, None, _dataset_receipt(),
                       outcome="inapplicable", reason="target_finding_absent")
    if len(findings) != 1:
        raise ValueError("round export must contain exactly one target demo finding")
    finding = findings[0]
    payload = finding.get("payload")
    if not isinstance(payload, dict):
        raise ValueError("target finding must contain a payload")
    claim = payload.get("numeric_claim")
    numeric_claim_present = "numeric_claim" in payload
    if finding.get("author") not in participant_ids:
        raise ValueError("target finding author is not a configured participant")
    if finding.get("round_id") != round_id or not isinstance(finding.get("id"), str) or not finding["id"]:
        raise ValueError("target finding has an invalid id or round link")
    if (("verification" in payload and payload.get("verification") != "unverified_agent_report")
            or (numeric_claim_present and payload.get("verification") != "unverified_agent_report")):
        raise ValueError("target finding must retain unverified_agent_report status")

    proposals = [row for row in artifacts if isinstance(row, dict)
                 and row.get("kind") == "proposal" and row.get("author") == TARGET_AUTHOR]
    if len(proposals) != 1:
        raise ValueError("round export must contain the target proposal")
    proposal = proposals[0]
    if (proposal.get("round_id") != round_id or not isinstance(proposal.get("id"), str)
            or not proposal["id"] or finding.get("target") != proposal["id"]):
        raise ValueError("target finding does not link to the target proposal in this round")
    if proposal.get("author") not in participant_ids:
        raise ValueError("target proposal author is not a configured participant")
    critiques = [row for row in artifacts if isinstance(row, dict)
                 and row.get("kind") == "critique" and row.get("target") == proposal["id"]]
    if len(critiques) > 1:
        raise ValueError("round export must contain exactly one critique of the target proposal")
    dissent = critiques[0] if critiques else None
    if dissent is not None and (dissent.get("round_id") != round_id
                                or dissent.get("author") not in participant_ids
                                or dissent.get("author") == proposal.get("author")):
        raise ValueError("target critique has an invalid round link or participant author")

    if not numeric_claim_present:
        return _result(report_hash, round_id, finding, dissent, None, _dataset_receipt(),
                       outcome="inapplicable", reason="numeric_claim_absent")

    refusal = _claim_error(claim)
    if refusal:
        return _result(report_hash, round_id, finding, dissent, claim,
                       _dataset_receipt(), outcome="refused", reason=refusal)
    if dissent is None:
        if len(participant_ids) > 1:
            raise ValueError("round export is missing a critique of the target proposal")
        return _result(report_hash, round_id, finding, None, claim, _dataset_receipt(),
                       outcome="inapplicable", reason="peer_critique_unavailable")
    dataset, dataset_receipt, dataset_error = _read_dataset(
        corpus_root, trusted_manifest_sha256=trusted_manifest_sha256)
    if dataset_error:
        return _result(report_hash, round_id, finding, dissent, claim,
                       dataset_receipt, outcome="refused", reason=dataset_error)
    assert dataset is not None
    value = claim["reported_value"]
    if value != dataset["computed_value"]:
        return _result(report_hash, round_id, finding, dissent, claim,
                       dataset_receipt, outcome="claim_mismatch", reason="reported_value_differs",
                       computed_value=dataset["computed_value"])
    return _result(report_hash, round_id, finding, dissent, claim,
                   dataset_receipt, outcome="verified_match", reason="reported_value_matches",
                   computed_value=dataset["computed_value"])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Recompute one numeric claim from a simulated round export")
    parser.add_argument("--report", required=True, help="JSON written by commons export")
    source_root = Path(__file__).resolve().parents[2]
    default_corpus = source_root / "corpus"
    if not default_corpus.is_dir():
        default_corpus = Path(__file__).resolve().parent / "resources" / "corpus"
    parser.add_argument("--corpus", default=str(default_corpus),
                        help="local pinned corpus directory")
    args = parser.parse_args(argv)
    try:
        report_bytes = Path(args.report).read_bytes()
        receipt = verify_round_export(report_bytes, Path(args.corpus))
    except (OSError, ValueError) as exc:
        parser.exit(2, f"Error: {exc}\n")
    print(json.dumps(receipt, indent=2, ensure_ascii=False))
    return 0 if receipt["numeric_check"]["outcome"] == "verified_match" else 1


if __name__ == "__main__":
    raise SystemExit(main())
