"""Replay an exported source dossier locally without authority to fetch anything."""
import argparse
import base64
import hashlib
from pathlib import Path
from urllib.parse import parse_qs

from . import strict_json
from .discovery_documents import candidates, extract, metadata_text, passages
from .discovery_transport import LIMIT, TYPES, endpoint
from .research_sources import _parse_url


def reproduce(record, raw):
    if (record["parser"] != "commons-discovery/1" or not 1 <= len(raw) <= LIMIT
            or hashlib.sha256(raw).hexdigest() != record["raw_sha256"]):
        raise ValueError("Unknown parser or original digest mismatch.")
    _parse_url(record["url"])
    if record["mime"] in TYPES["crossref"]:
        params = parse_qs(_parse_url(record["origin"]).query, max_num_fields=2)
        if endpoint("crossref", params["query"][0]) != record["origin"]:
            raise ValueError("Metadata endpoint mismatch.")
        lead = next((row for row in candidates("crossref", raw)[0]
                     if row["url"] == record["url"]), None)
        if not lead or any(record[k] != v for k, v in lead.items()):
            raise ValueError("Metadata mismatch.")
        text = metadata_text(lead)
    else:
        if record["origin"] != record["url"]:
            raise ValueError("Article origin mismatch.")
        meta, text = extract(record["mime"], raw)
        if any(record[key] != value for key, value in meta.items()):
            raise ValueError("Extracted article metadata mismatch.")
    parts, _ = passages(text)
    expected = "\n".join(parts)
    if (record["passages"] != parts or record["text"] != expected
            or hashlib.sha256(expected.encode()).hexdigest() != record["sha256"]):
        raise ValueError("Reproduced passages differ from the dossier.")
    return record["sha256"]


def verify(data):
    if len(data) > 10_000_000:
        raise ValueError("Oversized dossier.")
    try:
        dossier = strict_json.loads(data)
        if (dossier["schema"] != "commons-snapshots/1" or not isinstance(dossier["sources"], list)
                or not 1 <= len(dossier["sources"]) <= 5):
            raise ValueError("Invalid source dossier.")
        return [reproduce(r, base64.b64decode(r["raw_base64"], validate=True)) for r in dossier["sources"]]
    except (AttributeError, TypeError, IndexError, KeyError, AssertionError) as exc:
        raise ValueError("Invalid source record.") from exc


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", type=Path)
    args = parser.parse_args()
    try:
        with args.file.open("rb") as stream:
            digests = verify(stream.read(10_000_001))
    except (ValueError, OSError):
        parser.error("Reproduction failed. Check the private dossier and PDF sandbox availability.")
    print("Reproduced text SHA-256 values. This does not certify authorship or truth.")
    print(*digests, sep="\n")


if __name__ == "__main__":
    main()
