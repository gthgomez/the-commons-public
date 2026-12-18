"""Reject ambiguous or non-portable values at authority and model boundaries."""
import json


def unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate object keys")
    return result


def loads(raw):
    try:
        value = json.loads(raw, object_pairs_hook=unique_object)
        # JSON can decode unpaired surrogates and nonfinite numbers, including
        # overflow such as 1e999. Neither can travel through the request ledger.
        json.dumps(value, allow_nan=False, ensure_ascii=False).encode("utf-8")
    except (ValueError, RecursionError) as exc:
        raise ValueError("Expected unambiguous, UTF-8 encodable JSON") from exc
    return value
