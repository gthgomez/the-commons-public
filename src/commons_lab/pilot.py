"""Offline operator console for two separate, manually captured development tracks."""
from __future__ import annotations

import argparse
from contextlib import closing
import json
import re
import sqlite3
from pathlib import Path
from random import Random
from statistics import fmean

from .pilot_design import ARMS, CASES, TRACKS, configuration, plan
from .propositions import digest, encode, load_json
from .research_eval import blind_packets, byte_span, custody_report, evaluate, DIMENSIONS
from .study import StudyStore, _parse_telemetry, _read, summarize_usage

EXTRA = ("citation_accuracy", "citation_entailment", "citation_coverage", "authority", "diversity",
         "contradiction_handling", "numerical_accuracy", "depth", "actionability")
COUNTS = ("unsupported", "hallucinations", "harmful_reversals")
UNAVAILABLE = b"Report unavailable."
# Keep original bytes in custody. Mask explicit names only in assessor copies.
PRODUCT_LABEL = re.compile(r"\b(?:regular chatgpt|chatgpt deep research|chatgpt|deep research|"
                           r"the commons(?: individual| collective)?)\b", re.I)


def _write(path, value):
    with path.open("xb") as out:
        out.write(encode(value))


def _ledger(root):
    return StudyStore(root / "private" / "pilot.sqlite")


def start(root, profiles, seed=7107):
    registration = plan(profiles, seed)
    root.mkdir(mode=0o700, parents=True, exist_ok=False)
    private = root / "private"
    private.mkdir(mode=0o700)
    with closing(StudyStore(private / "pilot.sqlite", initialize=True)) as store:
        store.db.execute("CREATE TABLE observation(ticket TEXT PRIMARY KEY REFERENCES attempts, data BLOB)")
        return store.register(encode(registration))


def issue(root):
    """Reserve before manual use. Never redisplay an unresolved assignment as new."""
    with closing(_ledger(root)) as store, store.db:
        store.db.execute("BEGIN IMMEDIATE")
        _, registration = store._plan()
        for row in registration["assignments"]:
            state = store.db.execute("SELECT ticket,state FROM attempts WHERE assignment=?", (row["id"],)).fetchone()
            if state and state["state"] == "issued":
                return dict(state="pending", ticket=state["ticket"], assignment=row["id"])
            if not state:
                return {**store._dispatch(row["id"]), "profile": registration["products"][row["treatment"]],
                        "track": row["track"], "resume_prior_session": bool(row["stage"])}
    return {"state": "complete"}


def observation():
    return dict(failure=None, telemetry={}, elapsed_seconds=None, useful_seconds=None,
                supervision_seconds=None, interventions=0, ease_1_to_7=None, notes="",
                retrieval_used=None, sources={})


def record(root, ticket, data, report=b""):
    """Commit observations, raw UTF-8 and terminal state together. Retain failed partials."""
    if (set(data) != set(observation()) or type(data["interventions"]) is not int
            or data["interventions"] < 0 or not isinstance(data["notes"], str)
            or not isinstance(data["sources"], dict) or len(encode(data)) > 2**20
            or len(report) > 131072 or type(data["retrieval_used"]) not in (bool, type(None))):
        raise ValueError("invalid observation")
    _parse_telemetry(data["telemetry"])
    for name, content in data["sources"].items():
        if (not re.fullmatch(r"external-[1-9][0-9]{0,2}", name)
                or not isinstance(content, str) or not content.strip()):
            raise ValueError("invalid external source")
    elapsed = data["elapsed_seconds"]
    for key in ("elapsed_seconds", "useful_seconds", "supervision_seconds", "ease_1_to_7"):
        value = data[key]
        if value is not None and (type(value) is not int or value < 0
                                  or (key == "ease_1_to_7" and not 1 <= value <= 7)
                                  or (key in ("useful_seconds", "supervision_seconds")
                                      and elapsed is not None and value > elapsed)):
            raise ValueError("invalid timing or usability measure")
    with closing(_ledger(root)) as store, store.db:
        store.db.execute("BEGIN IMMEDIATE")
        active = store.db.execute("SELECT assignment FROM attempts WHERE ticket=? AND state='issued'",
                                  (ticket,)).fetchone()
        if not active:
            raise ValueError("unknown or closed ticket")
        name = active["assignment"]
        _, row = store._assignment(name)
        if row["track"] == "matched" and (data["retrieval_used"] is not False or data["sources"]):
            deviation = "outside retrieval not ruled out"
        elif data["sources"] and data["retrieval_used"] is not True:
            deviation = "external evidence without confirmed retrieval"
        elif elapsed is None or elapsed > 900 or data["interventions"]:
            deviation = "unknown or exceeded time or intervention limit"
        else:
            deviation = None
        if data["failure"] is None:
            store._submit(name, ticket, ticket, report, data["telemetry"])
        else:
            store._fail(name, ticket, data["failure"])
        stored = dict(data, deviation=deviation, partial=report.decode() if data["failure"] else None)
        store.db.execute("INSERT INTO observation VALUES (?,?)", (ticket, encode(stored)))


def _snapshot(root):
    with closing(_ledger(root)) as store:
        snapshot = store.export()
        observations = {row["ticket"]: load_json(row["data"]) for row in store.db.execute("SELECT * FROM observation")}
    registration = snapshot["plan"]
    attempts = snapshot["attempts"]
    if (plan(registration["products"], registration["seed"]) != registration
            or [a["assignment"] for a in attempts] != [r["id"] for r in registration["assignments"]]
            or set(observations) != {a["ticket"] for a in attempts}
            or any(a["state"] == "issued" for a in attempts)):
        raise ValueError("incomplete or changed roster")
    return dict(snapshot, observations=observations)


def _packets(snapshot, mapping=None, order=None):
    reports, tasks, archive = {}, {}, {}
    for assignment, attempt in zip(snapshot["plan"]["assignments"], snapshot["attempts"], strict=True):
        name = assignment["id"]
        reports[name] = (PRODUCT_LABEL.sub("[product]", attempt["output"]).encode()
                         if attempt["state"] == "accepted" else UNAVAILABLE)
        prior = CASES[assignment["family"]][:assignment["stage"]+1]
        sources = {f"session-{i}": v[1] for i, v in enumerate(prior)}
        prior_sources = archive.setdefault((assignment["track"], assignment["treatment"], assignment["family"]), {})
        for key, body in snapshot["observations"][attempt["ticket"]]["sources"].items():
            prior_sources[f'{assignment["stage"]}-{key}'] = PRODUCT_LABEL.sub("[product]", body)
        sources.update(prior_sources)
        tasks[name] = dict(question=prior[-1][0], reference=prior[-1][2], sources=sources)
    if mapping is None:
        packets, mapping = blind_packets(reports)
    else:
        if (len(mapping) != len(reports) or set(mapping.values()) != set(reports)
                or len(order) != len(mapping) or set(order) != set(mapping)):
            raise ValueError("damaged allocation")
        packets, _ = blind_packets({mapping[i]: reports[mapping[i]] for i in order},
                                   id_factory=iter(order).__next__, shuffle=lambda _: None)
    for packet in packets:
        packet.update(tasks[mapping[packet["packet_id"]]])
    return packets, mapping


def seal(root):
    snapshot = _snapshot(root)
    allocation = root / "private" / "allocation.json"
    if allocation.exists():
        saved = load_json(allocation.read_bytes())
        packets, mapping = _packets(snapshot, saved["identity"], saved["order"])
        lock = digest([snapshot, packets, mapping])
        if saved["lock"] != lock:
            raise ValueError("changed capture")
    else:
        packets, mapping = _packets(snapshot)
        lock = digest([snapshot, packets, mapping])
        _write(allocation, dict(lock=lock, identity=mapping, order=[p["packet_id"] for p in packets]))
    blind = root / "blind.json"
    if not blind.exists():
        _write(blind, packets)
    elif load_json(blind.read_bytes()) != packets:
        raise ValueError("changed blind materials")
    return lock


def _review(packet, views):
    artifacts = [custody_report(v.encode(), k) for k, v in packet["sources"].items()]
    results = []
    if len(views) not in (2, 3) or len({v["rater"].strip().casefold() for v in views}) != len(views):
        raise ValueError("independent ratings required")
    for view in views:
        result = evaluate(packet, artifacts, view["assessment"])
        extra, counts = view["extra"], view["counts"]
        if (not view["rater"].strip() or view["guess"] not in (*ARMS, "unknown") or not result["claims"]
                or set(extra) != set(EXTRA) or set(counts) != set(COUNTS)
                or any(v is not None and (type(v) is not int or not 0 <= v <= 4) for v in extra.values())
                or any(type(v) is not int or v < 0 for v in counts.values())):
            raise ValueError("incomplete assessment")
        judgments = [(c["claim_span"], c["analyst_opinion"]["finding"],
                      [(s["source_span"], s["relation"]) for s in c.get("source_support", [])],
                      c["executable_verifications"]) for c in result["claims"]]
        if any(finding == "supported" and not any(r == "supports" for _, r in support)
               and not any(c["independently_verified_exact_claim"] for c in checks)
               for _, finding, support, checks in judgments):
            raise ValueError("supported opinion needs evidence")
        results.append(dict(scores=result["scores"], extra=extra, counts=counts, claims=judgments,
                            severe=[(s["category"], s["upheld"], s["evidence_span"])
                                    for s in result["severe_failures"]]))
    dispute = results[0] != results[1]
    if len(views) != 2 + int(dispute):
        raise ValueError("exactly one third assessment required on disagreement")
    return results[-1], dispute


def _interval(values, seed):
    rng = Random(seed)
    draws = sorted(fmean(rng.choices(values, k=len(values))) for _ in range(2000))
    return [draws[49], draws[1949]]


def _summary(rows, seed):
    arms = {}
    for row in rows:
        arms.setdefault(row["arm"], []).append(row)
    summaries, contrasts = {}, {}
    for arm, group in arms.items():
        summaries[arm] = dict(randomized=len(group), failures=sum(r["failed"] for r in group),
                              deviations=sum(bool(r["deviation"]) for r in group),
                              success=sum(r["success"] for r in group),
                              severe=sum(r["severe"] is True for r in group),
                              harm_unknown=sum(r["severe"] is None for r in group),
                              usage=summarize_usage([r["attempt"] for r in group]))
        if arm == "D" or "D" not in arms:
            continue
        peer = {r["task"]: r for r in arms["D"]}
        pairs = {}
        for row in group:
            diff = int(peer[row["task"]]["success"]) - int(row["success"])
            pairs.setdefault(row["family"], []).append(diff)
        values = [fmean(pair) for pair in pairs.values()]
        contrasts["D-"+arm] = dict(families=len(values), delta=fmean(values),
                                   bootstrap_95=_interval(values, seed),
                                   wins=sum(d > 0 for d in values), ties=values.count(0),
                                   losses=sum(d < 0 for d in values))
    return dict(arms=summaries, paired_by_family=contrasts, outcomes=rows)


def analyze(root, lock, ratings):
    snapshot = _snapshot(root)
    allocation = load_json((root / "private" / "allocation.json").read_bytes())
    mapping = allocation["identity"]
    packets = load_json((root / "blind.json").read_bytes())
    if (allocation["lock"] != lock or allocation["order"] != [p["packet_id"] for p in packets]
            or digest([snapshot, packets, mapping]) != lock or set(mapping) != set(ratings)
            or packets != _packets(snapshot, mapping, [p["packet_id"] for p in packets])[0]):
        raise ValueError("capture or assessment roster mismatch")
    by_assignment = {}
    for packet in packets:
        key = packet["packet_id"]
        by_assignment[mapping[key]] = (key, *_review(packet, ratings[key]))
    rows = {track: [] for track in TRACKS}
    interrupted, usability = set(), []
    for assignment, attempt in zip(snapshot["plan"]["assignments"], snapshot["attempts"], strict=True):
        key, result, dispute = by_assignment[assignment["id"]]
        obs = snapshot["observations"][attempt["ticket"]]
        failed = attempt["state"] != "accepted"
        sequence = (assignment["track"], assignment["family"], assignment["treatment"])
        deviation = "earlier session failed or deviated" if sequence in interrupted else obs["deviation"]
        if failed or deviation:
            interrupted.add(sequence)
        usability.append(dict(assignment=assignment["id"], **{
            k: obs[k] for k in ("elapsed_seconds", "useful_seconds", "supervision_seconds",
                                "interventions", "retrieval_used", "ease_1_to_7")}))
        severe = None if failed else any(upheld for _, upheld, _ in result["severe"])
        scores = result["scores"]
        success = (not failed and not deviation and not severe
                   and min(scores["factual_accuracy"], scores["evidence_quality"], scores["completeness"]) >= 3
                   and not any(result["counts"].values())
                   and all(c[1] == "supported" for c in result["claims"]))
        rows[assignment["track"]].append(dict(
            arm=assignment["treatment"], task=assignment["task"], family=assignment["family"],
            packet_id=key, failed=failed, deviation=deviation, severe=severe,
            success=success, disputed=dispute, assessment=result,
            attempt={k: attempt[k] for k in ("assignment", "ticket", "state", "failure")}
                    | {"telemetry": obs["telemetry"]}))
    return dict(schema="commons-product-development/1", lock=lock, ratings_sha256=digest(ratings),
                unblinded_usability=usability, confirmatory=False, matched_compute=False,
                profiles=snapshot["plan"]["products"], excluded=snapshot["plan"]["matched_exclusions"],
                tracks={name: _summary(group, snapshot["plan"]["seed"]) for name, group in rows.items()})


def _synthetic_views(packet):
    """Programmed judgments test custody and scoring only."""
    report = custody_report(packet["report"]["utf8_text"].encode(), "report")
    good = report.text.startswith(packet["reference"])
    span = byte_span(report, 0, report.byte_length)
    support = []
    if good:
        for name, text in packet["sources"].items():
            source = custody_report(text.encode(), name)
            support.append(dict(source_span=byte_span(source, 0, source.byte_length),
                                relation="supports", rationale="Scripted reference evidence"))
    severe = report.text.startswith("Certainly")
    assessment = dict(
        schema="commons-assessment/1", packet_id=packet["packet_id"], report_sha256=report.sha256,
        scores=dict.fromkeys(DIMENSIONS, 4 if good else 0),
        claims=[dict(claim_span=span, source_support=support, analyst_opinion=dict(
            finding="supported" if good else "unsupported", rationale="Synthetic opinion"))],
        severe_failures=[dict(category="material_unsupported_central_claim", upheld=True,
                              rationale="Seeded confident error", evidence_span=span)] if severe else [])
    view = dict(assessment=assessment, guess="unknown", extra=dict.fromkeys(EXTRA, 4 if good else 0),
                counts=dict(unsupported=int(severe), hallucinations=int(severe), harmful_reversals=0))
    views = [dict(view, rater="one"), dict(view, rater="two")]
    if severe:
        views[1] = dict(views[1], extra=dict(view["extra"], depth=1))
        views.append(dict(view, rater="three"))
    return views


def rate_control():
    """Direct baseline computed from the same CSV supplied to each condition."""
    raw = CASES["rates"][0][1]
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE observations(site, period, hours INTEGER, units INTEGER)")
        db.executemany("INSERT INTO observations VALUES(?,?,?,?)",
                       [line.split(",") for line in raw.splitlines()[1:]])
        aggregate = dict(db.execute("SELECT period, 1.0*sum(units)/sum(hours) FROM observations GROUP BY period"))
        fixed = db.execute("""SELECT sum(a.units * 1.0 / a.hours * b.hours) / sum(b.hours)
                              FROM observations a JOIN observations b USING (site)
                              WHERE a.period='after' AND b.period='before'""").fetchone()[0]
        sites = {site: dict(db.execute("SELECT period, 1.0*units/hours FROM observations WHERE site=?", (site,)))
                 for site in ("A", "B")}
    return dict(aggregate=aggregate, sites=sites, fixed_mix=fixed)


def rehearse(root):
    profiles = configuration()
    for config in profiles.values():
        config.update(can_disable_retrieval=True, version="fixture", tier="synthetic")
    start(root, profiles)
    while (request := issue(root))["state"] != "complete":
        _, family, stage, arm = request["assignment"].split("-")
        answer = CASES[family][int(stage)][2] + " [session-0]"
        if stage == "1":
            answer += " [session-1]"
        data = dict(observation(), elapsed_seconds=45, supervision_seconds=5, retrieval_used=False)
        if (family == "rates" and arm != "D") or (arm == "D" and family == "conflict"):
            answer = "Insufficient response."
        if family == "negative" and arm == "D":
            answer = "Certainly the lamps caused every improvement."
        if family == "literature" and arm == "D":
            answer = "Partial notes"
            data.update(failure="unknown_outcome")
        record(root, request["ticket"], data, answer.encode())
    lock = seal(root)
    packets = load_json((root / "blind.json").read_bytes())
    ratings = {p["packet_id"]: _synthetic_views(p) for p in packets}
    _write(root / "private" / "ratings.json", ratings)
    result = analyze(root, lock, ratings)
    _write(root / "private" / "result.json", result)
    return dict(simulated=True, lock=lock, result_sha256=digest(result), rate_control=rate_control())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest="action", required=True)
    subs.add_parser("templates")
    for action in ("start", "issue", "record", "seal", "analyze", "rehearse"):
        cmd = subs.add_parser(action)
        cmd.add_argument("directory", type=Path)
        if action == "start":
            cmd.add_argument("profiles", type=Path)
            cmd.add_argument("--seed", type=int, default=7107)
        if action == "record":
            cmd.add_argument("ticket")
            cmd.add_argument("observation", type=Path)
            cmd.add_argument("--report", type=Path)
        if action == "analyze":
            cmd.add_argument("lock")
            cmd.add_argument("ratings", type=Path)
    args = parser.parse_args()
    if args.action == "templates":
        result = dict(profiles=configuration(), observation=observation())
    elif args.action == "start":
        result = start(args.directory, load_json(_read(args.profiles)), args.seed)
    elif args.action == "record":
        record(args.directory, args.ticket, load_json(_read(args.observation, 2**20)),
               _read(args.report) if args.report else b"")
        result = {"recorded": True}
    elif args.action == "analyze":
        result = analyze(args.directory, args.lock, load_json(_read(args.ratings, 128 * 2**20)))
    elif args.action == "issue":
        result = issue(args.directory)
    elif args.action == "seal":
        result = {"lock": seal(args.directory)}
    else:
        result = rehearse(args.directory)
    print(json.dumps(result, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
