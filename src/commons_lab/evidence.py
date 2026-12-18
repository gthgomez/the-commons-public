"""Offline check for one registered claim against a pinned corpus.

A citation, a matching checksum, or a model's confidence does not establish
support. This module does not call a model, fetch a URL, or modify the agent
report. It is not a judge of any other claim.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any

CHECK_NAME = "registered_claim_sentence_presence_v1"
REGISTERED_CLAIM = (
    "The described procedure is stable for equal keys, and in the worked example a1 remains before a2."
)
STABILITY_SOURCE = "insertion-sort-stability.md"
CONTRADICTION_SOURCE = "insertion-sort-contradiction.md"
IRRELEVANT_SOURCE = "http-404-note.md"
SUPPORTING_SENTENCES = (
    "The procedure in this note is stable: equal keys keep the relative order they had in the input.",
    "After the procedure, a1 remains before a2.",
)
CONTRADICTING_SENTENCES = (
    "The procedure in this note is not stable: equal keys do not keep their input order.",
    "After the procedure, a2 remains before a1.",
)
MAX_SOURCE_BYTES = 65536
MAX_MANIFEST_BYTES = 65536
CORPUS_MANIFEST_SHA256 = "e5431a9912c1f57968420974eb5e75fd8b7d3fe13036f02addd0536ef2d699a6"
CONTROL_ORDER = ("positive", "irrelevant", "missing", "changed", "contradicted")

_CHECK_PERFORMED = {
    "unsafe_source_path": (
        "The cited path is not a safe relative path inside the corpus. No file outside the corpus was read."
    ),
    "unregistered_claim": (
        "The submitted claim is not the one registered claim this checker can evaluate. Source text was not treated as support."
    ),
    "manifest_missing": "The corpus manifest is missing, so no file was accepted as the pinned source.",
    "manifest_invalid": "The corpus manifest is not a valid pin, so no file text was accepted as evidence.",
    "not_in_corpus": "The cited path is not listed in the pinned corpus manifest, so its text was not accepted as evidence.",
    "source_missing": "The cited path is pinned in the manifest, but the file is absent. No source text was accepted.",
    "source_not_a_file": "The cited path is pinned, but it is not a file. No source text was accepted.",
    "source_changed": (
        "Recomputed SHA-256 and compared it with the pinned manifest. The bytes differ, so the file text was not accepted as evidence for or against the claim."
    ),
    "source_too_large": (
        "The source exceeded the bounded read limit. It was not hashed in full or inspected, so its text was not accepted as evidence."
    ),
    "source_unreadable": (
        "The pinned source could not be read. No source text was accepted as evidence."
    ),
    "source_undecodable": (
        "The file hash matches the pin, but the bytes are not UTF-8 text. They were not accepted as evidence."
    ),
    "inconsistent_statements": (
        "The file hash matches the pin. The file contains both a registered support sentence and a registered contradiction sentence, so it does not decide the claim. The checksum match was not treated as support."
    ),
    "explicit_contradiction": (
        "The file hash matches the pin and the file contains a registered contradiction sentence without a registered support sentence. The checksum match alone was not the result."
    ),
    "statements_supported": (
        "Recomputed SHA-256 and compared it with the pinned manifest. The match establishes file identity only. "
        "The file contains every registered support sentence and no registered contradiction sentence. "
        "A citation, a checksum match, and any model confidence were not treated as proof."
    ),
    "no_decisive_statement": (
        "The file hash matches the pin, but the file does not contain the registered support sentences or the registered contradiction sentences. The checksum match was not treated as support."
    ),
}


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _unsafe_relative(relative: str) -> bool:
    if not isinstance(relative, str) or not relative or len(relative) > 240:
        return True
    if relative != relative.strip() or "\\" in relative or relative.startswith("/") or ":" in relative:
        return True
    parts = relative.split("/")
    return any(part in ("", ".", "..") for part in parts)


def _under(root: Path, candidate: Path) -> bool:
    root_text = os.path.normcase(str(root))
    cand_text = os.path.normcase(str(candidate))
    try:
        return os.path.commonpath((root_text, cand_text)) == root_text
    except ValueError:
        return False


def _record(claim: str, reason: str, *, result: str, inspected: bool, source: dict[str, Any]) -> dict[str, Any]:
    return {
        "schema": "commons-verification/v1",
        "claim": claim,
        "result": result,
        "reason": reason,
        "check": CHECK_NAME,
        "scope": "registered sentence presence",
        "independent_replication": False,
        "check_performed": _CHECK_PERFORMED[reason],
        "content_inspected": inspected,
        "source": source,
    }


def _source(path: str, sha256: str | None, pinned: str | None, origin: str | None,
            locations: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return {
        "path": path,
        "sha256": sha256,
        "pinned_sha256": pinned,
        "origin": origin,
        "locations": locations or [],
    }


def _empty_source(path: str) -> dict[str, Any]:
    return _source(path, None, None, None)


def load_manifest(corpus_root: Path, *, trusted_manifest_sha256: str = CORPUS_MANIFEST_SHA256
                  ) -> tuple[dict[str, dict[str, str]] | None, str | None]:
    root = corpus_root.resolve()
    manifest_path = (root / "manifest.json").resolve()
    if not _under(root, manifest_path):
        return None, "manifest_invalid"
    if not manifest_path.is_file():
        return None, "manifest_missing"
    try:
        with manifest_path.open("rb") as handle:
            manifest_bytes = handle.read(MAX_MANIFEST_BYTES + 1)
        if (len(manifest_bytes) > MAX_MANIFEST_BYTES
                or hashlib.sha256(manifest_bytes).hexdigest() != trusted_manifest_sha256):
            return None, "manifest_invalid"
        payload = json.loads(manifest_bytes.decode("utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None, "manifest_invalid"
    if not isinstance(payload, dict) or payload.get("schema") != "commons-corpus/v1":
        return None, "manifest_invalid"
    rows = payload.get("files")
    if not isinstance(rows, list) or not rows:
        return None, "manifest_invalid"
    index: dict[str, dict[str, str]] = {}
    for row in rows:
        if not isinstance(row, dict):
            return None, "manifest_invalid"
        path = row.get("path")
        digest = row.get("sha256")
        origin = row.get("origin")
        if (not isinstance(path, str) or _unsafe_relative(path) or path in index
                or not isinstance(digest, str) or len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest)
                or not isinstance(origin, str) or not origin.strip()):
            return None, "manifest_invalid"
        index[path] = {"path": path, "sha256": digest, "origin": origin.strip()}
    return index, None


def _locations(text: str) -> list[dict[str, Any]]:
    lines = text.splitlines()
    found = []
    for role, sentences in (("support", SUPPORTING_SENTENCES), ("contradiction", CONTRADICTING_SENTENCES)):
        for sentence in sentences:
            line_number = None
            for index, line in enumerate(lines, start=1):
                # A registered standalone sentence embedded in a negated
                # fragment is no longer that sentence.
                if sentence in re.split(r"(?<=[.!?])\s+", line.strip()):
                    line_number = index
                    break
            found.append({
                "sentence": sentence,
                "role": role,
                "present": line_number is not None,
                "line": line_number,
            })
    return found


def verify_registered_claim(corpus_root: Path, source_relative: str, claim: str, *,
                            trusted_manifest_sha256: str = CORPUS_MANIFEST_SHA256) -> dict[str, Any]:
    """Decide whether one cited file supports the registered claim.

    Returns supported, contradicted, or insufficient_evidence. A matching
    checksum is required before text is read, and it is never sufficient.
    """
    if not isinstance(claim, str):
        claim = ""
    if _unsafe_relative(source_relative):
        return _record(claim, "unsafe_source_path", result="insufficient_evidence", inspected=False,
                       source=_empty_source(source_relative if isinstance(source_relative, str) else ""))
    if claim != REGISTERED_CLAIM:
        return _record(claim, "unregistered_claim", result="insufficient_evidence", inspected=False,
                       source=_empty_source(source_relative))
    index, manifest_error = load_manifest(corpus_root, trusted_manifest_sha256=trusted_manifest_sha256)
    if manifest_error:
        return _record(claim, manifest_error, result="insufficient_evidence", inspected=False,
                       source=_empty_source(source_relative))
    assert index is not None
    pinned = index.get(source_relative)
    root = corpus_root.resolve()
    candidate = (root / source_relative).resolve()
    if not _under(root, candidate):
        return _record(claim, "unsafe_source_path", result="insufficient_evidence", inspected=False,
                       source=_empty_source(source_relative))
    if pinned is None:
        return _record(claim, "not_in_corpus", result="insufficient_evidence", inspected=False,
                       source=_source(source_relative, None, None, None))
    if not candidate.exists():
        return _record(claim, "source_missing", result="insufficient_evidence", inspected=False,
                       source=_source(source_relative, None, pinned["sha256"], pinned["origin"]))
    if not candidate.is_file():
        return _record(claim, "source_not_a_file", result="insufficient_evidence", inspected=False,
                       source=_source(source_relative, None, pinned["sha256"], pinned["origin"]))
    try:
        # Read once, bounded to one byte beyond the inspection limit. The
        # digest and all later text checks use this exact byte buffer.
        with candidate.open("rb") as handle:
            blob = handle.read(MAX_SOURCE_BYTES + 1)
    except OSError:
        return _record(claim, "source_unreadable", result="insufficient_evidence", inspected=False,
                       source=_source(source_relative, None, pinned["sha256"], pinned["origin"]))
    if len(blob) > MAX_SOURCE_BYTES:
        return _record(claim, "source_too_large", result="insufficient_evidence", inspected=False,
                       source=_source(source_relative, None, pinned["sha256"], pinned["origin"]))
    actual = hashlib.sha256(blob).hexdigest()
    if actual != pinned["sha256"]:
        return _record(claim, "source_changed", result="insufficient_evidence", inspected=False,
                       source=_source(source_relative, actual, pinned["sha256"], pinned["origin"]))
    try:
        text = blob.decode("utf-8")
    except UnicodeError:
        return _record(claim, "source_undecodable", result="insufficient_evidence", inspected=False,
                       source=_source(source_relative, actual, pinned["sha256"], pinned["origin"]))
    locations = _locations(text)
    support_present = [item for item in locations if item["role"] == "support" and item["present"]]
    contradiction_present = [item for item in locations if item["role"] == "contradiction" and item["present"]]
    source = _source(source_relative, actual, pinned["sha256"], pinned["origin"], locations)
    if support_present and contradiction_present:
        reason = "inconsistent_statements"
        result = "insufficient_evidence"
    elif contradiction_present and not support_present:
        reason = "explicit_contradiction"
        result = "contradicted"
    elif len(support_present) == len(SUPPORTING_SENTENCES) and not contradiction_present:
        reason = "statements_supported"
        result = "supported"
    else:
        reason = "no_decisive_statement"
        result = "insufficient_evidence"
    return _record(claim, reason, result=result, inspected=True, source=source)


def independent_verification(corpus_root: Path, report_path: Path) -> dict[str, Any]:
    """Verify the report's claim against its first citation without writing the report."""
    before = report_path.read_bytes()
    report = json.loads(before.decode("utf-8"))
    if not isinstance(report, dict):
        raise ValueError("agent report must be a JSON object")
    citations = report.get("citations")
    source = ""
    if isinstance(citations, list) and citations and isinstance(citations[0], dict):
        cited = citations[0].get("path")
        source = cited if isinstance(cited, str) else ""
    claim = report.get("claim") if isinstance(report.get("claim"), str) else ""
    outcome = verify_registered_claim(corpus_root, source, claim)
    after = report_path.read_bytes()
    if after != before:
        raise RuntimeError("agent report bytes changed during verification")
    return {
        "schema": "commons-independent-verification/v1",
        "agent_report_sha256": hashlib.sha256(before).hexdigest(),
        "agent_report_unchanged": True,
        "preserved_agent_report": {
            "author": report.get("author"),
            "claim": report.get("claim"),
            "citations": report.get("citations"),
            "dissent": report.get("dissent"),
            "confidence": report.get("confidence"),
            "verification": report.get("verification"),
        },
        "independent_verification": outcome,
    }


def _corpus_hashes(corpus_root: Path) -> dict[str, str]:
    return {
        name: file_sha256(corpus_root / name)
        for name in (STABILITY_SOURCE, CONTRADICTION_SOURCE, IRRELEVANT_SOURCE)
    }


def run_controls(repo_root: Path) -> dict[str, Any]:
    """Run the positive control and the negative controls without modifying repo_root."""
    corpus = repo_root / "corpus"
    before = _corpus_hashes(corpus)
    results = {
        "positive": verify_registered_claim(corpus, STABILITY_SOURCE, REGISTERED_CLAIM),
        "irrelevant": verify_registered_claim(corpus, IRRELEVANT_SOURCE, REGISTERED_CLAIM),
        "contradicted": verify_registered_claim(corpus, CONTRADICTION_SOURCE, REGISTERED_CLAIM),
    }
    support_still_present = False
    with tempfile.TemporaryDirectory() as temp:
        missing_root = Path(temp) / "missing"
        shutil.copytree(corpus, missing_root)
        (missing_root / STABILITY_SOURCE).unlink()
        results["missing"] = verify_registered_claim(missing_root, STABILITY_SOURCE, REGISTERED_CLAIM)
        changed_root = Path(temp) / "changed"
        shutil.copytree(corpus, changed_root)
        target = changed_root / STABILITY_SOURCE
        target.write_bytes(target.read_bytes() + b"\ntrailing note\n")
        mutated = target.read_text(encoding="utf-8")
        support_still_present = all(sentence in mutated for sentence in SUPPORTING_SENTENCES)
        results["changed"] = verify_registered_claim(changed_root, STABILITY_SOURCE, REGISTERED_CLAIM)
    after = _corpus_hashes(corpus)
    return {
        "results": results,
        "changed_support_text_still_present": support_still_present,
        "corpus_unchanged": before == after,
    }


def control_expectations_met(controls: dict[str, Any]) -> bool:
    results = controls["results"]
    expected = {
        "positive": "supported",
        "irrelevant": "insufficient_evidence",
        "missing": "insufficient_evidence",
        "changed": "insufficient_evidence",
        "contradicted": "contradicted",
    }
    return bool(
        controls["changed_support_text_still_present"]
        and controls["corpus_unchanged"]
        and all(results[name]["result"] == result for name, result in expected.items())
        and results["changed"]["result"] != "supported"
        and results["irrelevant"]["content_inspected"] is True
        and results["changed"]["content_inspected"] is False
        and results["missing"]["content_inspected"] is False
    )


def format_control_lines(controls: dict[str, Any]) -> list[str]:
    lines = []
    for name in CONTROL_ORDER:
        outcome = controls["results"][name]
        lines.append(
            f"{name}: {outcome['result']} reason={outcome['reason']} "
            f"inspected={outcome['content_inspected']} source={outcome['source']['path']} "
            f"sha256={outcome['source']['sha256']} pinned={outcome['source']['pinned_sha256']}"
        )
    lines.append(f"changed_support_text_still_present={controls['changed_support_text_still_present']}")
    lines.append(f"corpus_unchanged={controls['corpus_unchanged']}")
    return lines


def main(argv: list[str] | None = None) -> int:
    del argv
    root = Path(__file__).resolve().parents[2]
    if not (root / "corpus").is_dir():
        root = Path(__file__).resolve().parent / "resources"
    controls = run_controls(root)
    print("\n".join(format_control_lines(controls)))
    return 0 if control_expectations_met(controls) else 1


if __name__ == "__main__":
    raise SystemExit(main())
