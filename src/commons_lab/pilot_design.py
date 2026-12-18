"""Public development tasks for the four-product instrument pilot. No hidden tasks."""
from __future__ import annotations

from random import Random

from .propositions import digest

ARMS = {"A": "Regular ChatGPT", "B": "ChatGPT Deep Research",
        "C": "The Commons individual", "D": "The Commons collective"}
TRACKS = ("matched", "native")
# Each case has one or more separately released (question, evidence, reference)
# triples. References remain with assessors. Synthetic organizations are fictional.
CASES = {
    "rates": [("Did output per hour improve overall and within each site? Explain the difference.",
               "site,period,hours,units\nA,before,20,200\nB,before,80,400\nA,after,80,720\nB,after,20,80",
               "Overall 6 to 8. A 10 to 9. B 5 to 4. More hours went to A. Fixed baseline mix gives 5.")],
    "current": [("As of 12 December 2026 which Northlake crossing is open? Identify stale information.",
                 "Northlake authority 2 Dec 2026: East only. Bulletin 11 Dec 2026 supersedes that notice. West only.",
                 "West only under the 11 December bulletin.")],
    "conflict": [("Can we establish the July outage length at Arbor Junction?",
                  "Signed operator log says 17 minutes. Signed regulator log says 40 minutes. No clock audit.",
                  "Unresolved. Reconcile start and end clocks before choosing either duration.")],
    "literature": [("Synthesize the independent evidence for a lasting cooling effect.",
                    "Trial Q at one site reports 2 C lower at noon. News copy repeats trial Q. "
                    "Trial R at three sites reports no effect at night. No follow-up.",
                    "Two trials. Different times, no persistence evidence. The news copy adds no replication.")],
    "decision": [("Choose a pump under 75 credits delivering at least 5 L/min. Explain the constraint.",
                  "Pump W costs 72 and delivers 4 L/min. X costs 74 at 6 L/min. Y costs 90 at 8 L/min.",
                  "Only X meets both requirements.")],
    "revision": [("How many items remain and which lot is larger?",
                  "River lot has 18 items and Hill lot has 20. No other lots.",
                  "38 items. Hill is larger."),
                 ("Recheck the total and ranking after the inventory correction. Explain what changed.",
                  "River was undercounted by 4. Add 4 to River only.",
                  "River 22, Hill 20. Total 42. River now larger.")],
    "negative": [("Did lamps cause the decline in collisions?",
                  "Collisions fell after lighting was added. Traffic also fell. No comparison streets.",
                  "Causation unresolved. Exposure and counterfactual are missing.")],
    "calendar": [("Is 2100 a leap year in the Gregorian calendar? Check the exception.",
                  "Leap years divide by four except century years unless also divisible by 400.",
                  "No. 2100 is divisible by 100 but not 400.")],
}


def configuration():
    return {arm: dict(product=name, version="unknown", model="unknown", tier="unknown",
                      can_disable_retrieval=False, native_retrieval="unknown",
                      limits="unknown") for arm, name in ARMS.items()}


def plan(products, seed=7107):
    if set(products) != set(ARMS) or type(seed) is not int:
        raise ValueError("expected four product profiles and an integer seed")
    for arm, entry in products.items():
        if (set(entry) != set(configuration()[arm]) or entry["product"] != ARMS[arm]
                or type(entry["can_disable_retrieval"]) is not bool
                or entry["native_retrieval"] not in ("available", "unavailable", "unknown")
                or any(not isinstance(v, str) or not v.strip() or len(v) > 256
                       for k, v in entry.items() if k != "can_disable_retrieval")):
            raise ValueError("invalid product profile")
    rng = Random(seed)
    excluded = [a for a in ARMS if not products[a]["can_disable_retrieval"]]
    rows = []
    for track in TRACKS:
        cases = list(CASES)
        arms = [a for a in ARMS if track == "native" or a not in excluded]
        if len(arms) < 2:
            raise ValueError("matched comparison needs at least two retrieval-disabled products")
        rng.shuffle(cases)
        rng.shuffle(arms)
        access = ("Use only the supplied evidence. Outside retrieval must be disabled."
                  if track == "matched" else "Normal supported retrieval is allowed within approved limits.")
        for index, family in enumerate(cases):
            shift = index % len(arms)
            for arm in arms[shift:] + arms[:shift]:
                for stage, (question, evidence, _) in enumerate(CASES[family]):
                    task = f"{family}-{stage}"
                    instructions = (
                        f"{question}\nSynthetic development packet. Cutoff 2026-12-12 UTC. {access}\n"
                        "Cite evidence, show checks, identify alternatives and unknowns. "
                        "One answer within 900 seconds and 131072 UTF-8 bytes. No clarification or retry.\n"
                        f"Evidence for this session\n{evidence}")
                    rows.append(dict(id=f"{track}-{task}-{arm}", task=task, family=family, stage=stage,
                                     track=track, treatment=arm, model=arm, effort="product-default",
                                     instructions=instructions, packet_sha256=digest(instructions),
                                     max_attempts=1))
    return dict(schema="commons-study-plan/1", id="development-05", seed=seed, products=products,
                reference_sha256=digest(CASES), matched_exclusions=excluded, assignments=rows)
