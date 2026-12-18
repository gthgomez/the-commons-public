"""Qualify preregistered claims using scoped checks and a separate review.

The caller supplies reviewer identities and source trust from the research
ledger. Researcher JSON can describe a claim, source reference, or opinion.
It has no way to register a source, choose a check, or issue a receipt.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from fractions import Fraction
import hashlib
import json
import math
from urllib.parse import urlsplit

from .context_checks import lineage, polarity, spans
from .evidence import MAX_SOURCE_BYTES
from .research_sources import PROVENANCE
from .research_eval import SEVERE_CATEGORIES, byte_span, custody_report
from .study import _id


POLICY_SCHEMA = "commons-qualification-policy/1"
EXPLORATORY_POLICY_SCHEMA = "commons-qualification-policy/2"
POLICY_SCHEMA_V3 = "commons-qualification-policy/3"
RECEIPT_SCHEMA = "commons-bounded-claim-check/1"
RECEIPT_SCHEMA_V2 = "commons-bounded-claim-check/2"
RESULT_SCHEMA = "commons-qualification/1"
RESULT_SCHEMA_V2 = "commons-qualification/2"
DISPOSITIONS = {"supported", "contradicted", "insufficient-evidence", "unresolved"}
MAX_CLAIMS = 32
MAX_VALUES = 10_000
MAX_NUMBER = 10**100
MULTI_SOURCE_KINDS = {"cross-source-text", "corroborated-text"}


def _digest(value):
    content = json.dumps(value, allow_nan=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(content.encode()).hexdigest()


def _text(value, limit=4096):
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _number(value):
    return (type(value) in (int, float) and abs(value) <= MAX_NUMBER
            and (type(value) is int or math.isfinite(value)))


def _value(value):
    return _number(value) or _text(value)


def _path(value):
    return (isinstance(value, list) and len(value) <= 32
            and all(_text(item, 128) or type(item) is int and 0 <= item < MAX_VALUES
                    for item in value))


def _valid_method(method, control):
    if not isinstance(method, dict):
        return False
    kind = method.get("kind")
    if kind == "exact-text":
        return (set(method) == {"kind", "value", "support", "contradiction"}
                and all(_text(method[name]) for name in ("value", "support"))
                and (method["contradiction"] is None or _text(method["contradiction"]))
                and method["contradiction"] != method["support"]
                and _text(control) and control != method["value"])
    if not _number(control) or not _number(method.get("tolerance")) or method["tolerance"] < 0:
        return False
    if kind == "json-ratio":
        return (set(method) == {"kind", "numerator", "denominator", "tolerance"}
                and _path(method["numerator"]) and _path(method["denominator"]))
    return (kind in ("json-number", "json-sum", "json-count")
            and set(method) == {"kind", "path", "tolerance"} and _path(method["path"]))


def _binding(value):
    return (isinstance(value, dict) and set(value) == {"source", "passage"}
            and _id(value["source"]) and _text(value["passage"]))


def _valid_method_v3(method, control):
    """Validate a v3 method. Legacy method kinds remain valid in a v3 policy."""
    if not isinstance(method, dict):
        return False
    kind = method.get("kind")
    if kind == "cross-source-text":
        support = method.get("support")
        contradiction = method.get("contradiction")
        return (set(method) == {"kind", "value", "support", "contradiction"}
                and _text(method.get("value")) and _text(control)
                and control != method["value"]
                and _binding(support) and _binding(contradiction)
                and support["source"] != contradiction["source"]
                and support["passage"] != contradiction["passage"])
    if kind == "corroborated-text":
        support = method.get("support")
        return (set(method) == {"kind", "value", "support"}
                and _text(method.get("value")) and _text(control)
                and control != method["value"]
                and isinstance(support, list) and 2 <= len(support) <= 4
                and all(_binding(row) for row in support)
                and len({row["source"] for row in support}) == len(support))
    return _valid_method(method, control)


def policy_sources(policy):
    """Return every source ID a v3 policy references, including method bindings."""
    ids = set()
    for claim in policy["claims"]:
        ids.add(claim["source"])
        method = claim["method"]
        if method["kind"] == "cross-source-text":
            ids.add(method["support"]["source"])
            ids.add(method["contradiction"]["source"])
        elif method["kind"] == "corroborated-text":
            ids.update(row["source"] for row in method["support"])
    return ids


def public_method(method):
    """Return the method fields a research worker may see.

    Support, contradiction and corroboration passages remain check-owned. The
    worker receives the registered value it must assert and the shape of the
    check, never the hidden passage or the other source's comparison text.
    """
    if method["kind"] in MULTI_SOURCE_KINDS:
        return {"kind": method["kind"], "value": method["value"]}
    return {key: value for key, value in method.items()
            if key not in {"support", "contradiction"}}


def _parse_rows(rows, fields, predicate, describe):
    if not isinstance(rows, list) or len(rows) > MAX_CLAIMS:
        raise ValueError(f"{describe} must be a bounded list")
    seen = set()
    for row in rows:
        if (not isinstance(row, dict) or set(row) != fields or not _id(row["id"])
                or row["id"] in seen or not predicate(row)):
            raise ValueError(f"invalid or duplicate {describe} record")
        seen.add(row["id"])
    return rows


def _parse_policy_v3(policy):
    if (not isinstance(policy, dict) or set(policy) != {"schema", "claims"}
            or policy["schema"] != POLICY_SCHEMA_V3 or not policy["claims"]):
        raise ValueError("a v3 qualification policy must register at least one material claim")
    _parse_rows(policy["claims"], {"id", "statement", "source", "method", "negative_control"},
                lambda row: (_text(row["statement"]) and _id(row["source"])
                             and _valid_method_v3(row["method"], row["negative_control"])),
                "qualification policy")
    for row in policy["claims"]:
        method = row["method"]
        if method["kind"] == "cross-source-text":
            if row["source"] != method["support"]["source"]:
                raise ValueError("cross-source claim source must be its support source")
        elif method["kind"] == "corroborated-text":
            if row["source"] != method["support"][0]["source"]:
                raise ValueError("corroborated claim source must be its first support source")
    return policy


def parse_policy(policy):
    """Validate a registration, with one negative control per required claim.

    ``commons-qualification-policy/2`` is an explicit exploratory profile with
    no preregistered checks. It can never return a qualified receipt; it exists
    so an ordinary investigation can be recorded honestly as unverified rather
    than forcing a fabricated claim into the scientific path.

    ``commons-qualification-policy/3`` adds cross-source contradiction and
    multi-source corroboration while keeping v1/v2 receipt bytes unchanged.
    """
    if isinstance(policy, dict) and policy.get("schema") == POLICY_SCHEMA_V3:
        return _parse_policy_v3(policy)
    if isinstance(policy, dict) and policy.get("schema") == EXPLORATORY_POLICY_SCHEMA:
        if (set(policy) != {"schema", "claims", "profile"}
                or policy.get("profile") != "exploratory" or policy.get("claims") != []):
            raise ValueError("an exploratory policy must declare profile exploratory and no claims")
        return policy
    if (not isinstance(policy, dict) or set(policy) != {"schema", "claims"}
            or policy["schema"] != POLICY_SCHEMA or not policy["claims"]):
        raise ValueError("a qualification policy must register at least one material claim")
    _parse_rows(policy["claims"], {"id", "statement", "source", "method", "negative_control"},
                lambda row: (_text(row["statement"]) and _id(row["source"])
                             and _valid_method(row["method"], row["negative_control"])),
                "qualification policy")
    return policy


def policy_sha256(policy):
    return _digest(parse_policy(policy))


def parse_claims(claims):
    """Validate untrusted claim assertions before retaining worker output."""
    return _parse_rows(claims, {"id", "statement", "source", "asserted"},
                       lambda row: (_text(row["statement"]) and _id(row["source"])
                                    and _value(row["asserted"])), "claim")


def parse_review(review):
    """Validate opinions. Role authorization is supplied by the caller separately."""
    return _parse_rows(review, {"id", "disposition", "quote", "rationale"},
                       lambda row: (isinstance(row["disposition"], str)
                                    and row["disposition"] in DISPOSITIONS
                                    and (row["quote"] == "" or _text(row["quote"]))
                                    and _text(row["rationale"])), "review")


def parse_severe_failures(failures):
    """Validate explicit material validity objections before accepting a review."""
    if not isinstance(failures, (tuple, list)) or len(failures) > MAX_CLAIMS:
        raise ValueError("severe failures must be a bounded list")
    for failure in failures:
        if (not isinstance(failure, dict) or set(failure) != {"category", "rationale"}
                or not isinstance(failure["category"], str) or failure["category"] not in SEVERE_CATEGORIES
                or not _text(failure["rationale"])):
            raise ValueError("invalid severe failure record")
    return list(failures)


def _exact_number(value):
    if _number(value) or isinstance(value, Decimal):
        return Fraction(str(value))
    raise ValueError("dataset field is not a bounded finite number")


def _select(dataset, path):
    value = dataset
    for key in path:
        if not ((isinstance(key, str) and isinstance(value, dict))
                or (type(key) is int and isinstance(value, list))):
            raise ValueError("dataset shape does not match registered path")
        value = value[key]
    return value


def _unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("dataset contains duplicate object keys")
    return result


def _invalid_constant(_token):
    raise ValueError("dataset contains a non-JSON numeric constant")


def _decimal(token):
    if len(token) > 512:
        raise ValueError("dataset number exceeds the input bound")
    try:
        value = Decimal(token)
    except InvalidOperation:
        raise ValueError("dataset number exceeds the input bound") from None
    if not value:
        return Decimal(0)
    if not -400 <= value.adjusted() <= 100 or value.copy_abs() > MAX_NUMBER:
        raise ValueError("dataset number exceeds the input bound")
    return value


def _compute_number(text, method):
    dataset = json.loads(text, object_pairs_hook=_unique_object, parse_constant=_invalid_constant,
                         parse_float=_decimal)
    kind = method["kind"]
    if kind == "json-number":
        return _exact_number(_select(dataset, method["path"]))
    if kind == "json-ratio":
        return (_exact_number(_select(dataset, method["numerator"]))
                / _exact_number(_select(dataset, method["denominator"])))
    values = _select(dataset, method["path"])
    if not isinstance(values, list) or len(values) > MAX_VALUES:
        raise ValueError("dataset field is not a bounded array")
    if kind == "json-count":
        return Fraction(len(values))
    return sum((_exact_number(item) for item in values), Fraction(0))


def _trusted_source(sources, source_id):
    source = sources.get(source_id)
    if not isinstance(source, dict) or source.get("trusted") is not True:
        return None, "source_missing_or_untrusted"
    if not _text(source.get("text"), MAX_SOURCE_BYTES) or not _text(source.get("origin")):
        return None, "invalid_source"
    try:
        origin = urlsplit(source["origin"])
        if origin.scheme != "https" or not origin.hostname or origin.username is not None:
            return None, "invalid_source_origin"
    except ValueError:
        return None, "invalid_source_origin"
    data = source["text"].encode()
    if len(data) > MAX_SOURCE_BYTES:
        return None, "invalid_source"
    artifact = custody_report(data, source_id)
    if artifact.sha256 != source.get("sha256"):
        return None, "damaged_source"
    return artifact, None


def _quote_span(artifact, quote):
    if not quote:
        return None
    encoded = quote.encode()
    start = artifact.original_bytes.find(encoded)
    return None if start < 0 else byte_span(artifact, start, start + len(encoded))


def _check(artifact, method, asserted, control):
    """Return the comparison and matched false-assertion comparison."""
    if method["kind"] == "exact-text":
        supports = method["support"] in artifact.text
        contradicts = (method["contradiction"] is not None
                       and method["contradiction"] in artifact.text)
        if supports == contradicts:
            raise ValueError("registered text evidence is missing or conflicting")
        matches = supports and asserted == method["value"]
        return matches, supports and control == method["value"], {
            "registered_support_found": supports, "registered_contradiction_found": contradicts,
        }
    computed = _compute_number(artifact.text, method)
    tolerance = Fraction(str(method["tolerance"]))
    matches = _number(asserted) and abs(computed - Fraction(str(asserted))) <= tolerance
    false_matches = abs(computed - Fraction(str(control))) <= tolerance
    return matches, false_matches, {"computed_numerator": computed.numerator,
                                    "computed_denominator": computed.denominator}


def _source_binding(source_id, sources, passage=None):
    """Return a receipt binding, its error, and the custody artifact."""
    artifact, source_error = _trusted_source(sources, source_id)
    if source_error:
        return None, source_error, None
    source = sources[source_id]
    row = {"source": source_id, "artifact_id": artifact.artifact_id,
           "sha256": artifact.sha256, "byte_length": artifact.byte_length,
           "origin": source["origin"], "origin_status": source.get("origin_status"),
           "trust": "caller_admitted"}
    if passage is not None:
        encoded = passage.encode()
        start = artifact.original_bytes.find(encoded)
        row["passage_sha256"] = hashlib.sha256(encoded).hexdigest()
        row["passage_found"] = start >= 0
        if start >= 0:
            row["byte_span"] = byte_span(artifact, start, start + len(encoded))
    return row, None, artifact


def _primary_source(binding):
    return {key: binding[key] for key in
            ("artifact_id", "sha256", "byte_length", "origin", "origin_status", "trust")}


def _multi_source_base(requirement, claim, policy_digest, evidence, primary):
    return {
        "schema": RECEIPT_SCHEMA_V2,
        "policy_sha256": policy_digest,
        "claim_sha256": _digest(claim),
        "scope": requirement["statement"],
        "method": requirement["method"],
        "source": _primary_source(primary),
        "evidence": evidence,
        "review_quote_span": None,
    }


def _qualified_cross_source(requirement, claim, review, sources, independent, policy_digest):
    method = requirement["method"]
    support, error, support_artifact = _source_binding(
        method["support"]["source"], sources, method["support"]["passage"])
    if error:
        return {"id": requirement["id"], "required": True, "claim": claim, "review": review,
                "disposition": "insufficient-evidence", "reason": error, "receipt": None}
    contradiction, error, _ = _source_binding(
        method["contradiction"]["source"], sources, method["contradiction"]["passage"])
    if error:
        return {"id": requirement["id"], "required": True, "claim": claim, "review": review,
                "disposition": "insufficient-evidence",
                "reason": f"contradiction_{error}", "receipt": None}
    receipt = _multi_source_base(requirement, claim, policy_digest,
                                 [support, contradiction], support)
    support_found = support["passage_found"]
    contradiction_found = contradiction["passage_found"]
    receipt["conflict"] = {"support_found": support_found,
                           "contradiction_found": contradiction_found}
    matches = support_found and claim["asserted"] == method["value"]
    control_matches = support_found and requirement["negative_control"] == method["value"]
    receipt["outcome"] = "matched" if matches else "mismatched"
    receipt["negative_control"] = {"asserted": requirement["negative_control"],
                                   "outcome": "matched" if control_matches else "rejected"}
    result = {"id": requirement["id"], "required": True, "claim": claim, "review": review,
              "disposition": "unresolved", "receipt": receipt}
    if control_matches:
        return {**result, "reason": "negative_control_not_rejected"}
    if support_found and contradiction_found:
        return {**result, "disposition": "unresolved", "reason": "registered_evidence_conflict"}
    if contradiction_found:
        return {**result, "disposition": "contradicted",
                "reason": "registered_contradiction_found"}
    if not support_found:
        return {**result, "disposition": "insufficient-evidence",
                "reason": "registered_support_missing"}
    if claim["asserted"] != method["value"]:
        return {**result, "disposition": "unresolved",
                "reason": "assertion_not_registered_value"}
    if not independent:
        return {**result, "reason": "independent_review_required"}
    quote_span = _quote_span(support_artifact, review["quote"]) if review else None
    receipt["review_quote_span"] = quote_span
    if not review or not quote_span or not quote_span["quote"].strip():
        return {**result, "disposition": "insufficient-evidence",
                "reason": "review_source_quote_missing"}
    if method["support"]["passage"] not in review["quote"]:
        return {**result, "disposition": "insufficient-evidence",
                "reason": "review_quote_outside_registered_passage"}
    if review["disposition"] != "supported":
        return {**result, "reason": "independent_review_did_not_find_support"}
    return {**result, "disposition": "supported",
            "reason": "registered_check_and_review_agree"}


def _qualified_corroborated(requirement, claim, review, sources, independent, policy_digest, historical):
    method = requirement["method"]
    rows, artifacts = [], []
    for binding in method["support"]:
        row, error, artifact = _source_binding(binding["source"], sources, binding["passage"])
        if error:
            return {"id": requirement["id"], "required": True, "claim": claim,
                    "review": review, "disposition": "insufficient-evidence",
                    "reason": error, "receipt": None}
        rows.append(row)
        artifacts.append(artifact)
    receipt = _multi_source_base(requirement, claim, policy_digest, rows, rows[0])
    hashes = {row["sha256"] for row in rows}
    if historical:
        # Reconstruct the pre-context proxy only to compare saved records.
        hosts = {urlsplit(row["origin"]).hostname.lower() for row in rows}
        family = {"independent": len(hashes) == len(rows) and len(hosts) == len(rows)}
    else:
        family = lineage([sources[row["source"]] for row in rows])
    independent_lineage = family["independent"]
    receipt["lineage"] = {
        "sha256s": sorted(hashes),
        "origins": sorted({row["origin"] for row in rows}),
        **family,
    }
    all_found = all(row["passage_found"] for row in rows)
    matches = all_found and claim["asserted"] == method["value"]
    control_matches = all_found and requirement["negative_control"] == method["value"]
    receipt["outcome"] = "matched" if matches else "mismatched"
    receipt["negative_control"] = {"asserted": requirement["negative_control"],
                                   "outcome": "matched" if control_matches else "rejected"}
    result = {"id": requirement["id"], "required": True, "claim": claim, "review": review,
              "disposition": "unresolved", "receipt": receipt}
    if control_matches:
        return {**result, "reason": "negative_control_not_rejected"}
    if not all_found:
        return {**result, "disposition": "insufficient-evidence",
                "reason": "registered_support_missing"}
    if not independent_lineage:
        return {**result, "disposition": "insufficient-evidence",
                "reason": "corroboration_not_independent"}
    if claim["asserted"] != method["value"]:
        return {**result, "disposition": "unresolved",
                "reason": "assertion_not_registered_value"}
    if not independent:
        return {**result, "reason": "independent_review_required"}
    quote_span = None
    for row, artifact, binding in zip(rows, artifacts, method["support"]):
        span = _quote_span(artifact, review["quote"]) if review else None
        if span and binding["passage"] in review["quote"]:
            quote_span = span
            break
    receipt["review_quote_span"] = quote_span
    if not review or not quote_span or not quote_span["quote"].strip():
        return {**result, "disposition": "insufficient-evidence",
                "reason": "review_source_quote_missing"}
    if review["disposition"] != "supported":
        return {**result, "reason": "independent_review_did_not_find_support"}
    return {**result, "disposition": "supported",
            "reason": "registered_check_and_review_agree"}


def _qualified_multi_source(requirement, claim, review, sources, independent, policy_digest, historical):
    if requirement["method"]["kind"] == "cross-source-text":
        return _qualified_cross_source(requirement, claim, review, sources,
                                       independent, policy_digest)
    return _qualified_corroborated(requirement, claim, review, sources,
                                   independent, policy_digest, historical)


def _qualified_claim(requirement, claim, review, sources, independent, policy_digest, historical):
    result = {"id": requirement["id"], "required": True, "claim": claim, "review": review,
              "disposition": "unresolved", "receipt": None}
    if claim is None:
        return {**result, "reason": "material_claim_missing"}
    method = requirement["method"]
    value_in_scope = (_text(claim["asserted"])
                      if method["kind"] in {"exact-text", "cross-source-text", "corroborated-text"}
                      else _number(claim["asserted"]))
    if not value_in_scope or any(claim[field] != requirement[field] for field in ("source", "statement")):
        return {**result, "reason": "claim_outside_registered_scope"}
    if method["kind"] in MULTI_SOURCE_KINDS:
        return _qualified_multi_source(requirement, claim, review, sources,
                                       independent, policy_digest, historical)
    artifact, source_error = _trusted_source(sources, requirement["source"])
    if source_error:
        return {**result, "disposition": "insufficient-evidence", "reason": source_error}
    source = sources[requirement["source"]]
    quote_span = _quote_span(artifact, review["quote"]) if review else None
    receipt = {
        "schema": RECEIPT_SCHEMA,
        "policy_sha256": policy_digest,
        "claim_sha256": _digest(claim),
        "scope": requirement["statement"],
        "method": method,
        "source": {"artifact_id": artifact.artifact_id, "sha256": artifact.sha256,
                   "byte_length": artifact.byte_length, "origin": source["origin"],
                   "origin_status": source.get("origin_status"), "trust": "caller_admitted"},
        "review_quote_span": quote_span,
    }
    result["receipt"] = receipt
    try:
        matches, false_matches, computation = _check(artifact, method, claim["asserted"],
                                                      requirement["negative_control"])
    except (ValueError, IndexError, KeyError, ZeroDivisionError, RecursionError):
        receipt["outcome"] = "inconclusive"
        return {**result, "disposition": "insufficient-evidence", "reason": "registered_check_inapplicable"}
    receipt.update(computation)
    receipt["outcome"] = "matched" if matches else "mismatched"
    receipt["negative_control"] = {"asserted": requirement["negative_control"],
                                   "outcome": "matched" if false_matches else "rejected"}
    if false_matches:
        return {**result, "reason": "negative_control_not_rejected"}
    if not matches:
        if method["kind"] == "exact-text":
            # A source can support the registered claim while the investigator
            # asserted a quotation or a different normalized value. That is an
            # unresolved assertion, not evidence that the claim is false.
            if receipt.get("registered_contradiction_found") and not receipt.get("registered_support_found"):
                return {**result, "disposition": "contradicted", "reason": "registered_contradiction_found"}
            if receipt.get("registered_support_found"):
                return {**result, "disposition": "unresolved", "reason": "assertion_not_registered_value"}
            return {**result, "disposition": "insufficient-evidence", "reason": "registered_support_missing"}
        return {**result, "disposition": "contradicted", "reason": "registered_check_disagrees"}
    if not independent:
        return {**result, "reason": "independent_review_required"}
    if not review or not quote_span or not quote_span["quote"].strip():
        return {**result, "disposition": "insufficient-evidence", "reason": "review_source_quote_missing"}
    if method["kind"] == "exact-text" and method["support"] not in review["quote"]:
        return {**result, "disposition": "insufficient-evidence", "reason": "review_quote_outside_registered_passage"}
    if review["disposition"] != "supported":
        return {**result, "reason": "independent_review_did_not_find_support"}
    return {**result, "disposition": "supported", "reason": "registered_check_and_review_agree"}


def _assess(policy, sources, claims, review, *, investigator, reviewer, historical,
            expected_policy_sha256=None, severe_failures=()):
    """Qualify only the registered scope. Score calculation is a separate operation.

    Each ``sources`` record comes from the caller's trusted evidence ledger and
    carries ``origin``, ``sha256``, ``text``, and an explicit ``trusted`` decision.
    The investigator and reviewer are the caller's assignment identities. A new
    reviewer context provides independent review here; it is not evidence that
    the model's training, priors, or inference hardware differ.
    """
    policy_digest = policy_sha256(policy)
    v3 = policy.get("schema") == POLICY_SCHEMA_V3
    if expected_policy_sha256 is not None and policy_digest != expected_policy_sha256:
        raise ValueError("qualification policy differs from the registered policy")
    if (not isinstance(sources, dict) or not _id(investigator)
            or reviewer is not None and not _id(reviewer)):
        raise ValueError("qualification needs admitted sources and assignment identities")
    independent = reviewer is not None and investigator != reviewer
    assertions = {row["id"]: row for row in parse_claims(claims)}
    opinions = {row["id"]: row for row in parse_review(review)}
    severe_failures = parse_severe_failures(severe_failures)
    rows = []
    for requirement in policy["claims"]:
        claim_id = requirement["id"]
        row = _qualified_claim(requirement, assertions.pop(claim_id, None), opinions.get(claim_id),
                               sources, independent, policy_digest, historical)
        rows.append(row if historical else _context(row, requirement, sources))
    blocked = (bool(severe_failures) and independent
               or any(row["disposition"] == "contradicted" for row in rows))
    exploratory = not policy["claims"]
    complete = bool(rows) and all(row["disposition"] == "supported" for row in rows)
    rows.extend({"id": claim_id, "required": False, "claim": claim, "review": opinions.get(claim_id),
                 "disposition": "unresolved", "reason": "claim_not_registered", "receipt": None}
                for claim_id, claim in assertions.items())
    if v3:
        for row in rows:
            if not row["required"]:
                row["relation"] = "unresolved"
                row["evidence_class"] = "model_assertion"
                continue
            row["relation"] = {
                "supported": "supports", "contradicted": "contradicts",
                "insufficient-evidence": "irrelevant", "unresolved": "unresolved",
            }[row["disposition"]]
            row["evidence_class"] = {
                "supported": "scoped_source_support",
                "contradicted": "scoped_source_contradiction",
                "insufficient-evidence": "unknown",
                "unresolved": "unresolved",
            }[row["disposition"]]
    adjudicated = {row["id"] for row in rows}
    result = {
        "schema": RESULT_SCHEMA_V2 if v3 else RESULT_SCHEMA,
        "scope": "no_registered_claims" if exploratory else "registered_claims_only",
        "policy_sha256": policy_digest,
        "status": "blocked" if blocked else "qualified" if complete else "unqualified",
        "investigator": investigator,
        "reviewer": reviewer,
        "independent_review": independent,
        "claims": rows,
        "severe_failures": severe_failures,
        "unmatched_reviews": [row for claim_id, row in opinions.items() if claim_id not in adjudicated],
    }
    if not historical:
        result["assessment_version"] = "context/1"
        result["review_basis"] = "separate_assignment" if independent else "none"
        result["independent_replication"] = False
        result["material_scope"] = {
            "registered": len(policy["claims"]),
            "missing": [row["id"] for row in rows if row["claim"] is None],
            "unregistered": sorted(assertions),
            "all_structured_claims_supported": complete and not assertions and not blocked,
            "free_prose_checked": False,
        }
    if v3:
        registered = [row for row in rows if row["required"]]
        result["coverage"] = {
            "registered_claims": len(registered),
            "assertions_present": sum(row["claim"] is not None for row in registered),
            "receipts": sum(row["receipt"] is not None for row in registered),
            "supported": sum(row["disposition"] == "supported" for row in registered),
            "contradicted": sum(row["disposition"] == "contradicted" for row in registered),
            "insufficient": sum(row["disposition"] == "insufficient-evidence" for row in registered),
            "unresolved": sum(row["disposition"] == "unresolved" for row in registered),
            "independent_source_claims": sum(
                bool(row["receipt"] and row["receipt"].get("lineage", {}).get("independent"))
                for row in registered),
        }
    if exploratory:
        # Policy/2 is a new profile; v1 result bytes remain unchanged for
        # backward-compatible receipt reproduction and archive restore.
        result.update({"exploratory": True, "reason": "no_registered_claims"})
    return result


def _context(row, requirement, sources):
    """Enrich current receipts. A located phrase can never override negation."""
    receipt = row["receipt"]
    if receipt is None:
        return row
    method = requirement["method"]
    kind = method["kind"]
    if kind == "exact-text":
        bindings = [(requirement["source"], method["support"])]
        if method["contradiction"]:
            bindings.append((requirement["source"], method["contradiction"]))
    elif kind == "cross-source-text":
        bindings = [(method[k]["source"], method[k]["passage"])
                    for k in ("support", "contradiction")]
    elif kind == "corroborated-text":
        bindings = [(b["source"], b["passage"]) for b in method["support"]]
    else:
        receipt["check_scope"] = "reproduced_calculation"
        receipt["calculation_completed"] = "computed_numerator" in receipt
        return row
    receipt["check_scope"] = "registered_passage_and_review"
    if "negative_control" in receipt:
        receipt["negative_control"]["scope"] = "registered_value_difference_only"
    context = []
    for name, phrase in bindings:
        source = sources[name]
        mentions = spans(source["text"], phrase)
        # A full, negatively worded registered sentence can itself be the
        # expected evidence. Do not discard the surrounding negative when
        # the registered text is only a fragment of a longer sentence.
        exact = bool(mentions) and all(m["passage"].strip() == phrase.strip() for m in mentions)
        context.append({
            "source": name, "sha256": source["sha256"], "host": urlsplit(source["origin"]).hostname,
            **{k: source.get(k) for k in PROVENANCE},
            "located": phrase in source["text"], "context": polarity(mentions),
            "whole_sentence": exact,
            "first_sentence_bytes": [mentions[0]["start"], mentions[0]["end"]] if mentions else None,
        })
    receipt["passages"] = context
    # The registered contrary passage can occur outside its expected binding,
    # for example in a correction appended to the original supporting source.
    if kind == "cross-source-text":
        support, contrary = bindings
        if ((row["disposition"] == "supported" and contrary[1] in sources[support[0]]["text"])
                or (row["disposition"] == "contradicted" and support[1] in sources[contrary[0]]["text"])):
            receipt["outcome"] = "inconclusive"
            return {**row, "disposition": "unresolved", "reason": "conflict_in_registered_source"}
    if row["disposition"] in {"supported", "contradicted"} and any(
            b["located"] and b["context"] != "located" and not b["whole_sentence"] for b in context):
        receipt["outcome"] = "inconclusive"
        return {**row, "disposition": "unresolved", "reason": "passage_context_requires_review"}
    return row


def qualify(policy, sources, claims, review, *, investigator, reviewer, expected_policy_sha256=None,
            severe_failures=()):
    """Check current evidence. The assigned reviewer may have seen the proposal."""
    return _assess(policy, sources, claims, review, investigator=investigator, reviewer=reviewer,
                   expected_policy_sha256=expected_policy_sha256, severe_failures=severe_failures,
                   historical=False)


def reconstruction_packet(question, sources, source_ids):
    """Create an answer-free reconstruction task from explicitly selected evidence.

    The caller supplies a neutral question. No plan, proposed answer, registered
    passage, answer key, report or review is attached.
    """
    if not _text(question) or not isinstance(source_ids, list) or not 1 <= len(source_ids) <= 8:
        raise ValueError("select a question and bounded evidence")
    documents = {}
    for source_id in source_ids:
        if not _id(source_id) or source_id in documents:
            raise ValueError("invalid reconstruction source")
        artifact, error = _trusted_source(sources, source_id)
        if error:
            raise ValueError(error)
        documents[source_id] = {"text": artifact.text, "sha256": artifact.sha256}
    return {"schema": "commons-reconstruction/1", "question": question, "sources": documents}
