"""Versioned, local investigations with a durable boundary before independent checks."""
from __future__ import annotations

from contextlib import closing, contextmanager
from datetime import datetime, timezone
import csv
import hashlib
import io
import json
import math
from pathlib import Path
import re
import sqlite3
from tempfile import TemporaryDirectory
from uuid import uuid4
from zipfile import ZipFile, ZIP_DEFLATED

from . import analysis
from .context_checks import lineage, spans
from .research_sources import inspect_local


def _json(value):
    return json.dumps(value, ensure_ascii=True, allow_nan=False, sort_keys=True, separators=(",", ":"))


def _digest(value):
    return hashlib.sha256(_json(value).encode()).hexdigest()


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _spec(source, choices):
    return {"schema": analysis.SPEC_SCHEMA, "id": "rate-comparison", "version": 1,
            "title": "Rate comparison at fixed denominator shares",
            "inputs": [{"id": "observations", "format": "csv", "path": "observations.csv",
                        "origin": "Supplied snapshot", "license": "Owner permission required",
                        "sha256": source["sha256"]}],
            "operations": [{**choices, "op": "csv.standardized_rate", "id": "rates",
                            "input": "observations"}], "outputs": ["rates"]}


def _calculate(source, choices):
    spec = _spec(source, choices)
    with TemporaryDirectory() as folder:
        base = Path(folder)
        (base / "observations.csv").write_bytes(source["text"].encode())
        analysis.run_spec(spec, base, base / "out")
        # Retain canonical decimals verbatim through JSON and SQLite round trips.
        result, receipt = [(base / "out" / name).read_text(encoding="utf-8")
                           for name in ("result.json", "receipt.json")]
        return {"spec": spec, "result": result, "receipt": receipt,
                "rates": json.loads(result)["outputs"]["rates"]}


def independent_check(text, method, rates):
    """Reconstruct directly from the raw snapshot with SQL, no primary table or outputs as inputs."""
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE obs(k TEXT,t TEXT,n REAL,d REAL)")
        reader = csv.DictReader(io.StringIO(text, newline=""), strict=True)
        db.executemany("INSERT INTO obs VALUES(?,?,?,?)", (
            (r[method["group"]], r[method["period"]], float(r[method["numerator"]]),
             float(r[method["denominator"]])) for r in reader))
        rows = db.execute("SELECT rowid,k,t,n,d FROM obs ORDER BY rowid").fetchall()
        order = (method["baseline"], method["comparison"])
        totals = dict(db.execute("SELECT t,sum(n)/sum(d) FROM obs GROUP BY t"))
        grouped = db.execute("""WITH g AS (SELECT k,t,sum(n)/sum(d) AS r,sum(d) AS w
                               FROM obs GROUP BY k,t)
                            SELECT a.k,a.r,b.r,a.w,b.w FROM g a JOIN g b USING(k)
                            WHERE a.t=? AND b.t=? ORDER BY a.k""", order).fetchall()
    fixed = math.fsum(r[2] * r[3] for r in grouped) / math.fsum(r[3] for r in grouped)
    expected = [totals[order[0]], totals[order[1]], fixed]
    reported = [rates["baseline"]["rate"], rates["comparison"]["rate"], rates["standardized"]]
    if [g["key"] for g in rates["groups"]] != [r[0] for r in grouped]:
        raise ValueError("Independent key alignment failed.")
    for (_, a, b, wa, wb), group in zip(grouped, rates["groups"], strict=True):
        expected.extend([a, b, wa / math.fsum(r[3] for r in grouped),
                         wb / math.fsum(r[4] for r in grouped)])
        reported.extend([group["baseline"]["rate"], group["comparison"]["rate"],
                         group["weight"], group["new_weight"]])
    before, after = totals[order[0]], totals[order[1]]
    expected.extend([fixed - before, after - fixed])
    reported.extend([rates["within"], rates["mix"]])
    reversal = all((b - a) * (after - before) < 0 for _, a, b, _, _ in grouped)
    if (rates["reversal"] is not reversal or rates["weight_basis"] != "baseline denominator shares"
            or rates["unit"] != method["numerator_unit"] + " per " + method["denominator_unit"]):
        raise ValueError("Independent comparison disagrees on direction, units or weight basis.")
    for group in [rates, *rates["groups"]]:
        for label, period in zip(("baseline", "comparison"), order):
            selected = [r for r in rows if r[2] == period and (group is rates or r[1] == group["key"])]
            point = group[label]
            if point["rows"] != [r[0] for r in selected]:
                raise ValueError("Incorrect source row references.")
            expected.extend([math.fsum(r[3] for r in selected), math.fsum(r[4] for r in selected)])
            reported.extend([point["numerator"], point["denominator"]])

    def same(a, b):
        return (type(b) in (int, float) and math.isfinite(a) and math.isfinite(b)
                and math.isclose(a, b, rel_tol=1e-11, abs_tol=1e-14))
    if not all(same(a, b) for a, b in zip(expected, reported, strict=True)):
        raise ValueError("The independent calculation disagrees. Inspect the source and method.")
    alternative = rates["aggregate_as_standardized"]
    if alternative not in ("coincides", "rejected") or (alternative == "coincides") != same(fixed, after):
        raise ValueError("The comparison to the unweighted alternative is unresolved at this precision.")
    controls = [b + max(1, abs(b)) for b in reported]
    if any(same(a, b) for a, b in zip(expected, controls)):
        raise ValueError("Wrong-answer control was accepted.")
    return {"method": "SQLite sums, keyed self-join and independent weighting",
            "values": expected, "status": "reproduced", "wrong_answers_rejected": controls,
            "tolerance": "relative 1e-11, absolute 1e-14", "independent_observation": False}


def _inspect(sources, method):
    phrase = method.get("phrase")
    contrary = method.get("opposing", "")
    if (not isinstance(phrase, str) or not 1 <= len(phrase.strip()) <= 500 or
            not isinstance(contrary, str) or len(contrary) > 500 or phrase == contrary):
        raise ValueError("Enter a phrase and, optionally, a different opposing passage.")
    matches = []
    for source in sources:
        matches.append({"sha256": source["sha256"], "spans": spans(source["text"], phrase),
                        "opposing": spans(source["text"], contrary)})
    statuses = {r["polarity"] for match in matches for r in match["spans"]}
    opposing = any(s["polarity"] == "located" for m in matches for s in m["opposing"])
    conflict = "located" in statuses and ("negated" in statuses or opposing)
    return {"matches": matches, "lineage": lineage(sources), "conflict": conflict,
            "conclusion": "Unresolved", "scope": "Literal passages and possible negation only"}


@contextmanager
def _database(root, write=False, *, create=False):
    path = Path(root) / "workbench.sqlite"
    if not create and not path.is_file():
        raise ValueError("Investigation unavailable.")
    mode = "rwc" if create else "rw" if write else "ro"
    uri = path.resolve().as_uri() + "?mode=" + mode
    with closing(sqlite3.connect(uri, uri=True, timeout=5)) as db, db:
        db.execute("PRAGMA trusted_schema=OFF")
        if write:
            db.execute("BEGIN IMMEDIATE")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version == 0 and create:
            db.execute("CREATE TABLE investigations(id TEXT PRIMARY KEY,body TEXT NOT NULL)")
            db.execute("PRAGMA user_version=1")
            # Even a rejected initial computation must leave a valid, empty workspace.
            db.commit()
            db.execute("BEGIN IMMEDIATE")
        elif version != 1:
            raise ValueError("Unsupported workbench database.")
        yield db


def _read(db, key):
    row = db.execute("SELECT body FROM investigations WHERE id=?", (key,)).fetchone()
    if not row:
        raise ValueError("Investigation unavailable.")
    item = json.loads(row[0])
    _validate(key, item)
    return item


def _identity(item):
    fields = ("schema", "question", "draft", "revision", "kind", "method", "sources", "parent", "planning")
    return "local-" + _digest({**{k: item[k] for k in fields}, "version": 0,
                              "events": [], "check": None})[:24]


def _validate(key, item):
    if (not re.fullmatch(r"local-[a-f0-9]{24}", key) or item["id"] != key
            or item["schema"] != "commons-local/1" or item["state"] not in
            ("calculated", "paused", "complete", "stopped")
            or key != _identity(item)
            or type(item["version"]) is not int or item["version"] != len(item["events"])
            or not 1 <= len(item["sources"]) <= 5
            or item["digest"] != _digest({k: v for k, v in item.items() if k != "digest"})):
        raise ValueError("Invalid investigation or digest.")
    actions = [(e["action"], e["state"]) for e in item["events"]]
    expected = [("Calculated", "calculated")]
    if item["kind"] == "rates":
        if len(actions) > 1 and actions[1][0] == "pause":
            expected.append(("pause", "paused"))
        if item["state"] in ("complete", "stopped"):
            expected.append(("check" if item["state"] == "complete" else "stop", item["state"]))
    elif item["kind"] == "passages":
        expected = [("Inspected passages", "complete")]
    checked = item["kind"] == "rates" and item["state"] == "complete"
    if (actions != expected or item["state"] != expected[-1][1]
            or checked != (item["check"] is not None)):
        raise ValueError("Invalid transition or check record.")
    for source in item["sources"]:
        if inspect_local(source, source) != source:
            raise ValueError("A frozen input has changed. Create a correction.")


def _changed(parent, sources):
    # Provenance, duplicate multiplicity, additions and removals can all affect a claim.
    from collections import Counter
    old = Counter(_digest(r) for r in parent["sources"])
    new = Counter(_digest(r) for r in sources)
    return sorted(((old-new)+(new-old)).elements())


def validate_database(db):
    if db.execute("PRAGMA user_version").fetchone()[0] != 1:
        raise ValueError("Unsupported workbench schema.")
    try:
        for key, raw in db.execute("SELECT id,body FROM investigations"):
            item = json.loads(raw)
            _validate(key, item)
            parent_id = item.get("parent")
            if parent_id and parent_id.startswith("local-"):
                parent = _read(db, parent_id)
                if key == parent_id:
                    raise ValueError("Invalid local ancestry.")
                originals = {row["sha256"] for row in item["sources"]}
                changed = [r["sha256"] for r in parent["sources"] if r["sha256"] not in originals]
                if "change_basis" in item:
                    if item["change_basis"] != "evidence-multiset/1":
                        raise ValueError("Invalid evidence comparison method.")
                    changed = _changed(parent, item["sources"])
                hashes = {parent["digest"]}
                for version in range(1, parent["version"]):
                    events = parent["events"][:version]
                    old = {k: v for k, v in parent.items() if k != "digest"}
                    old.update(version=version, events=events, state=events[-1]["state"], check=None)
                    hashes.add(_digest(old))
                if item.get("changed") != changed or item.get("parent_digest") not in hashes:
                    raise ValueError("Invalid correction or parent version.")
            if item["kind"] == "rates":
                source = item["sources"][0]
                result = _calculate(source, item["method"])
                for field in ("spec", "result", "rates"):
                    if result[field] != item["analysis"][field]:
                        raise ValueError("Result mismatch during restore.")
                old = json.loads(item["analysis"]["receipt"])
                new = json.loads(result["receipt"])
                for key_name in ("python_implementation", "python_version"):
                    if not isinstance(old["environment"][key_name], str) or not old["environment"][key_name]:
                        raise ValueError("Invalid receipt environment.")
                    old["environment"].pop(key_name)
                    new["environment"].pop(key_name)
                if _json(old) != _json(new):
                    raise ValueError("Receipt mismatch during restore.")
                if item["state"] == "complete" and item["check"] != independent_check(
                        source["text"], item["method"], result["rates"]):
                    raise ValueError("Check mismatch during restore.")
            elif item["kind"] != "passages" or item["analysis"] != _inspect(item["sources"], item["method"]):
                raise ValueError("Passage mismatch during restore.")
    except (KeyError, TypeError, AttributeError, IndexError, sqlite3.Error, RecursionError) as exc:
        raise ValueError("Invalid investigation schema.") from exc


def _save(db, item, event):
    item["version"] += 1
    item["events"].append({"at": _now(), "action": event, "state": item["state"]})
    item.pop("digest", None)
    item["digest"] = _digest(item)
    db.execute("INSERT OR REPLACE INTO investigations VALUES(?,?)", (item["id"], _json(item)))
    return item


def create(root, draft, request):
    """Idempotently execute an explicitly selected, local-only method."""
    if (type(request.get("version")) is not int or request.get("version") != draft["version"]
            or draft.get("project_id")):
        raise ValueError("The draft changed. Reload to review it.")
    selected = request.get("indices")
    if (not isinstance(selected, list) or not 1 <= len(selected) <= 5 or
            any(type(i) is not int or not 0 <= i < len(draft["attachments"]) for i in selected)
            or len(set(selected)) != len(selected)):
        raise ValueError("Select valid source material.")
    meta = request.get("provenance", [{} for _ in selected])
    if not isinstance(meta, list) or len(meta) != len(selected) or not all(isinstance(v, dict) for v in meta):
        raise ValueError("Each source needs its own provenance.")
    sources = [inspect_local(draft["attachments"][i], m) for i, m in zip(selected, meta)]
    kind, method = request.get("kind"), request.get("method")
    if not isinstance(method, dict):
        raise ValueError("Select a method.")
    item = {"schema": "commons-local/1", "question": draft["question"], "draft": draft["id"],
            "revision": draft["version"], "kind": kind, "method": method, "sources": sources,
            "parent": draft.get("parent"), "version": 0, "events": [], "check": None,
            "planning": request.get("_history", [])}
    key = item["id"] = _identity(item)
    with _database(root, True, create=True) as db:
        if db.execute("SELECT 1 FROM investigations WHERE id=?", (key,)).fetchone():
            return _read(db, key)
        item["instance"] = uuid4().hex
        if kind == "rates" and len(sources) == 1 and sources[0]["format"] == "csv":
            item["analysis"] = _calculate(sources[0], method)
            item["state"] = "calculated"
        elif kind == "passages" and set(method) <= {"phrase", "opposing"}:
            item["analysis"] = _inspect(sources, method)
            item["state"] = "complete"
        else:
            raise ValueError("Choose one CSV for a rate comparison, or inspect text passages.")
        if item["parent"] and item["parent"].startswith("local-"):
            parent = _read(db, item["parent"])
            item["parent_digest"] = parent["digest"]
            item["change_basis"] = "evidence-multiset/1"
            item["changed"] = _changed(parent, sources)
        return _save(db, item, "Calculated" if kind == "rates" else "Inspected passages")


def act(root, key, action, version, digest):
    with _database(root, True) as db:
        item = _read(db, key)
        if (type(version) is not int or item["version"] != version or item["digest"] != digest
                or item["state"] in ("complete", "stopped")):
            raise ValueError("This check has changed. Reload the saved result.")
        if action == "pause" and item["state"] == "calculated":
            item["state"] = "paused"
        elif action == "stop":
            item["state"] = "stopped"
        elif action == "check":
            item["check"] = independent_check(item["sources"][0]["text"], item["method"],
                                               item["analysis"]["rates"])
            item["state"] = "complete"
        else:
            raise ValueError("Action unavailable.")
        return _save(db, item, action)


def get(root, key):
    with _database(root) as db:
        return _read(db, key)


def remove(root, key, digest):
    """Remove one reviewed record, without orphaning a local correction."""
    with _database(root, True) as db:
        item = _read(db, key)
        if item["digest"] != digest:
            raise ValueError("Reload and confirm the current investigation.")
        for path in (Path(root) / "drafts").glob("*.json"):
            if json.loads(path.read_bytes()).get("parent") == key:
                raise ValueError("A follow-up draft or project still references this result.")
        if db.execute("SELECT 1 FROM investigations WHERE json_extract(body,'$.parent')=?", (key,)).fetchone():
            raise ValueError("A local branch still references this record. Review its history first.")
        db.execute("PRAGMA secure_delete=ON")
        db.execute("DELETE FROM investigations WHERE id=?", (key,))
    return {"deleted": key}


def related(root, key):
    """Discover branches by their explicit parent only. Do not copy sibling material."""
    with _database(root) as db:
        parent = _read(db, key)
        rows = db.execute("""SELECT id, json_extract(body,'$.state'), json_extract(body,'$.changed'),
                            json_extract(body,'$.parent_digest'), json_extract(body,'$.events[0].at')
                            FROM investigations WHERE json_extract(body,'$.parent')=? ORDER BY 5 DESC""", (key,))
        return [{"id": child, "state": state, "created": created,
                 "recheck": bool(_changed(parent, _read(db, child)["sources"])),
                 "parent_updated": parent["digest"] != digest}
                for child, state, changed, digest, created in rows]


def list_local(root, query="", offset=0, limit=25):
    if not (Path(root) / "workbench.sqlite").exists():
        return {"items": [], "more": False}
    with _database(root) as db:
        # Project only non-sensitive summaries. Raw files never enter a cross-project search.
        rows = db.execute("""SELECT id,json_extract(body,'$.question'),json_extract(body,'$.state'),
                         json_extract(body,'$.kind'),json_extract(body,'$.parent'),
                         json_extract(body,'$.events[#-1].at'),json_extract(body,'$.changed')
                         FROM investigations WHERE instr(lower(json_extract(body,'$.question')),lower(?))>0
                         ORDER BY 6 DESC,id LIMIT ? OFFSET ?""", (query, limit + 1, offset)).fetchall()
    keys = ("id", "question", "state", "kind", "parent", "updated_at", "changed")
    items = [dict(zip(keys, r)) for r in rows[:limit]]
    for item in items:
        item["changed"] = json.loads(item["changed"] or "[]")
    return {"items": items, "more": len(rows) > limit}


def brief(item):
    """Share by allowlist. Omit all free text, identities, paths and file metadata."""
    lines = ["# Research brief", "", "Redacted copy. Names, question and raw evidence omitted.",
             "Group numbers follow sorted keys. Row numbers exclude the header.", ""]
    if item["kind"] == "rates":
        result = item["analysis"]["rates"]
        lines += ["Output per denominator unit, with the original measurement labels withheld.", ""]
        for i, row in enumerate([result, *result["groups"]]):
            label = f"Group {i}" if i else "Combined"
            a, b = row["baseline"], row["comparison"]
            lines.append(f"- {label} {a['rate']} → {b['rate']} (rows {a['rows']} → {b['rows']})")
        lines += ["", f"At the initial shares the new rate is {result['standardized']}. "
                  f"Within-group change {result['within']:+g}, composition change {result['mix']:+g}.",
                  "Causation unresolved. Compare matched groups with measured exposure and pre-trends.",
                  "Separate SQL calculation agreed." if item["check"] else "Independent check outstanding."]
    else:
        a = item["analysis"]
        lines += [f"Examined {len(a['matches'])} documents for literal passages.",
                  "Possible conflicting evidence." if a["conflict"] else "No verified inference.",
                  "Unresolved. Recheck context and source provenance before relying on this claim."]
    return "\n".join(lines) + "\n"


def dossier(item):
    """Contains selected raw inputs. Caller must obtain explicit redistribution permission."""
    # Remote identities and local profile fingerprints never travel with a dossier.
    public = {k: v for k, v in item.items() if k not in {"planning", "digest"}}
    public["planning"] = [{k: r.get(k) for k in ("stage", "outcome", "version", "charge", "usage", "digest")}
                          for r in item.get("planning", [])]
    public["schema"] = "commons-replication/1"
    public["private_record_sha256"] = item["digest"]
    files = {"investigation.json": _json(public).encode(), "brief.md": brief(item).encode()}
    if item["kind"] == "rates":
        files["observations.csv"] = item["sources"][0]["text"].encode()
        files["spec.json"] = _json(item["analysis"]["spec"]).encode()
        for name in ("receipt", "result"):
            files[name + ".json"] = item["analysis"][name].encode()
        files["REPLAY.txt"] = (
            "From this folder with The Commons installed, run\n"
            "python -m commons_lab.analysis verify spec.json receipt.json --root . --result result.json\n"
            "For another Python version, run the following and compare result.json by SHA-256.\n"
            "python -m commons_lab.analysis run spec.json --root . --out replay\n").encode()
    files["SHA256SUMS"] = "".join(f"{hashlib.sha256(data).hexdigest()}  {name}\n"
                                  for name, data in files.items()).encode()
    buffer = io.BytesIO()
    with ZipFile(buffer, "w", ZIP_DEFLATED) as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return buffer.getvalue()
