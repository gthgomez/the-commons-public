"""Finite certificate contracts. Never execute supplied text."""
from hashlib import sha256

from .schema import digest, encode, parse, require

VERIFIERS = {"distance-bitset/1": "candidate/1", "pairwise-set/1": "reference/1"}


def bitset_check(marks, limit=55, minimum=9):
    """Check each translated bit set of positions for repeated differences."""
    if (type(limit) is not int or not 0 <= limit <= 10000 or type(minimum) is not int
            or minimum < 1 or type(marks) is not list or not minimum <= len(marks) <= limit + 1
            or any(type(x) is not int or not 0 <= x <= limit for x in marks)
            or marks[0] != 0 or sorted(set(marks)) != marks):
        return False
    positions = sum(1 << v for v in marks)
    return all((positions & (positions >> gap)).bit_count() <= 1 for gap in range(1, limit + 1))


def packet(state, option):
    """Serialize only the prespecified finite scientific inputs, never a source record."""
    require(option["scope"] == state.start["scope"] == "length-55"
            and state.start["target"] == 9, "unregistered task")
    seeds = [key for key in option["needs"] if key in {"seedB", "seedD"}]
    require(len(seeds) == 1 and seeds[0] in state.usable, "unavailable seed")
    seed = state.artifacts[seeds[0]]
    content = seed["content"].encode()
    marks = parse(content)
    require(seed["scope"] == option["scope"] and seed["verified"] and seed["authorized"]
            and sha256(content).hexdigest() == seed["sha256"]
            and bitset_check(marks, minimum=8) and len(marks) == 8 and content == encode(marks),
            "invalid seed")
    return {"scope": option["scope"], "marks": marks, "seed_sha256": seed["sha256"],
            "minimum": state.start["target"], "limit": 55}


def certificate(state, attempt, receipt):
    """Recheck the exact result and the original input binding before awarding credit."""
    require(not attempt["stale"] and state.usable.issuperset(attempt["inputs"]), "stale result")
    require(all(value >= 1 for value in attempt["spent"].values()), "unpaid verification")
    if state.start["scope"] == "paired-rewards-1":
        from .panels import certify
        return certify(state, attempt, receipt)
    require(receipt["method"] in VERIFIERS
            and receipt["implementation"] == VERIFIERS[receipt["method"]]
            and receipt["data"] == "same certificate" and receipt["model"] is None,
            "unregistered verifier")
    task = packet(state, state.options[attempt["option"]])
    report = parse(attempt["result"].encode())
    require(isinstance(report, dict) and bitset_check(report.get("marks")), "invalid ruler")
    marks = report["marks"]
    expected = dict(packet=digest(task), scope=task["scope"], minimum=task["minimum"],
                    seed=task["seed_sha256"], marks=marks, method="terminal-position/1",
                    verdict="witness")
    require(encode(report) == encode(expected) and marks[:-1] == task["marks"],
            "unbound certificate")
    return marks


def validate_promotion(state, claim):
    """Separate fallible historical attestations, rechecks and new discoveries."""
    if claim["value"] is None:
        return
    if (claim["id"] in state.start["historical"] and not state.decisions and not state.changes
            and not state.verifications):
        return
    require(claim["scope"] == state.start["scope"] == "length-55" and claim["units"] == "marks"
            and claim["support"], "unregistered numerical claim")
    for premises in claim["support"]:
        require(len(premises) >= 2 and state.usable.issuperset(premises), "unavailable premises")
        witness, check = (state.artifacts.get(key) for key in premises[:2])
        require(witness and check, "certificate artifacts required")
        marks = parse(witness["content"].encode())
        require(bitset_check(marks, minimum=claim["value"]) and len(marks) == claim["value"],
                "invalid witness")
        if check["parent"] is not None:
            # A new exact check can restore a *previously documented* witness.
            original = [witness["id"], check["parent"]]
            require(len(premises) == 2 and check["method"] == "distance-bitset/1"
                    and check["content"] == digest(marks)
                    and any(e["replacement"] == check["id"] for e in state.changes.values())
                    and any(original in old["support"] and old["value"] == claim["value"]
                            for old in state.claims.values()), "invalid replacement")
            continue
        receipt = next((v for v in state.verifications.values()
                        if v["verdict"] == "pass" and digest(v) == check["content"]), None)
        require(receipt and check["method"] == receipt["method"]
                and witness["method"] == "terminal-position/1", "missing verification receipt")
        attempt = state.attempts[receipt["ticket"]]
        require(receipt["ticket"] == witness["origin_ticket"] == check["origin_ticket"],
                "unbound derived artifact")
        require(premises[2:] == attempt["inputs"]
                and marks == certificate(state, attempt, receipt), "mismatched certificate")
