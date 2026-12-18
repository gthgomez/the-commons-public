"""Import explicitly staged research records without sending provider requests."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from .providers import Generated
from .schema import Researcher, validate_artifact


def _digest(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _read_object(path: Path, limit: int) -> tuple[bytes, dict]:
    try:
        with path.open("rb") as stream:
            raw = stream.read(limit + 1)
        if len(raw) > limit:
            raise ValueError("record exceeds import limit")
        record = json.loads(raw.decode("utf-8"))
        if not isinstance(record, dict):
            raise ValueError("record must be an object")
    except (OSError, ValueError):
        raise ValueError(f"cannot read portable record {path.name}") from None
    return raw, record


class PortableBroker:
    """Read one operator-supplied envelope when the runtime requests its phase."""

    def __init__(self, root: str, charter: str):
        self.root = Path(root)
        raw, manifest = _read_object(self.root / "study.json", 8192)
        self.study = manifest.get("study")
        if (manifest.get("schema") != "commons-study/v1"
                or not isinstance(self.study, str) or not self.study.strip() or len(self.study) > 128
                or manifest.get("charter_sha256") != _digest(charter.encode("utf-8"))):
            raise ValueError("study manifest does not match the registered charter")
        self.identity = _digest(raw)

    def generate(self, researcher: Researcher, kind: str, prompt: str, *, web_search: bool = False) -> Generated:
        if web_search:
            raise ValueError("portable imports cannot use web search")
        path = self.root / f"{researcher.id}.{kind}.json"
        raw, record = _read_object(path, 128_000)
        original = record.get("original")
        if (record.get("schema") != "commons-record/v1" or record.get("study") != self.study
                or record.get("author") != researcher.id or record.get("model") != researcher.model
                or record.get("phase") != kind or not isinstance(original, str) or not original.strip()
                or not isinstance(record.get("artifact"), dict)):
            raise ValueError(f"portable record does not match the requested study, participant, or phase: {path.name}")
        try:
            commitment = _digest(original.encode("utf-8"))
        except UnicodeError:
            raise ValueError(f"portable record does not contain valid UTF-8 text: {path.name}") from None
        if record.get("original_sha256") != commitment:
            raise ValueError(f"portable record does not match its original commitment: {path.name}")
        return Generated(validate_artifact(kind, record["artifact"]), {}, {
            "kind": "portable_import", "study": self.study, "declared_model": researcher.model,
            "original": original, "original_sha256": commitment, "envelope_sha256": _digest(raw),
            "basis": record.get("basis"),
        })
