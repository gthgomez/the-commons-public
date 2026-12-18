"""Small, strict schemas for model-generated public research artifacts."""
from __future__ import annotations
from dataclasses import dataclass
from typing import Any
import json
import re

from . import strict_json


class InvalidResearchArtifact(ValueError):
    """Output was malformed or did not meet minimum evidence requirements."""


@dataclass(frozen=True)
class Researcher:
    id: str
    name: str
    model: str
    perspective: str


def load_config(path: str) -> tuple[str, list[Researcher]]:
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    charter = data.get("charter")
    if not isinstance(charter, str) or not charter.strip():
        raise ValueError("config must specify a nonempty charter")
    rows = data.get("researchers")
    if not isinstance(rows, list) or not rows:
        raise ValueError("config must contain at least one researcher")
    agents = []
    for row in rows:
        values = [row.get(k) for k in ("id", "name", "model", "perspective")]
        if not all(isinstance(v, str) and v.strip() for v in values):
            raise ValueError("each researcher needs id, name, model and perspective")
        if not re.fullmatch(r"[a-z0-9_-]{1,32}", row["id"]):
            raise ValueError(f"invalid researcher id: {row['id']!r}")
        agents.append(Researcher(*values))
    if len({a.id for a in agents}) != len(agents):
        raise ValueError("researcher ids must be unique")
    return charter, agents


def parse_json_response(raw: str) -> dict[str, Any]:
    """Accept a JSON object or a single fenced JSON object; never silently invent fields."""
    content = raw.strip()
    fenced = re.fullmatch(r"```(?:json)?\s*\n(.*?)\n```", content, re.DOTALL | re.IGNORECASE)
    if fenced:
        content = fenced.group(1)
    try:
        result = strict_json.loads(content)
    except ValueError as exc:
        raise InvalidResearchArtifact("model did not produce unambiguous JSON") from exc
    if not isinstance(result, dict):
        raise InvalidResearchArtifact("model output must be a JSON object")
    return result


def _required_str(payload: dict[str, Any], name: str, max_len: int = 10000) -> str:
    value = payload.get(name)
    if not isinstance(value, str) or not value.strip() or len(value) > max_len:
        raise InvalidResearchArtifact(f"{name} must be a nonempty string up to {max_len} characters")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise InvalidResearchArtifact(f"{name} must be valid UTF-8") from None
    return value.strip()


def validate_artifact(kind: str, payload: dict[str, Any]) -> dict[str, Any]:
    if kind == "proposal":
        required = ["title", "question", "hypothesis", "why_worthy", "falsification_test", "next_step"]
        for field in required:
            _required_str(payload, field, 2500)
        # No externally-generated claim or URL is classified as verified.
        result = {key: payload[key].strip() for key in required}
        if "search_query" in payload:
            result["search_query"] = _required_str(payload, "search_query", 240)
        return result
    if kind == "critique":
        required = ["strongest_objection", "missing_evidence", "discriminating_test", "alternative_explanation"]
        for field in required:
            _required_str(payload, field, 2500)
        return {key: payload[key].strip() for key in required}
    if kind == "finding":
        required = ["summary", "method", "result", "limitations", "next_question"]
        for field in required:
            _required_str(payload, field, 5000)
        sources = payload.get("sources", [])
        if not isinstance(sources, list) or len(sources) > 12:
            raise InvalidResearchArtifact("sources must be a list with at most 12 entries")
        clean_sources = []
        for source in sources:
            if not isinstance(source, dict):
                raise InvalidResearchArtifact("sources entries must be objects")
            url = _required_str(source, "url", 2000)
            claim = _required_str(source, "supports", 2500)
            if not url.startswith(("https://", "http://")):
                raise InvalidResearchArtifact("source URLs must be absolute http(s) URLs")
            clean_sources.append({"url": url, "supports": claim, "verification": "agent_reported_unchecked"})
        optional = {}
        if "stance" in payload:
            if payload["stance"] not in ("supports", "rejects", "unresolved", "abstain"):
                raise InvalidResearchArtifact("invalid stance")
            optional["stance"] = payload["stance"]
        if "citations" in payload:
            optional["citations"] = packet_citations(payload["citations"])
        return {**{key: payload[key].strip() for key in required}, **optional, "sources": clean_sources,
                "verification": "unverified_agent_report"}
    raise ValueError(f"unknown artifact type: {kind}")

def packet_citations(citations):
    """Only the reference itself is model-supplied. No status or location is accepted."""
    if not isinstance(citations, list) or len(citations) > 12:
        raise InvalidResearchArtifact("expected at most 12 packet citations")
    clean = []
    for row in citations:
        if not isinstance(row, dict):
            raise InvalidResearchArtifact("expected a packet citation")
        clean.append({"claim": _required_str(row, "claim", 1000),
                      "source": _required_str(row, "source", 32),
                      "quote": _required_str(row, "quote", 2000)})
    return clean
