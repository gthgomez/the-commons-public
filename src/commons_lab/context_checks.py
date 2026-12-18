"""Literal passage inspection. These checks deliberately cannot prove entailment."""
from __future__ import annotations

import re

_NEGATIVE = re.compile(
    r"\b(?:not|never|untrue|false|no|none|incorrect|den(?:y|ies|ied)|without|cannot|"
    r"refut(?:es|ed)|disput(?:e|ed|es)|reject(?:ed|s)?)\b|n['’]t\b", re.I)
# A line break alone is often a PDF wrap inside a sentence.
_BOUNDARY = re.compile(r"(?<=[.!?])\s+")
_RETRACTION = re.compile(
    r"(?:correction|erratum|retraction|retracted|superseded|withdrawn|"
    r"(?:this|that|it|the previous (?:claim|statement))(?: (?:claim|statement|figure))? "
    r"(?:is|was|has been) (?:false|untrue|wrong|incorrect|retracted|withdrawn|superseded|not true))\b",
    re.I)
_COPY = re.compile(r"\b(?:syndicat(?:ed|ion)|reprint(?:ed)?|mirror(?:ed)?|"
                   r"translated from|translation of|reproduced from)\b", re.I)


def spans(text, phrase):
    """Retain complete sentences and UTF-8 locations for both polarities."""
    if not isinstance(phrase, str) or not phrase.strip():
        return []
    rows = []
    start = byte_start = 0
    for end in [m.end() for m in _BOUNDARY.finditer(text)] + [len(text)]:
        part = text[start:end]
        byte_end = byte_start + len(part.encode())
        if phrase in part:
            retracted = _RETRACTION.match(text, end)
            through = retracted.end() if retracted else end
            rows.append({"start": byte_start, "end": byte_end + len(text[end:through].encode()),
                         "passage": text[start:through],
                         "polarity": "negated" if retracted or _NEGATIVE.search(part) else "located"})
        start, byte_start = end, byte_end
    return rows


def polarity(rows):
    values = {row["polarity"] for row in rows}
    if len(values) > 1:
        return "conflict"
    return next(iter(values), "missing")


def passage_status(text, phrase):
    return polarity(spans(text, phrase))


def lineage(rows):
    """Assess declared evidence families conservatively, even across publishers."""
    def distinct(field):
        return {str(r.get(field) or "").strip().casefold() for r in rows} - {"", "unknown"}
    keys = ("study", "dataset", "document", "sha256")
    counts = {key: len(distinct(key)) for key in keys}
    shared = any(_COPY.search(r.get("text") or "") for r in rows)
    for key in keys:
        known = sum(bool(distinct_value) and distinct_value != "unknown" for distinct_value in
                    (str(r.get(key) or "").strip().casefold() for r in rows))
        shared |= counts[key] < known
    separate = len(rows) >= 2 and not shared and all(n == len(rows) for n in counts.values())
    return {"independent": separate, "status": "shared" if shared else
            "declared distinct" if separate else "unknown", "distinct": counts,
            "basis": "Supplied provenance only. Publication hosts do not establish independence."}
