"""A finite paired measurement. Numerical agreement is conditional on the supplied observations."""
from contextlib import closing
from hashlib import sha256
import sqlite3

from .schema import digest, encode, parse, require

SCOPE = "paired-rewards-1"
CHECKER = "paired-sql/1"
MAX_COMMAND = 11500


def example():
    """A constructed, inspectable control. Scores have no claim to field validity."""
    return {
        "objective": "Which estimator works best when high outliers become common?",
        "source": "Illustrative paired errors, two simulated conditions. Higher scores are better.",
        "strata": ["Low noise", "High outliers"], "weights": [9, 1], "allowance": 2,
        "methods": [
            dict(label="Mean", screen=[-7, -44], samples=[[-1, -2, -1, -1], [-11, -10, -14, -13]],
                 authorized=True),
            dict(label="Trim upper tail", screen=[-19, -8],
                 samples=[[-4, -6, -5, -4], [-1, -3, -2, -1]], authorized=True),
            dict(label="Median", screen=[-11, -22],
                 samples=[[-3, -4, -2, -2], [-4, -7, -6, -5]], authorized=True),
            dict(label="External calibration", screen=[-3, -3], samples=[[0]*4, [0]*4],
                 authorized=False)]}


def label(value, maximum=160):
    return (type(value) is str and 0 < len(value.strip()) <= len(value) <= maximum
            and all(c >= " " or c in "\n\r\t" for c in value))


def _numbers(values, size):
    return (type(values) is list and len(values) == size and
            all(type(v) is int and abs(v) <= 1_000_000 for v in values))


def weights(values):
    require(_numbers(values, 2) and min(values) >= 0 and max(values) <= 100 and sum(values) > 0,
            "Use two whole weights from 0 to 100. At least one must be positive.")
    return values


def validate(spec):
    require(type(spec) is dict and set(spec) == {
        "objective", "source", "strata", "weights", "allowance", "methods"},
        "Supply objective, source, strata, weights, allowance and methods.")
    require(label(spec["objective"], 500) and label(spec["source"], 500),
            "Describe the objective and evidence source in up to 500 characters each.")
    names = spec["strata"]
    require(type(names) is list and len(names) == 2 and all(label(s, 64) for s in names)
            and len({s.strip().casefold() for s in names}) == 2, "Name two distinct conditions.")
    weights(spec["weights"])
    items = spec["methods"]
    require(type(items) is list and 2 <= len(items) <= 8, "Supply two to eight alternatives.")
    require(type(spec["allowance"]) is int and 1 <= spec["allowance"] <= len(items),
            "Set the number of checks between one and the number of alternatives.")
    length = None
    for m in items:
        require(type(m) is dict and set(m) == {"label", "screen", "samples", "authorized"}
                and label(m["label"], 96) and type(m["authorized"]) is bool,
                "Each method needs a name, two screen scores, two sample lists and a permission flag.")
        require(_numbers(m["screen"], 2), "Use two integer screen scores up to one million in magnitude.")
        data = m["samples"]
        require(type(data) is list and len(data) == 2 and type(data[0]) is list,
                "Supply separate observations under both conditions.")
        length = len(data[0]) if length is None else length
        require(1 <= length <= 64 and all(_numbers(group, length) for group in data),
                "Use equally sized samples of 1 to 64 integers from -1000000 to 1000000.")
    require(len({m["label"].strip().casefold() for m in items}) == len(items),
            "Each method needs a distinct name.")
    require(len(encode(spec)) <= MAX_COMMAND, "Use a smaller panel of observations.")
    return spec


def combine(scores, mix):
    return scores[0]*mix[0] + scores[1]*mix[1]


def sample_id(method):
    return "sample-"+method


def measurements(sample, method):
    raw = parse(sample["content"].encode())
    return dict(method=method, input=sample["sha256"],
                sums=[sum(values) for values in raw["samples"]])


def check(sample, method, mix):
    """A second implementation. Recompute from the sample, not the proposed totals."""
    content = sample["content"].encode()
    rows = parse(content)["samples"]
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE numbers(a INTEGER, b INTEGER)")
        db.executemany("INSERT INTO numbers VALUES (?,?)", zip(*rows, strict=True))
        a, b, final = db.execute(
            "SELECT sum(a), sum(b), sum(a*? + b*?) FROM numbers", weights(mix)).fetchone()
    return dict(method=method, input=sha256(content).hexdigest(), sums=[a, b]), final


def certify(state, attempt, receipt):
    """A paid check covers two conditional sums. It conveys no permission or general finding."""
    method = attempt["option"]
    key = sample_id(method)
    require(attempt["inputs"] == [key] and state.options[method]["needs"] == [key]
            and state.options[method]["scope"] == SCOPE and key in state.usable,
            "Measurement does not match this experiment.")
    require(receipt["method"] == CHECKER and receipt["implementation"] == "SQLite SUM/1"
            and receipt["data"] == "same supplied panel" and receipt["model"] is None
            and receipt["answer_visible"] is False, "Unexpected verification method.")
    sample = state.artifacts[key]
    reference, _ = check(sample, method, [1, 1])
    require(encode(reference).decode() == attempt["result"]
            and reference == measurements(sample, method), "Sample verification failed.")
    return reference
