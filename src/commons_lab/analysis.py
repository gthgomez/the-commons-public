"""Deterministic, evidence-safe analysis over frozen local inputs.

The host executes only the typed operations registered in this module. A spec
cannot provide code, choose an arbitrary filesystem path, reach the network,
start a subprocess, or depend on time, randomness, locale, or host paths.
Inputs are hash-pinned; the result and receipt are canonical JSON and can be
recomputed byte for byte.

This module does not decide whether an input is true, whether a grader is
correct, or whether a result generalizes. It reports arithmetic and selection
over the supplied bytes.

CSV cells are text. A column is inferred numeric only when every non-empty
cell matches `-?(0|[1-9][0-9]*)(\\.[0-9]+)?`; otherwise it is text. An empty
cell is missing. Missing policies are explicit: `error` fails, `skip` excludes
the cell, and `zero` substitutes numeric zero for numeric operations. Text
counts report missing separately and are never silently replaced. Empty
columns are typed `empty`.
"""
from __future__ import annotations

import argparse
import csv
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN, localcontext
from fractions import Fraction
import hashlib
import io
import json
import os
import platform
from pathlib import Path
import re
import tempfile
from typing import Any

SPEC_SCHEMA = "commons-analysis-spec/1"
RECEIPT_SCHEMA = "commons-analysis-receipt/1"
RESULT_SCHEMA = "commons-analysis-result/1"
MODULE_VERSION = "0.1.0"
ALGORITHM_VERSION = "deterministic-analysis/1"
DECIMAL_PRECISION = 28

MAX_INPUTS = 8
MAX_OPERATIONS = 32
MAX_OUTPUTS = 16
MAX_INPUT_BYTES = 8 * 1024 * 1024
MAX_SPEC_BYTES = 256 * 1024
MAX_RECEIPT_BYTES = 64 * 1024 * 1024
MAX_ROWS = 10_000
MAX_BUILD_ROWS = 1_000
MAX_COLUMNS = 64
MAX_PATH_DEPTH = 32
MAX_PATH_COMPONENT = 128
MAX_STRING = 4_096
MAX_JSON_STRING = 65_536
MAX_RESULT_BYTES = 2 * 1024 * 1024
MAX_JSON_NODES = 200_000
MAX_CSV_CELL = 4_096
MAX_CSV_FIELD_LIMIT = 65_536
MAX_NUMBER = Decimal(10) ** 100
MAX_INT = 10 ** 100
MIN_EXPONENT = -100

MISSING_POLICIES = {"error", "skip", "zero"}
STATS_MISSING_POLICIES = {"error", "skip"}
PREDICATES = {"eq", "ne", "lt", "lte", "gt", "gte", "contains"}
NUMERIC_PREDICATES = {"lt", "lte", "gt", "gte"}
UNITS = {
    "persons": ("count", Fraction(1)),
    "thousands": ("count", Fraction(1_000)),
    "millions": ("count", Fraction(1_000_000)),
    "fraction": ("ratio", Fraction(1)),
    "percent": ("ratio", Fraction(1, 100)),
}

SCOPE = (
    "Deterministic recomputation over frozen, hash-pinned inputs. This receipt "
    "establishes only that the listed operations produce the listed canonical "
    "results from those exact bytes. It does not establish source truth, grader "
    "correctness, model quality, scientific validity, or generalization beyond "
    "the supplied inputs."
)

_ID_PATTERN = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_SPEC_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9._-]{0,79}$")
_SHA_PATTERN = re.compile(r"^[0-9a-f]{64}$")
_DECIMAL_PATTERN = re.compile(r"^-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?$")
_TOLERANCE_PATTERN = re.compile(
    r"^-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?$"
)


class AnalysisError(ValueError):
    """A typed validation or verification failure."""

    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


def _fail(code: str, message: str) -> None:
    raise AnalysisError(code, message)


# ---------------------------------------------------------------- canonical JSON


def _decimal_text(value: Decimal) -> str:
    if not value.is_finite():
        _fail("non_finite_number", "a result number is not finite")
    if value == 0:
        return "0"
    if abs(value) > MAX_NUMBER or value.adjusted() < MIN_EXPONENT:
        _fail("number_out_of_range", "a result number exceeds the bounded range")
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def _canonical_text(value: Any, depth: int = 0) -> str:
    if depth > 64:
        _fail("result_too_deep", "a result is nested too deeply")
    if value is None:
        return "null"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if type(value) is int:
        return str(value)
    if isinstance(value, Decimal):
        return _decimal_text(value)
    if isinstance(value, str):
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            _fail("invalid_text", "a result string is not valid Unicode")
        return json.dumps(value, ensure_ascii=True)
    if isinstance(value, (list, tuple)):
        return "[" + ",".join(_canonical_text(item, depth + 1) for item in value) + "]"
    if isinstance(value, dict):
        parts = []
        for key in value:
            if not isinstance(key, str):
                _fail("invalid_result", "result object keys must be strings")
        for key in sorted(value):
            parts.append(_canonical_text(key, depth + 1) + ":" + _canonical_text(value[key], depth + 1))
        return "{" + ",".join(parts) + "}"
    _fail("invalid_result", f"unsupported result value of type {type(value).__name__}")


def canonical_json(value: Any) -> str:
    """Return sorted, ASCII, compact, finite canonical JSON text."""
    return _canonical_text(value)


def canonical_bytes(value: Any) -> bytes:
    return canonical_json(value).encode("ascii")


def sha256_bytes(blob: bytes) -> str:
    return hashlib.sha256(blob).hexdigest()


def spec_sha256(spec: dict) -> str:
    return sha256_bytes(canonical_bytes(spec))


def _pretty_json(value: Any, level: int = 0) -> str:
    pad = "  " * level
    child = "  " * (level + 1)
    if isinstance(value, dict):
        if not value:
            return "{}"
        lines = [child + _canonical_text(key) + ": " + _pretty_json(value[key], level + 1)
                 for key in sorted(value)]
        return "{\n" + ",\n".join(lines) + "\n" + pad + "}"
    if isinstance(value, list):
        if not value:
            return "[]"
        lines = [child + _pretty_json(item, level + 1) for item in value]
        return "[\n" + ",\n".join(lines) + "\n" + pad + "]"
    return _canonical_text(value)


# ---------------------------------------------------------------- safe parsing


def _reject_constant(token: str) -> None:
    _fail("non_finite_json", f"JSON constant {token!r} is not allowed")


def _unique_pairs(pairs: list) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            _fail("duplicate_json_key", f"JSON object repeats key {key!r}")
        result[key] = value
    return result


def _validate_number(value: Any) -> bool:
    if type(value) is int:
        return -MAX_INT <= value <= MAX_INT
    if isinstance(value, Decimal):
        return (value.is_finite() and abs(value) <= MAX_NUMBER
                and (value == 0 or value.adjusted() >= MIN_EXPONENT))
    return False


def _validate_json_value(value: Any, depth: int = 0, counter: list | None = None) -> None:
    if counter is None:
        counter = [0]
    counter[0] += 1
    if counter[0] > MAX_JSON_NODES:
        _fail("json_too_large", "the JSON document has too many values")
    if depth > 32:
        _fail("json_too_deep", "the JSON document is nested too deeply")
    if value is None or value is True or value is False:
        return
    if type(value) is int or isinstance(value, Decimal):
        if not _validate_number(value):
            _fail("number_out_of_range", "a JSON number is outside the bounded range")
        return
    if isinstance(value, str):
        if len(value) > MAX_JSON_STRING:
            _fail("string_too_long", "a JSON string exceeds the size limit")
        if "\x00" in value:
            _fail("control_character", "a JSON string contains NUL")
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            _fail("invalid_text", "a JSON string is not valid Unicode")
        return
    if isinstance(value, list):
        for item in value:
            _validate_json_value(item, depth + 1, counter)
        return
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                _fail("invalid_json", "JSON object keys must be strings")
            if len(key) > 256:
                _fail("string_too_long", "a JSON object key exceeds the size limit")
            _validate_json_value(key, depth + 1, counter)
            _validate_json_value(item, depth + 1, counter)
        return
    _fail("invalid_json", f"unsupported JSON value of type {type(value).__name__}")


def _parse_json_text(text: str, label: str) -> Any:
    try:
        value = json.loads(
            text,
            parse_float=Decimal,
            parse_constant=_reject_constant,
            object_pairs_hook=_unique_pairs,
        )
    except AnalysisError:
        raise
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError, RecursionError) as exc:
        _fail("invalid_json", f"{label} is not valid JSON: {exc}")
    _validate_json_value(value)
    return value


def _decode_utf8(blob: bytes, label: str) -> str:
    try:
        return blob.decode("utf-8")
    except UnicodeDecodeError as exc:
        _fail("invalid_utf8", f"{label} is not valid UTF-8: {exc.reason}")


def _strict_decimal(text: str) -> Decimal | None:
    if not _DECIMAL_PATTERN.fullmatch(text):
        return None
    try:
        value = Decimal(text)
    except InvalidOperation:
        return None
    if not _validate_number(value):
        _fail("number_out_of_range", "a numeric CSV value is outside the bounded range")
    return value


class _CsvTable:
    __slots__ = ("header", "rows")

    def __init__(self, header: list[str], rows: list[list[str]]):
        self.header = header
        self.rows = rows

    def column_index(self, name: str) -> int:
        try:
            return self.header.index(name)
        except ValueError:
            _fail("unknown_column", f"CSV has no column {name!r}")


def _parse_csv(text: str, label: str) -> _CsvTable:
    if "\x00" in text:
        _fail("control_character", f"{label} contains NUL")
    previous = csv.field_size_limit()
    csv.field_size_limit(MAX_CSV_FIELD_LIMIT)
    try:
        reader = csv.reader(
            io.StringIO(text, newline=""),
            delimiter=",",
            quotechar='"',
            doublequote=True,
            skipinitialspace=False,
            strict=True,
        )
        header: list[str] | None = None
        rows: list[list[str]] = []
        for line_no, row in enumerate(reader, 1):
            if not row:
                _fail("blank_csv_line", f"{label} line {line_no} is blank")
            if header is None:
                if len(row) > MAX_COLUMNS:
                    _fail("too_many_columns", f"{label} has more than {MAX_COLUMNS} columns")
                seen = set()
                for name in row:
                    if not name or len(name) > MAX_PATH_COMPONENT:
                        _fail("invalid_csv_header", f"{label} has an empty or oversized header")
                    if name != name.strip():
                        _fail("invalid_csv_header", f"{label} header {name!r} has outer whitespace")
                    if any(ord(char) < 32 or ord(char) == 127 for char in name):
                        _fail("invalid_csv_header", f"{label} header {name!r} has a control character")
                    if name in seen:
                        _fail("duplicate_csv_header", f"{label} repeats header {name!r}")
                    seen.add(name)
                header = row
                continue
            if len(row) != len(header):
                _fail("ragged_csv_row", f"{label} line {line_no} has {len(row)} fields, expected {len(header)}")
            if len(rows) >= MAX_ROWS:
                _fail("too_many_rows", f"{label} has more than {MAX_ROWS} data rows")
            for cell in row:
                if len(cell) > MAX_CSV_CELL:
                    _fail("csv_cell_too_long", f"{label} line {line_no} has an oversized field")
            rows.append(row)
    except csv.Error as exc:
        _fail("invalid_csv", f"{label} is not strict CSV: {exc}")
    finally:
        csv.field_size_limit(previous)
    if header is None:
        _fail("invalid_csv", f"{label} has no header row")
    return _CsvTable(header, rows)


def _column_type(table: _CsvTable, index: int) -> str:
    seen_value = False
    for row in table.rows:
        cell = row[index]
        if cell == "":
            continue
        seen_value = True
        if _strict_decimal(cell) is None:
            return "text"
    return "number" if seen_value else "empty"


# ---------------------------------------------------------------- validation helpers


def _fields(obj: Any, required: set[str], optional: set[str], label: str) -> None:
    if not isinstance(obj, dict):
        _fail("invalid_spec", f"{label} must be an object")
    keys = set(obj)
    missing = required - keys
    if missing:
        _fail("missing_field", f"{label} is missing {sorted(missing)}")
    extra = keys - required - optional
    if extra:
        _fail("unknown_field", f"{label} has unknown fields {sorted(extra)}")


def _text(value: Any, label: str, limit: int = MAX_STRING, *, allow_newlines: bool = False) -> str:
    if not isinstance(value, str) or not value:
        _fail("invalid_text", f"{label} must be a non-empty string")
    if len(value) > limit:
        _fail("text_too_long", f"{label} exceeds {limit} characters")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        _fail("invalid_text", f"{label} is not valid Unicode")
    for char in value:
        code = ord(char)
        if code == 127 or (code < 32 and not (allow_newlines and char in "\n\t")):
            _fail("control_character", f"{label} contains a control character")
    return value


def _identifier(value: Any, label: str) -> str:
    if not isinstance(value, str) or not _ID_PATTERN.fullmatch(value):
        _fail("invalid_identifier", f"{label} must match {_ID_PATTERN.pattern}")
    return value


def _safe_relative_path(value: Any, label: str) -> Path:
    if not isinstance(value, str) or not value:
        _fail("unsafe_input_path", f"{label} must be a non-empty relative path")
    if len(value) > 240:
        _fail("unsafe_input_path", f"{label} is too long")
    if value != value.strip():
        _fail("unsafe_input_path", f"{label} has outer whitespace")
    if "\\" in value or ":" in value or value.startswith("/"):
        _fail("unsafe_input_path", f"{label} is not a portable relative path")
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        _fail("unsafe_input_path", f"{label} contains a control character")
    parts = value.split("/")
    if any(part in ("", ".", "..") for part in parts):
        _fail("unsafe_input_path", f"{label} contains an empty or traversal component")
    return Path(*parts)


def _under(root: Path, candidate: Path) -> bool:
    try:
        return os.path.commonpath((os.path.normcase(str(root)), os.path.normcase(str(candidate)))) == os.path.normcase(str(root))
    except ValueError:
        return False


def _path_list(value: Any, label: str, *, allow_empty: bool = True) -> list:
    if not isinstance(value, list):
        _fail("invalid_path", f"{label} must be a list")
    if len(value) > MAX_PATH_DEPTH:
        _fail("invalid_path", f"{label} exceeds {MAX_PATH_DEPTH} components")
    if not allow_empty and not value:
        _fail("invalid_path", f"{label} must not be empty")
    for item in value:
        if isinstance(item, bool) or not isinstance(item, (str, int)):
            _fail("invalid_path", f"{label} components must be strings or integers")
        if isinstance(item, str):
            if not item or len(item) > MAX_PATH_COMPONENT:
                _fail("invalid_path", f"{label} has an empty or oversized component")
            if any(ord(char) < 32 or ord(char) == 127 for char in item):
                _fail("invalid_path", f"{label} contains a control character")
        elif item < 0:
            _fail("invalid_path", f"{label} has a negative array index")
    return value


def _scalar(value: Any, label: str) -> None:
    if value is None or isinstance(value, bool):
        return
    if type(value) is int or isinstance(value, Decimal):
        if not _validate_number(value):
            _fail("number_out_of_range", f"{label} is outside the bounded range")
        return
    if isinstance(value, str):
        if len(value) > MAX_STRING:
            _fail("text_too_long", f"{label} exceeds {MAX_STRING} characters")
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            _fail("invalid_text", f"{label} is not valid Unicode")
        return
    _fail("invalid_value", f"{label} must be a scalar")


def _parse_tolerance(value: Any, label: str) -> Fraction:
    if isinstance(value, bool):
        _fail("invalid_tolerance", f"{label} must be a non-negative number")
    if type(value) is int or isinstance(value, Decimal):
        if not _validate_number(value):
            _fail("tolerance_out_of_range", f"{label} is outside the bounded range")
        parsed = Fraction(value)
    elif isinstance(value, str) and _TOLERANCE_PATTERN.fullmatch(value):
        if len(value) > 128:
            _fail("tolerance_out_of_range", f"{label} is too long")
        try:
            decimal = Decimal(value)
        except (InvalidOperation, ValueError, OverflowError):
            _fail("invalid_tolerance", f"{label} is not a number")
        if (not decimal.is_finite()
                or (decimal and not -400 <= decimal.adjusted() <= 100)):
            _fail("tolerance_out_of_range", f"{label} is outside the bounded range")
        try:
            too_large = decimal.copy_abs() > MAX_NUMBER
        except (InvalidOperation, OverflowError):
            too_large = True
        if too_large:
            _fail("tolerance_out_of_range", f"{label} is outside the bounded range")
        parsed = Fraction(decimal)
    else:
        _fail("invalid_tolerance", f"{label} must be a non-negative decimal string or number")
    if parsed < 0:
        _fail("invalid_tolerance", f"{label} must not be negative")
    return parsed


def _fraction_value(value: Any, label: str) -> Fraction:
    if isinstance(value, bool) or not (type(value) is int or isinstance(value, Decimal)):
        _fail("type_mismatch", f"{label} must be a number")
    if not _validate_number(value):
        _fail("number_out_of_range", f"{label} is outside the bounded range")
    return Fraction(value)


def _fraction_to_decimal(value: Fraction) -> Decimal:
    with localcontext() as context:
        context.prec = DECIMAL_PRECISION
        context.rounding = ROUND_HALF_EVEN
        result = Decimal(value.numerator) / Decimal(value.denominator)
        result = +result
    if not _validate_number(result):
        _fail("number_out_of_range", "a computed number exceeds the bounded range")
    return result


def _fraction_text(value: Fraction) -> str:
    return f"{value.numerator}/{value.denominator}"


# ---------------------------------------------------------------- operation validation


def _source_ref(op: dict, input_ids: set, seen_ops: set) -> tuple[str, str]:
    has_input = "input" in op
    has_from = "from" in op
    if has_input == has_from:
        _fail("source_reference", f"operation {op.get('id')!r} needs exactly one of 'input' or 'from'")
    if has_input:
        value = op["input"]
        if not isinstance(value, str) or value not in input_ids:
            _fail("unknown_reference", f"operation {op.get('id')!r} references unknown input {value!r}")
        return "input", value
    value = op["from"]
    if not isinstance(value, str) or value not in seen_ops:
        _fail("forward_reference", f"operation {op.get('id')!r} references a later or unknown result {value!r}")
    return "op", value


def _prior_ref(value: Any, seen_inputs: set, seen_ops: set, label: str) -> tuple[str, str]:
    if not isinstance(value, dict):
        _fail("invalid_reference", f"{label} must be an object")
    _fields(value, {"from"}, set(), label)
    name = value["from"]
    if not isinstance(name, str):
        _fail("invalid_reference", f"{label} must name an earlier source")
    if name in seen_ops:
        return "op", name
    if name in seen_inputs:
        return "input", name
    _fail("forward_reference", f"{label} references a later or unknown source {name!r}")


def _cell_ref(value: dict, seen_inputs: set, seen_ops: set, label: str) -> None:
    _fields(value, {"from", "path"}, set(), label)
    name = value["from"]
    if not isinstance(name, str) or (name not in seen_ops and name not in seen_inputs):
        _fail("forward_reference", f"{label} references a later or unknown source {name!r}")
    _path_list(value["path"], f"{label} path")


def _operand(value: Any, seen_inputs: set, seen_ops: set, label: str) -> None:
    if not isinstance(value, dict):
        _fail("invalid_operand", f"{label} must be an object")
    keys = set(value)
    if keys == {"value"}:
        if isinstance(value["value"], bool) or not (type(value["value"]) is int or isinstance(value["value"], Decimal)):
            _fail("invalid_operand", f"{label} value must be a number")
        if not _validate_number(value["value"]):
            _fail("number_out_of_range", f"{label} value is outside the bounded range")
        return
    if keys == {"from"} or keys == {"from", "field"}:
        name = value["from"]
        if not isinstance(name, str) or name not in seen_ops:
            _fail("forward_reference", f"{label} references a later or unknown result {name!r}")
        if "field" in value:
            _text(value["field"], f"{label} field", 64)
        return
    _fail("unknown_field", f"{label} has unsupported fields {sorted(keys)}")


def _predicate(value: Any, label: str) -> None:
    if not isinstance(value, dict):
        _fail("invalid_predicate", f"{label} must be an object")
    _fields(value, {"op", "value"}, set(), label)
    kind = value["op"]
    if kind not in PREDICATES:
        _fail("unknown_predicate", f"{label} has unknown predicate {kind!r}")
    operand = value["value"]
    if kind == "contains":
        _text(operand, f"{label} value", MAX_CSV_CELL)
        return
    if kind in NUMERIC_PREDICATES:
        if isinstance(operand, bool) or not (type(operand) is int or isinstance(operand, Decimal)):
            _fail("type_mismatch", f"{label} needs a numeric value for {kind}")
        if not _validate_number(operand):
            _fail("number_out_of_range", f"{label} value is outside the bounded range")
        return
    _scalar(operand, f"{label} value")


def _missing_policy(value: Any, label: str, allowed: set[str] = MISSING_POLICIES) -> None:
    if not isinstance(value, str) or value not in allowed:
        _fail("invalid_missing_policy", f"{label} must be one of {sorted(allowed)}")


def _validate_json_select(op: dict, ctx: dict) -> None:
    _fields(op, {"id", "op", "path"} | ({"input"} if "input" in op else {"from"}),
            {"input", "from"}, f"operation {op.get('id')!r}")
    kind, name = _source_ref(op, ctx["input_ids"], ctx["seen_ops"])
    if kind == "input" and isinstance(ctx["parsed"].get(name), _CsvTable):
        _fail("input_format", f"operation {op.get('id')!r} needs a JSON input")
    _path_list(op["path"], f"operation {op.get('id')!r} path")


def _validate_json_count(op: dict, ctx: dict) -> None:
    _validate_json_select(op, ctx)


def _validate_csv_describe(op: dict, ctx: dict) -> None:
    _fields(op, {"id", "op", "input", "missing"}, {"columns"}, f"operation {op.get('id')!r}")
    table = _csv_input(op, ctx)
    _missing_policy(op["missing"], f"operation {op.get('id')!r} missing")
    if "columns" in op:
        columns = op["columns"]
        if not isinstance(columns, list) or not columns or len(columns) > MAX_COLUMNS:
            _fail("invalid_columns", f"operation {op.get('id')!r} columns must be a non-empty bounded list")
        seen = set()
        for name in columns:
            _text(name, f"operation {op.get('id')!r} column", 128)
            if name in seen:
                _fail("duplicate_column", f"operation {op.get('id')!r} repeats column {name!r}")
            seen.add(name)
            table.column_index(name)


def _csv_input(op: dict, ctx: dict) -> _CsvTable:
    name = op["input"]
    if not isinstance(name, str) or name not in ctx["input_ids"]:
        _fail("unknown_reference", f"operation {op.get('id')!r} references unknown input {name!r}")
    parsed = ctx["parsed"].get(name)
    if not isinstance(parsed, _CsvTable):
        _fail("input_format", f"operation {op.get('id')!r} needs a CSV input")
    return parsed


def _validate_csv_filter(op: dict, ctx: dict) -> None:
    _fields(op, {"id", "op", "input", "column", "predicate", "missing"}, set(), f"operation {op.get('id')!r}")
    table = _csv_input(op, ctx)
    _text(op["column"], f"operation {op.get('id')!r} column", 128)
    table.column_index(op["column"])
    _predicate(op["predicate"], f"operation {op.get('id')!r} predicate")
    _missing_policy(op["missing"], f"operation {op.get('id')!r} missing")


def _validate_csv_group(op: dict, ctx: dict) -> None:
    _fields(op, {"id", "op", "input", "group", "sum", "missing"}, {"filter"}, f"operation {op.get('id')!r}")
    table = _csv_input(op, ctx)
    for name in ("group", "sum"):
        _text(op[name], f"operation {op.get('id')!r} {name}", 128)
        table.column_index(op[name])
    _missing_policy(op["missing"], f"operation {op.get('id')!r} missing")
    if "filter" in op:
        item = op["filter"]
        _fields(item, {"column", "predicate", "missing"}, set(), f"operation {op.get('id')!r} filter")
        _text(item["column"], f"operation {op.get('id')!r} filter column", 128)
        table.column_index(item["column"])
        _predicate(item["predicate"], f"operation {op.get('id')!r} filter predicate")
        _missing_policy(item["missing"], f"operation {op.get('id')!r} filter missing")


_RATE_COLUMNS = ("group", "period", "numerator", "denominator")


def _validate_rates(op, ctx):
    _fields(op, {"id", "op", "input", *_RATE_COLUMNS, "baseline", "comparison",
                 "numerator_unit", "denominator_unit"}, set(), "standardized rate")
    table = _csv_input(op, ctx)
    for key in (*_RATE_COLUMNS, "baseline", "comparison", "numerator_unit", "denominator_unit"):
        _text(op[key], key, 128)
    for key in _RATE_COLUMNS:
        table.column_index(op[key])
    if len({op[key] for key in _RATE_COLUMNS}) != 4 or op["baseline"] == op["comparison"]:
        _fail("alignment", "Select four distinct columns and two distinct periods.")
    if op["numerator_unit"].casefold() == op["denominator_unit"].casefold():
        _fail("unit_mismatch", "Identify the two different measurement units.")


def _standardized_rate(op, parsed, results):
    """Exact keyed aggregation. Hold denominator shares at the baseline mix."""
    table = _csv_table_for(op, parsed)
    indices = [table.column_index(op[name]) for name in _RATE_COLUMNS]
    first, second = op["baseline"], op["comparison"]
    cells = {first: {}, second: {}}
    for index, row in enumerate(table.rows, 1):
        key, period, n, d = (row[i] for i in indices)
        if period not in cells or not key.strip() or key != key.strip() or len(key) > 128:
            _fail("alignment", f"Data row {index} needs an exact group and one of the selected periods.")
        numerator, denominator = _strict_decimal(n), _strict_decimal(d)
        if numerator is None or denominator is None or denominator <= 0:
            _fail("invalid_rate", f"Data row {index} needs a number and a positive denominator.")
        if any(len(v) > 24 for v in (n, d)) or len(cells[period]) > 128:
            _fail("rate_limit", "Use at most 128 groups and 24-character decimal inputs.")
        cell = cells[period].setdefault(key, [Fraction(0), Fraction(0), []])
        cell[0] += Fraction(numerator)
        cell[1] += Fraction(denominator)
        cell[2].append(index)
    if not cells[first] or cells[first].keys() != cells[second].keys():
        _fail("alignment", "Every group must occur in both periods. No missing groups are imputed.")
    if len(cells[first]) > 128:
        _fail("rate_limit", "Use at most 128 groups.")
    def rate(row):
        return row[0] / row[1]

    def point(row):
        return {"numerator": _fraction_to_decimal(row[0]), "denominator": _fraction_to_decimal(row[1]),
                "rate": _fraction_to_decimal(rate(row)), "rows": row[2]}

    def total(period):
        entries = cells[period].values()
        return [sum(a for a, _, _ in entries), sum(b for _, b, _ in entries),
                sorted(i for _, _, ids in entries for i in ids)]

    before, after = total(first), total(second)
    fixed, groups = Fraction(0), []
    for key in sorted(cells[first]):
        a, b = cells[first][key], cells[second][key]
        weight = a[1] / before[1]
        fixed += weight * rate(b)
        groups.append({"key": key, "baseline": point(a), "comparison": point(b),
                       "weight": _fraction_to_decimal(weight), "new_weight": _fraction_to_decimal(b[1]/after[1])})
    gains = [rate(cells[second][k]) - rate(cells[first][k]) for k in cells[first]]
    delta = rate(after) - rate(before)
    # A mistaken aggregate is an actual competing method. It may coincide
    # numerically, so also challenge each output with a displaced value.
    return {"unit": op["numerator_unit"] + " per " + op["denominator_unit"],
            "baseline": point(before), "comparison": point(after), "groups": groups,
            "standardized": _fraction_to_decimal(fixed),
            "aggregate_as_standardized": "coincides" if fixed == rate(after) else "rejected",
            "within": _fraction_to_decimal(fixed-rate(before)),
            "mix": _fraction_to_decimal(rate(after)-fixed),
            "reversal": all(g * delta < 0 for g in gains),
            "weight_basis": "baseline denominator shares"}


def _column_name(value: Any, label: str) -> str:
    return _text(value, label, 64)


def _validate_table_build(op: dict, ctx: dict) -> None:
    has_columns = "columns" in op
    has_rows = "rows" in op
    if has_columns == has_rows:
        _fail("invalid_table_build", f"operation {op.get('id')!r} needs exactly one of 'columns' or 'rows'")
    if has_columns:
        _fields(op, {"id", "op", "columns"}, {"input", "from"}, f"operation {op.get('id')!r}")
        kind, name = _source_ref(op, ctx["input_ids"], ctx["seen_ops"])
        if kind == "input" and isinstance(ctx["parsed"].get(name), _CsvTable):
            _fail("input_format", f"operation {op.get('id')!r} needs a JSON input")
        columns = op["columns"]
        if not isinstance(columns, list) or not columns or len(columns) > MAX_COLUMNS:
            _fail("invalid_columns", f"operation {op.get('id')!r} columns must be a non-empty bounded list")
        seen = set()
        for column in columns:
            _fields(column, {"name", "path"}, set(), f"operation {op.get('id')!r} column")
            name = _column_name(column["name"], f"operation {op.get('id')!r} column name")
            if name in seen:
                _fail("duplicate_column", f"operation {op.get('id')!r} repeats column {name!r}")
            seen.add(name)
            _path_list(column["path"], f"operation {op.get('id')!r} column path")
        return
    _fields(op, {"id", "op", "rows"}, set(), f"operation {op.get('id')!r}")
    rows = op["rows"]
    if not isinstance(rows, list) or not rows or len(rows) > MAX_BUILD_ROWS:
        _fail("invalid_rows", f"operation {op.get('id')!r} rows must be a non-empty bounded list")
    expected = None
    for row in rows:
        if not isinstance(row, dict) or not row or len(row) > MAX_COLUMNS:
            _fail("invalid_rows", f"operation {op.get('id')!r} rows must be non-empty objects")
        keys = set(row)
        if expected is None:
            expected = keys
        elif keys != expected:
            _fail("invalid_rows", f"operation {op.get('id')!r} rows must share the same columns")
        for key, cell in row.items():
            _column_name(key, f"operation {op.get('id')!r} row key")
            if isinstance(cell, dict):
                _cell_ref(cell, ctx["input_ids"], ctx["seen_ops"], f"operation {op.get('id')!r} cell {key!r}")
            else:
                _scalar(cell, f"operation {op.get('id')!r} cell {key!r}")


def _validate_stats(op: dict, ctx: dict) -> None:
    _fields(op, {"id", "op", "from", "column", "missing"}, set(), f"operation {op.get('id')!r}")
    if not isinstance(op["from"], str) or op["from"] not in ctx["seen_ops"]:
        _fail("forward_reference", f"operation {op.get('id')!r} references a later or unknown result")
    _column_name(op["column"], f"operation {op.get('id')!r} column")
    _missing_policy(op["missing"], f"operation {op.get('id')!r} missing", STATS_MISSING_POLICIES)


def _validate_compare(op: dict, ctx: dict) -> None:
    _fields(op, {"id", "op", "left", "right", "key", "value", "tolerance", "missing"},
            set(), f"operation {op.get('id')!r}")
    for name in ("left", "right"):
        if not isinstance(op[name], dict):
            _fail("invalid_reference", f"operation {op.get('id')!r} {name} must be an object")
        _fields(op[name], {"from"}, set(), f"operation {op.get('id')!r} {name}")
        ref = op[name]["from"]
        if not isinstance(ref, str) or ref not in ctx["seen_ops"]:
            _fail("forward_reference", f"operation {op.get('id')!r} {name} references a later result")
    _column_name(op["key"], f"operation {op.get('id')!r} key")
    _column_name(op["value"], f"operation {op.get('id')!r} value")
    _parse_tolerance(op["tolerance"], f"operation {op.get('id')!r} tolerance")
    _missing_policy(op["missing"], f"operation {op.get('id')!r} missing", STATS_MISSING_POLICIES)


def _validate_ratio(op: dict, ctx: dict) -> None:
    _fields(op, {"id", "op", "numerator", "denominator"}, {"expected", "tolerance"},
            f"operation {op.get('id')!r}")
    _operand(op["numerator"], ctx["input_ids"], ctx["seen_ops"], f"operation {op.get('id')!r} numerator")
    _operand(op["denominator"], ctx["input_ids"], ctx["seen_ops"], f"operation {op.get('id')!r} denominator")
    if ("expected" in op) != ("tolerance" in op):
        _fail("invalid_tolerance", f"operation {op.get('id')!r} needs both 'expected' and 'tolerance'")
    if "expected" in op:
        expected = op["expected"]
        if isinstance(expected, bool) or not (type(expected) is int or isinstance(expected, Decimal)):
            _fail("invalid_expected", f"operation {op.get('id')!r} expected must be a number")
        if not _validate_number(expected):
            _fail("number_out_of_range", f"operation {op.get('id')!r} expected is outside the bounded range")
        _parse_tolerance(op["tolerance"], f"operation {op.get('id')!r} tolerance")


def _validate_unit(op: dict, ctx: dict) -> None:
    _fields(op, {"id", "op", "value", "from_unit", "to_unit"}, set(), f"operation {op.get('id')!r}")
    _operand(op["value"], ctx["input_ids"], ctx["seen_ops"], f"operation {op.get('id')!r} value")
    for name in ("from_unit", "to_unit"):
        unit = op[name]
        if not isinstance(unit, str) or unit not in UNITS:
            _fail("unknown_unit", f"operation {op.get('id')!r} {name} is not in the fixed allowlist")
    if UNITS[op["from_unit"]][0] != UNITS[op["to_unit"]][0]:
        _fail("unit_mismatch", f"operation {op.get('id')!r} cannot convert {op['from_unit']} to {op['to_unit']}")


_OP_VALIDATORS = {
    "json.select": _validate_json_select,
    "json.count": _validate_json_count,
    "csv.describe": _validate_csv_describe,
    "csv.filter_count": _validate_csv_filter,
    "csv.group_sum": _validate_csv_group,
    "csv.standardized_rate": _validate_rates,
    "numeric.ratio": _validate_ratio,
    "numeric.unit_convert": _validate_unit,
    "table.build": _validate_table_build,
    "table.compare": _validate_compare,
    "stats.describe": _validate_stats,
}


# ---------------------------------------------------------------- spec validation


def _load_input(inp: dict, root: Path) -> tuple[dict, Any]:
    _fields(inp, {"id", "path", "sha256", "format", "origin", "license"}, set(), "input")
    input_id = _identifier(inp["id"], "input id")
    relative = _safe_relative_path(inp["path"], f"input {input_id} path")
    fmt = inp["format"]
    if fmt not in ("json", "csv"):
        _fail("invalid_format", f"input {input_id} format must be 'json' or 'csv'")
    digest = inp["sha256"]
    if not isinstance(digest, str) or not _SHA_PATTERN.fullmatch(digest):
        _fail("invalid_sha256", f"input {input_id} sha256 must be 64 lowercase hex characters")
    _text(inp["origin"], f"input {input_id} origin", 300)
    _text(inp["license"], f"input {input_id} license", 300)

    candidate = root / relative
    try:
        resolved = candidate.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        _fail("input_missing", f"input {input_id} cannot be resolved: {exc}")
    if not _under(root, resolved):
        _fail("path_escape", f"input {input_id} resolves outside the supplied root")
    if not resolved.is_file():
        _fail("input_not_file", f"input {input_id} is not a regular file")
    try:
        size = resolved.stat().st_size
    except OSError as exc:
        _fail("input_unreadable", f"input {input_id} cannot be inspected: {exc}")
    if size > MAX_INPUT_BYTES:
        _fail("input_too_large", f"input {input_id} exceeds {MAX_INPUT_BYTES} bytes")
    try:
        blob = resolved.read_bytes()
    except OSError as exc:
        _fail("input_unreadable", f"input {input_id} cannot be read: {exc}")
    if len(blob) > MAX_INPUT_BYTES:
        _fail("input_too_large", f"input {input_id} exceeds {MAX_INPUT_BYTES} bytes")
    actual = sha256_bytes(blob)
    if actual != digest:
        _fail("input_sha256_mismatch", f"input {input_id} has sha256 {actual}, spec pins {digest}")
    text = _decode_utf8(blob, f"input {input_id}")
    try:
        parsed = _parse_json_text(text, f"input {input_id}") if fmt == "json" else _parse_csv(text, f"input {input_id}")
    except AnalysisError as exc:
        raise AnalysisError(exc.code, f"input {input_id}: {exc.message}") from None
    descriptor = {
        "id": input_id,
        "path": inp["path"],
        "format": fmt,
        "sha256": digest,
        "size_bytes": len(blob),
        "origin": inp["origin"],
        "license": inp["license"],
    }
    return descriptor, parsed


def _validate_and_load(spec: Any, root_text: Any) -> tuple[dict, list[dict], dict[str, Any]]:
    if not isinstance(spec, dict):
        _fail("invalid_spec", "spec must be a JSON object")
    _fields(spec, {"schema", "id", "version", "title", "inputs", "operations", "outputs"},
            {"notes"}, "spec")
    if spec["schema"] != SPEC_SCHEMA:
        _fail("unsupported_schema", f"spec schema must be {SPEC_SCHEMA}")
    if not isinstance(spec["id"], str) or not _SPEC_ID_PATTERN.fullmatch(spec["id"]):
        _fail("invalid_identifier", f"spec id must match {_SPEC_ID_PATTERN.pattern}")
    if isinstance(spec["version"], bool) or type(spec["version"]) is not int or not 1 <= spec["version"] <= 1_000_000:
        _fail("invalid_version", "spec version must be a positive integer")
    _text(spec["title"], "spec title", 300)
    if "notes" in spec:
        _text(spec["notes"], "spec notes", 4_000, allow_newlines=True)

    try:
        root = Path(root_text).resolve(strict=True)
    except (OSError, TypeError, ValueError) as exc:
        _fail("invalid_root", f"input root cannot be resolved: {exc}")
    if not root.is_dir():
        _fail("invalid_root", "input root is not a directory")

    inputs = spec["inputs"]
    if not isinstance(inputs, list) or not 1 <= len(inputs) <= MAX_INPUTS:
        _fail("invalid_inputs", f"spec needs 1..{MAX_INPUTS} inputs")
    descriptors = []
    parsed: dict[str, Any] = {}
    input_ids: set[str] = set()
    for inp in inputs:
        descriptor, value = _load_input(inp, root)
        if descriptor["id"] in input_ids:
            _fail("duplicate_input_id", f"input id {descriptor['id']!r} is repeated")
        input_ids.add(descriptor["id"])
        descriptors.append(descriptor)
        parsed[descriptor["id"]] = value

    operations = spec["operations"]
    if not isinstance(operations, list) or not 1 <= len(operations) <= MAX_OPERATIONS:
        _fail("invalid_operations", f"spec needs 1..{MAX_OPERATIONS} operations")
    seen_ops: set[str] = set()
    ctx = {"input_ids": input_ids, "parsed": parsed, "seen_ops": seen_ops}
    for op in operations:
        if not isinstance(op, dict):
            _fail("invalid_operation", "each operation must be an object")
        op_id = op.get("id")
        _identifier(op_id, "operation id")
        if op_id in input_ids or op_id in seen_ops:
            _fail("duplicate_operation_id", f"operation id {op_id!r} is repeated")
        kind = op.get("op")
        if not isinstance(kind, str) or kind not in _OP_VALIDATORS:
            _fail("unknown_operation", f"operation {op_id!r} has unknown kind {kind!r}")
        _OP_VALIDATORS[kind](op, ctx)
        seen_ops.add(op_id)

    outputs = spec["outputs"]
    if not isinstance(outputs, list) or not 1 <= len(outputs) <= MAX_OUTPUTS:
        _fail("invalid_outputs", f"spec needs 1..{MAX_OUTPUTS} outputs")
    seen_outputs = set()
    for name in outputs:
        _identifier(name, "output name")
        if name in seen_outputs:
            _fail("duplicate_output", f"output {name!r} is repeated")
        if name not in seen_ops:
            _fail("unknown_output", f"output {name!r} is not an operation")
        seen_outputs.add(name)
    return spec, descriptors, parsed


def validate_spec(spec, root) -> dict:
    """Validate a spec against a root of frozen inputs and return it unchanged."""
    normalized, _descriptors, _parsed = _validate_and_load(spec, root)
    return normalized


# ---------------------------------------------------------------- execution helpers


def _source_value(source: tuple[str, str], parsed: dict[str, Any], results: dict[str, Any]) -> Any:
    kind, name = source
    if kind == "input":
        return parsed[name]
    if name not in results:
        _fail("forward_reference", f"result {name!r} is not available yet")
    return results[name]


def _traverse(value: Any, path: list) -> Any:
    current = value
    for part in path:
        if isinstance(part, str):
            if not isinstance(current, dict) or part not in current:
                _fail("path_not_found", f"JSON path component {part!r} does not exist")
            current = current[part]
        else:
            if not isinstance(current, list) or part >= len(current):
                _fail("path_not_found", f"JSON array index {part} is out of range")
            current = current[part]
    return current


def _check_result(value: Any) -> None:
    _validate_json_value(value)
    size = len(canonical_bytes(value))
    if size > MAX_RESULT_BYTES:
        _fail("result_too_large", f"an operation result exceeds {MAX_RESULT_BYTES} canonical bytes")


def _json_select(op: dict, parsed: dict, results: dict) -> Any:
    value = _source_value(_source_ref(op, set(parsed), set(results)), parsed, results)
    return _traverse(value, op["path"])


def _json_count(op: dict, parsed: dict, results: dict) -> int:
    value = _source_value(_source_ref(op, set(parsed), set(results)), parsed, results)
    value = _traverse(value, op["path"])
    if isinstance(value, (list, dict)):
        return len(value)
    _fail("not_countable", f"operation {op['id']!r} target is not an array or object")


def _csv_table_for(op: dict, parsed: dict) -> _CsvTable:
    table = parsed.get(op["input"])
    if not isinstance(table, _CsvTable):
        _fail("input_format", f"operation {op['id']!r} needs a CSV input")
    return table


def _numeric_cells(table: _CsvTable, index: int, policy: str) -> tuple[list[Fraction], int]:
    values: list[Fraction] = []
    missing = 0
    for row in table.rows:
        cell = row[index]
        if cell == "":
            missing += 1
            if policy == "error":
                _fail("missing_value", f"CSV column {table.header[index]!r} has a missing value")
            if policy == "zero":
                values.append(Fraction(0))
            continue
        number = _strict_decimal(cell)
        if number is None:
            _fail("type_mismatch", f"CSV column {table.header[index]!r} is not numeric")
        values.append(Fraction(number))
    return values, missing


def _describe_column(table: _CsvTable, index: int, policy: str) -> dict:
    name = table.header[index]
    kind = _column_type(table, index)
    if kind == "number":
        values, missing = _numeric_cells(table, index, policy)
        if not values:
            _fail("no_values", f"CSV column {name!r} has no numeric values")
        ordered = sorted(values)
        total = sum(ordered, Fraction(0))
        n = len(ordered)
        if n % 2:
            median = ordered[n // 2]
        else:
            median = (ordered[n // 2 - 1] + ordered[n // 2]) / 2
        mean = total / n
        variance = sum((item - mean) ** 2 for item in ordered) / n
        with localcontext() as context:
            context.prec = DECIMAL_PRECISION
            context.rounding = ROUND_HALF_EVEN
            stddev = (Decimal(variance.numerator) / Decimal(variance.denominator)).sqrt()
        return {
            "name": name,
            "type": "number",
            "count": n,
            "missing": missing,
            "sum": _fraction_to_decimal(total),
            "mean": _fraction_to_decimal(mean),
            "median": _fraction_to_decimal(median),
            "min": _fraction_to_decimal(ordered[0]),
            "max": _fraction_to_decimal(ordered[-1]),
            "population_stddev": _fraction_to_decimal(Fraction(stddev)),
        }
    if kind == "text":
        distinct = set()
        missing = 0
        for row in table.rows:
            cell = row[index]
            if cell == "":
                missing += 1
                if policy == "error":
                    _fail("missing_value", f"CSV column {name!r} has a missing value")
                continue
            distinct.add(cell)
        return {"name": name, "type": "text", "count": len(table.rows) - missing,
                "missing": missing, "distinct": len(distinct)}
    missing = len(table.rows)
    if policy == "error" and missing:
        _fail("missing_value", f"CSV column {name!r} has only missing values")
    return {"name": name, "type": "empty", "count": 0, "missing": missing, "distinct": 0}


def _csv_describe(op: dict, parsed: dict, results: dict) -> dict:
    table = _csv_table_for(op, parsed)
    names = op.get("columns", table.header)
    return {
        "rows": len(table.rows),
        "missing_policy": op["missing"],
        "columns": [_describe_column(table, table.column_index(name), op["missing"]) for name in names],
    }


def _number_literal(value: Any) -> bool:
    return not isinstance(value, bool) and (type(value) is int or isinstance(value, Decimal))


def _compare_number(left: Decimal, predicate: dict) -> bool:
    kind = predicate["op"]
    right = predicate["value"]
    if kind == "eq":
        return left == right
    if kind == "ne":
        return left != right
    if kind == "lt":
        return left < right
    if kind == "lte":
        return left <= right
    if kind == "gt":
        return left > right
    if kind == "gte":
        return left >= right
    _fail("unknown_predicate", f"unknown numeric predicate {kind!r}")


def _match_cell(cell: str, column_type: str, predicate: dict, policy: str, column: str) -> bool:
    if cell == "":
        if policy == "error":
            _fail("missing_value", f"CSV column {column!r} has a missing value")
        if policy == "skip":
            return False
        if not _number_literal(predicate["value"]):
            _fail("missing_policy_not_applicable", "missing 'zero' policy needs a numeric predicate")
        return _compare_number(Decimal(0), predicate)
    if column_type == "number" or column_type == "empty":
        if not _number_literal(predicate["value"]):
            _fail("type_mismatch", f"CSV column {column!r} is numeric but the predicate value is text")
        number = _strict_decimal(cell)
        if number is None:
            _fail("type_mismatch", f"CSV column {column!r} is not numeric")
        return _compare_number(number, predicate)
    if predicate["op"] == "contains":
        return predicate["value"] in cell
    if _number_literal(predicate["value"]):
        _fail("type_mismatch", f"CSV column {column!r} is text but the predicate value is numeric")
    if predicate["op"] == "eq":
        return cell == predicate["value"]
    if predicate["op"] == "ne":
        return cell != predicate["value"]
    _fail("type_mismatch", f"predicate {predicate['op']!r} needs a numeric column")


def _csv_filter(op: dict, parsed: dict, results: dict) -> dict:
    table = _csv_table_for(op, parsed)
    index = table.column_index(op["column"])
    column_type = _column_type(table, index)
    count = 0
    missing = 0
    for row in table.rows:
        if row[index] == "":
            missing += 1
        if _match_cell(row[index], column_type, op["predicate"], op["missing"], op["column"]):
            count += 1
    return {"rows": len(table.rows), "count": count, "missing": missing,
            "column": op["column"], "predicate": op["predicate"],
            "missing_policy": op["missing"]}


def _csv_group(op: dict, parsed: dict, results: dict) -> dict:
    table = _csv_table_for(op, parsed)
    group_index = table.column_index(op["group"])
    sum_index = table.column_index(op["sum"])
    filtered = 0
    excluded = 0
    groups: dict[str, list] = {}
    filter_item = op.get("filter")
    filter_index = -1
    filter_type = ""
    if filter_item is not None:
        filter_index = table.column_index(filter_item["column"])
        filter_type = _column_type(table, filter_index)
    for row in table.rows:
        if filter_item is not None:
            if not _match_cell(row[filter_index], filter_type, filter_item["predicate"],
                               filter_item["missing"], filter_item["column"]):
                excluded += 1
                continue
        filtered += 1
        group_cell = row[group_index]
        if group_cell == "":
            if op["missing"] == "error":
                _fail("missing_value", f"CSV group column {op['group']!r} has a missing value")
            if op["missing"] == "skip":
                excluded += 1
                continue
            group_cell = "0"
        sum_cell = row[sum_index]
        if sum_cell == "":
            if op["missing"] == "error":
                _fail("missing_value", f"CSV sum column {op['sum']!r} has a missing value")
            if op["missing"] == "skip":
                excluded += 1
                continue
            value = Fraction(0)
        else:
            number = _strict_decimal(sum_cell)
            if number is None:
                _fail("type_mismatch", f"CSV sum column {op['sum']!r} is not numeric")
            value = Fraction(number)
        entry = groups.setdefault(group_cell, [Fraction(0), 0])
        entry[0] += value
        entry[1] += 1
    return {
        "rows": len(table.rows),
        "filtered": filtered,
        "excluded": excluded,
        "groups": [
            {"group": key, "n": groups[key][1], "sum": _fraction_to_decimal(groups[key][0])}
            for key in sorted(groups)
        ],
    }


def _table_rows(result: Any, label: str) -> tuple[list[dict], list[str]]:
    if isinstance(result, dict) and isinstance(result.get("rows"), list) and isinstance(result.get("columns"), list):
        rows = result["rows"]
        columns = result["columns"]
        if not all(isinstance(row, dict) for row in rows) or not all(isinstance(name, str) for name in columns):
            _fail("result_not_table", f"{label} is not a table")
        return rows, columns
    if isinstance(result, dict) and isinstance(result.get("groups"), list):
        rows = [{"group": item["group"], "n": item["n"], "sum": item["sum"]}
                for item in result["groups"]]
        return rows, ["group", "n", "sum"]
    _fail("result_not_table", f"{label} is not a table result")


def _table_build(op: dict, parsed: dict, results: dict) -> dict:
    if "columns" in op:
        source = _source_ref(op, set(parsed), set(results))
        base = _source_value(source, parsed, results)
        columns = []
        arrays = []
        for column in op["columns"]:
            value = _traverse(base, column["path"])
            if not isinstance(value, list):
                _fail("not_an_array", f"table.build column {column['name']!r} is not an array")
            if len(value) > MAX_ROWS:
                _fail("too_many_rows", f"table.build column {column['name']!r} exceeds {MAX_ROWS} rows")
            for cell in value:
                _scalar(cell, f"table.build column {column['name']!r} cell")
            columns.append(column["name"])
            arrays.append(value)
        lengths = {len(array) for array in arrays}
        if len(lengths) > 1:
            _fail("column_length_mismatch", "table.build column arrays have different lengths")
        count = lengths.pop() if lengths else 0
        rows = [{name: arrays[index][row] for index, name in enumerate(columns)} for row in range(count)]
        return {"n": count, "columns": columns, "rows": rows}
    rows = []
    for raw in op["rows"]:
        row = {}
        for key, cell in raw.items():
            if isinstance(cell, dict):
                name = cell["from"]
                if name in results:
                    base = results[name]
                elif name in parsed:
                    base = parsed[name]
                else:
                    _fail("forward_reference", f"operation {op['id']!r} cell {key!r} references an unknown source")
                value = _traverse(base, cell["path"])
                _scalar(value, f"operation {op['id']!r} cell {key!r}")
                row[key] = value
            else:
                row[key] = cell
        rows.append(row)
    columns = list(rows[0].keys())
    return {"n": len(rows), "columns": columns, "rows": rows}


def _stats_describe(op: dict, parsed: dict, results: dict) -> dict:
    rows, columns = _table_rows(results[op["from"]], f"operation {op['id']!r} source")
    column = op["column"]
    if column not in columns:
        _fail("unknown_column", f"table has no column {column!r}")
    values: list[Fraction] = []
    missing = 0
    for row in rows:
        cell = row.get(column)
        if cell is None or cell == "":
            missing += 1
            if op["missing"] == "error":
                _fail("missing_value", f"table column {column!r} has a missing value")
            continue
        values.append(_fraction_value(cell, f"table column {column!r}"))
    if not values:
        _fail("no_values", f"table column {column!r} has no numeric values")
    ordered = sorted(values)
    total = sum(ordered, Fraction(0))
    n = len(ordered)
    if n % 2:
        median = ordered[n // 2]
    else:
        median = (ordered[n // 2 - 1] + ordered[n // 2]) / 2
    mean = total / n
    variance = sum((item - mean) ** 2 for item in ordered) / n
    with localcontext() as context:
        context.prec = DECIMAL_PRECISION
        context.rounding = ROUND_HALF_EVEN
        stddev = (Decimal(variance.numerator) / Decimal(variance.denominator)).sqrt()
    return {
        "column": column,
        "n": n,
        "missing": missing,
        "mean": _fraction_to_decimal(mean),
        "median": _fraction_to_decimal(median),
        "min": _fraction_to_decimal(ordered[0]),
        "max": _fraction_to_decimal(ordered[-1]),
        "sum": _fraction_to_decimal(total),
        "population_stddev": _fraction_to_decimal(Fraction(stddev)),
    }


def _series(result: Any, key: str, value: str, policy: str, label: str) -> dict[str, Fraction]:
    rows, columns = _table_rows(result, label)
    if key not in columns:
        _fail("unknown_column", f"{label} has no key column {key!r}")
    if value not in columns:
        _fail("unknown_column", f"{label} has no value column {value!r}")
    series: dict[str, Fraction] = {}
    for row in rows:
        key_cell = row.get(key)
        value_cell = row.get(value)
        if key_cell is None or key_cell == "" or value_cell is None or value_cell == "":
            if policy == "error":
                _fail("missing_value", f"{label} has a missing key or value")
            continue
        if isinstance(key_cell, (dict, list)) or isinstance(value_cell, (dict, list)):
            _fail("type_mismatch", f"{label} key and value must be scalar")
        key_text = key_cell if isinstance(key_cell, str) else _canonical_text(key_cell)
        if key_text in series:
            _fail("duplicate_key", f"{label} repeats key {key_text!r}")
        series[key_text] = _fraction_value(value_cell, f"{label} value")
    return series


def _table_compare(op: dict, parsed: dict, results: dict) -> dict:
    left = _series(results[op["left"]["from"]], op["key"], op["value"], op["missing"],
                   f"operation {op['id']!r} left")
    right = _series(results[op["right"]["from"]], op["key"], op["value"], op["missing"],
                    f"operation {op['id']!r} right")
    tolerance = _parse_tolerance(op["tolerance"], f"operation {op['id']!r} tolerance")
    common = sorted(set(left) & set(right))
    only_left = sorted(set(left) - set(right))
    only_right = sorted(set(right) - set(left))
    equal = 0
    differing = []
    max_diff = Fraction(0)
    total_diff = Fraction(0)
    for key in common:
        diff = abs(left[key] - right[key])
        if diff <= tolerance:
            equal += 1
        else:
            differing.append(key)
        total_diff += diff
        if diff > max_diff:
            max_diff = diff
    return {
        "left_n": len(left),
        "right_n": len(right),
        "matched": len(common),
        "missing": len(only_left),
        "extra": len(only_right),
        "equal": equal,
        "differing": len(differing),
        "sum_abs_diff": _fraction_to_decimal(total_diff),
        "max_abs_diff": _fraction_to_decimal(max_diff),
        "tolerance": _fraction_to_decimal(tolerance),
        "missing_keys": only_left[:32],
        "extra_keys": only_right[:32],
        "differing_keys": differing[:32],
    }


def _operand_raw(value: dict, results: dict, label: str) -> Any:
    if "value" in value:
        return value["value"]
    result = results.get(value["from"])
    if "field" in value:
        if not isinstance(result, dict) or value["field"] not in result:
            _fail("missing_field", f"{label} field {value['field']!r} does not exist")
        result = result[value["field"]]
    return result


def _operand_value(value: dict, results: dict, label: str) -> Fraction:
    return _fraction_value(_operand_raw(value, results, label), label)


def _numeric_ratio(op: dict, parsed: dict, results: dict) -> dict:
    numerator = _operand_value(op["numerator"], results, f"operation {op['id']!r} numerator")
    denominator = _operand_value(op["denominator"], results, f"operation {op['id']!r} denominator")
    if denominator == 0:
        _fail("zero_denominator", f"operation {op['id']!r} denominator is zero")
    ratio = numerator / denominator
    result = {
        "numerator": _operand_raw(op["numerator"], results, f"operation {op['id']!r} numerator"),
        "denominator": _operand_raw(op["denominator"], results, f"operation {op['id']!r} denominator"),
        "fraction": _fraction_text(ratio),
        "decimal": _fraction_to_decimal(ratio),
    }
    if "expected" in op:
        expected = Fraction(op["expected"])
        tolerance = _parse_tolerance(op["tolerance"], f"operation {op['id']!r} tolerance")
        difference = abs(ratio - expected)
        result["expected"] = _fraction_to_decimal(expected)
        result["difference"] = _fraction_to_decimal(difference)
        result["tolerance"] = _fraction_to_decimal(tolerance)
        result["within_tolerance"] = difference <= tolerance
    return result


def _numeric_unit(op: dict, parsed: dict, results: dict) -> dict:
    value = _operand_value(op["value"], results, f"operation {op['id']!r} value")
    from_group, from_factor = UNITS[op["from_unit"]]
    to_group, to_factor = UNITS[op["to_unit"]]
    if from_group != to_group:
        _fail("unit_mismatch", f"operation {op['id']!r} units are incompatible")
    factor = from_factor / to_factor
    return {
        "from_unit": op["from_unit"],
        "to_unit": op["to_unit"],
        "group": from_group,
        "factor": _fraction_text(factor),
        "result": _fraction_to_decimal(value * factor),
    }


_OP_EXECUTORS = {
    "json.select": _json_select,
    "json.count": _json_count,
    "csv.describe": _csv_describe,
    "csv.filter_count": _csv_filter,
    "csv.group_sum": _csv_group,
    "csv.standardized_rate": _standardized_rate,
    "numeric.ratio": _numeric_ratio,
    "numeric.unit_convert": _numeric_unit,
    "table.build": _table_build,
    "table.compare": _table_compare,
    "stats.describe": _stats_describe,
}


def _run_operations(spec: dict, parsed: dict[str, Any]) -> tuple[list[dict], dict[str, Any]]:
    results: dict[str, Any] = {}
    records = []
    for op in spec["operations"]:
        try:
            value = _OP_EXECUTORS[op["op"]](op, parsed, results)
        except AnalysisError as exc:
            raise AnalysisError(exc.code, f"operation {op['id']!r}: {exc.message}") from None
        _check_result(value)
        results[op["id"]] = value
        records.append({
            "id": op["id"],
            "op": op["op"],
            "result": value,
            "result_sha256": sha256_bytes(canonical_bytes(value)),
        })
    return records, results


def _build_result(spec: dict, results: dict[str, Any]) -> dict:
    return {
        "schema": RESULT_SCHEMA,
        "spec": {"id": spec["id"], "version": spec["version"]},
        "outputs": {name: results[name] for name in spec["outputs"]},
    }


def _build_receipt(spec: dict, descriptors: list[dict], records: list[dict],
                   result_bytes: bytes) -> dict:
    return {
        "schema": RECEIPT_SCHEMA,
        "algorithm": {"name": "deterministic-analysis", "version": ALGORITHM_VERSION},
        "spec": spec,
        "spec_sha256": spec_sha256(spec),
        "inputs": descriptors,
        "operations": records,
        "outputs": list(spec["outputs"]),
        "result_sha256": sha256_bytes(result_bytes),
        "result_bytes": len(result_bytes),
        "environment": {
            "python_version": platform.python_version(),
            "python_implementation": platform.python_implementation(),
            "module_version": MODULE_VERSION,
            "algorithm_version": ALGORITHM_VERSION,
            "decimal_precision": DECIMAL_PRECISION,
            "canonical_json": "sorted-ascii-compact",
        },
        "scope": SCOPE,
    }


def _render_markdown(spec: dict, receipt: dict) -> str:
    lines = [
        f"# {spec['title']}",
        "",
        f"- Spec: `{spec['id']}` version `{spec['version']}`",
        f"- Spec SHA-256: `{receipt['spec_sha256']}`",
        f"- Result SHA-256: `{receipt['result_sha256']}`",
        f"- Algorithm: `{receipt['algorithm']['version']}`",
        f"- Python: `{receipt['environment']['python_version']}` "
        f"({receipt['environment']['python_implementation']})",
        "",
        "## Inputs",
        "",
        "| ID | Format | Path | SHA-256 |",
        "| --- | --- | --- | --- |",
    ]
    for item in receipt["inputs"]:
        lines.append(f"| `{item['id']}` | {item['format']} | `{item['path']}` | `{item['sha256']}` |")
    lines.extend(["", "## Operations", ""])
    for record in receipt["operations"]:
        lines.append(f"- `{record['id']}` (`{record['op']}`)")
    lines.extend(["", "## Outputs", ""])
    result = {
        "schema": RESULT_SCHEMA,
        "spec": {"id": spec["id"], "version": spec["version"]},
        "outputs": {name: _result_by_name(receipt, name) for name in receipt["outputs"]},
    }
    for name in receipt["outputs"]:
        lines.extend([f"### `{name}`", "", "```json", _pretty_json(result["outputs"][name]), "```", ""])
    lines.extend(["## Scope", "", receipt["scope"], ""])
    return "\n".join(lines)


def _result_by_name(receipt: dict, name: str) -> Any:
    for record in receipt["operations"]:
        if record["id"] == name:
            return record["result"]
    _fail("unknown_output", f"receipt has no operation {name!r}")


# ---------------------------------------------------------------- public API


def load_spec(path) -> dict:
    """Read a spec file without validating it against a root."""
    try:
        target = Path(path)
        size = target.stat().st_size
    except OSError as exc:
        _fail("spec_unreadable", f"cannot inspect spec: {exc}")
    if size > MAX_SPEC_BYTES:
        _fail("spec_too_large", f"spec exceeds {MAX_SPEC_BYTES} bytes")
    try:
        blob = target.read_bytes()
    except OSError as exc:
        _fail("spec_unreadable", f"cannot read spec: {exc}")
    text = _decode_utf8(blob, "spec")
    spec = _parse_json_text(text, "spec")
    if not isinstance(spec, dict):
        _fail("invalid_spec", "spec must be a JSON object")
    return spec


def run_spec(spec, root, out_dir) -> dict:
    """Validate, execute and write result/receipt/Markdown into a new directory."""
    normalized, descriptors, parsed = _validate_and_load(spec, root)
    records, results = _run_operations(normalized, parsed)
    result = _build_result(normalized, results)
    result_bytes = canonical_bytes(result)
    receipt = _build_receipt(normalized, descriptors, records, result_bytes)
    receipt_bytes = canonical_bytes(receipt)
    markdown = _render_markdown(normalized, receipt).encode("utf-8")

    out = Path(out_dir)
    if out.exists():
        _fail("output_exists", f"output directory already exists: {out}")
    try:
        out.mkdir()
    except OSError as exc:
        _fail("output_error", f"cannot create output directory: {exc}")
    try:
        (out / "result.json").write_bytes(result_bytes)
        (out / "receipt.json").write_bytes(receipt_bytes)
        (out / "result.md").write_bytes(markdown)
    except OSError as exc:
        _fail("output_error", f"cannot write output files: {exc}")
    return receipt


_RECEIPT_FIELDS = {
    "schema", "algorithm", "spec", "spec_sha256", "inputs", "operations", "outputs",
    "result_sha256", "result_bytes", "environment", "scope",
}


def verify_spec(spec, receipt, root, result_path=None) -> dict:
    """Recompute a spec and compare the result and receipt without repairing them."""
    if not isinstance(receipt, dict):
        _fail("invalid_receipt", "receipt must be a JSON object")
    extra = set(receipt) - _RECEIPT_FIELDS
    if extra:
        _fail("receipt_mismatch", f"receipt has unexpected fields {sorted(extra)}")
    missing = _RECEIPT_FIELDS - set(receipt)
    if missing:
        _fail("receipt_mismatch", f"receipt is missing fields {sorted(missing)}")
    if receipt.get("schema") != RECEIPT_SCHEMA:
        _fail("receipt_mismatch", f"receipt schema must be {RECEIPT_SCHEMA}")

    normalized, descriptors, parsed = _validate_and_load(spec, root)
    expected_sha = spec_sha256(normalized)
    if receipt.get("spec_sha256") != expected_sha:
        _fail("spec_mismatch", "receipt records a different spec SHA-256")
    if canonical_bytes(receipt.get("spec")) != canonical_bytes(normalized):
        _fail("spec_mismatch", "receipt embeds a different spec")
    expected_algorithm = {"name": "deterministic-analysis", "version": ALGORITHM_VERSION}
    if canonical_bytes(receipt.get("algorithm")) != canonical_bytes(expected_algorithm):
        _fail("algorithm_mismatch", "receipt algorithm name or version is unavailable")

    records, results = _run_operations(normalized, parsed)
    result = _build_result(normalized, results)
    result_bytes = canonical_bytes(result)
    expected = _build_receipt(normalized, descriptors, records, result_bytes)

    if canonical_bytes(receipt.get("inputs")) != canonical_bytes(descriptors):
        _fail("input_mismatch", "receipt input descriptors differ from the frozen inputs")
    if canonical_bytes(receipt.get("outputs")) != canonical_bytes(normalized["outputs"]):
        _fail("receipt_mismatch", "receipt outputs differ from the spec")
    actual_ops = receipt.get("operations")
    if not isinstance(actual_ops, list) or len(actual_ops) != len(records):
        _fail("receipt_mismatch", "receipt operation list differs in length")
    for actual, wanted in zip(actual_ops, records):
        if not isinstance(actual, dict):
            _fail("receipt_mismatch", "receipt operation entry is not an object")
        if actual.get("id") != wanted["id"] or actual.get("op") != wanted["op"]:
            _fail("receipt_mismatch", f"receipt operation {wanted['id']!r} identity differs")
        if canonical_bytes(actual.get("result")) != canonical_bytes(wanted["result"]):
            _fail("operation_mismatch", f"receipt operation {wanted['id']!r} result differs")
        if actual.get("result_sha256") != wanted["result_sha256"]:
            _fail("operation_mismatch", f"receipt operation {wanted['id']!r} hash differs")
    if receipt.get("result_sha256") != expected["result_sha256"]:
        _fail("result_mismatch", "receipt result SHA-256 does not match the recomputation")
    if receipt.get("result_bytes") != expected["result_bytes"]:
        _fail("result_mismatch", "receipt result byte count does not match the recomputation")
    if canonical_bytes(receipt.get("environment")) != canonical_bytes(expected["environment"]):
        _fail("environment_mismatch",
              "receipt environment (interpreter/algorithm parameters) differs from this host")
    if receipt.get("scope") != expected["scope"]:
        _fail("receipt_mismatch", "receipt scope statement differs")
    if canonical_bytes(receipt) != canonical_bytes(expected):
        _fail("receipt_mismatch", "receipt differs from the recomputed canonical receipt")

    result_file_checked = False
    if result_path is not None:
        try:
            supplied = Path(result_path).read_bytes()
        except OSError as exc:
            _fail("result_file_missing", f"cannot read supplied result file: {exc}")
        if supplied != result_bytes:
            _fail("result_file_mismatch", "supplied result.json bytes differ from the recomputation")
        result_file_checked = True

    return {
        "status": "verified",
        "spec_sha256": expected_sha,
        "receipt_sha256": sha256_bytes(canonical_bytes(receipt)),
        "result_sha256": expected["result_sha256"],
        "result_bytes": expected["result_bytes"],
        "operations": len(records),
        "inputs": [{"id": item["id"], "sha256": item["sha256"]} for item in descriptors],
        "environment": expected["environment"],
        "result_file_checked": result_file_checked,
        "matches": True,
    }


# ---------------------------------------------------------------- selfcheck


def _selfcheck() -> dict:
    with tempfile.TemporaryDirectory(prefix="commons-analysis-selfcheck-") as raw:
        root = Path(raw)
        data_blob = canonical_bytes({
            "items": [1, 2, 3, 4],
            "nested": {"ids": ["a", "b", "c"], "vs": [1, 2, 4]},
            "label": "selfcheck",
        })
        csv_blob = b"id,group,value,label\na,x,1,alpha\nb,x,2,beta\nc,y,4,gamma\nd,y,,delta\n"
        (root / "data.json").write_bytes(data_blob)
        (root / "table.csv").write_bytes(csv_blob)
        spec = {
            "schema": SPEC_SCHEMA,
            "id": "selfcheck",
            "version": 1,
            "title": "Deterministic analysis selfcheck",
            "inputs": [
                {"id": "data", "path": "data.json", "sha256": sha256_bytes(data_blob),
                 "format": "json", "origin": "selfcheck fixture", "license": "selfcheck fixture"},
                {"id": "table", "path": "table.csv", "sha256": sha256_bytes(csv_blob),
                 "format": "csv", "origin": "selfcheck fixture", "license": "selfcheck fixture"},
            ],
            "operations": [
                {"id": "items", "op": "json.select", "input": "data", "path": ["items"]},
                {"id": "item_count", "op": "json.count", "input": "data", "path": ["items"]},
                {"id": "described", "op": "csv.describe", "input": "table", "missing": "skip"},
                {"id": "zero_value", "op": "csv.filter_count", "input": "table", "column": "value",
                 "predicate": {"op": "eq", "value": 0}, "missing": "zero"},
                {"id": "by_group", "op": "csv.group_sum", "input": "table", "group": "group",
                 "sum": "value", "missing": "skip"},
                {"id": "rows", "op": "table.build", "input": "data", "columns": [
                    {"name": "id", "path": ["nested", "ids"]},
                    {"name": "v", "path": ["nested", "vs"]},
                ]},
                {"id": "same", "op": "table.compare", "left": {"from": "rows"},
                 "right": {"from": "rows"}, "key": "id", "value": "v",
                 "tolerance": "0", "missing": "error"},
                {"id": "ratio", "op": "numeric.ratio", "numerator": {"from": "item_count"},
                 "denominator": {"from": "described", "field": "rows"}},
                {"id": "percent", "op": "numeric.unit_convert", "value": {"from": "ratio", "field": "decimal"},
                 "from_unit": "fraction", "to_unit": "percent"},
                {"id": "stats", "op": "stats.describe", "from": "rows", "column": "v", "missing": "error"},
            ],
            "outputs": ["items", "described", "by_group", "same", "percent", "stats"],
            "notes": "Offline selfcheck over generated fixtures.",
        }
        first = root / "out-1"
        second = root / "out-2"
        first_receipt = run_spec(spec, root, first)
        verified = verify_spec(spec, first_receipt, root, first / "result.json")
        second_receipt = run_spec(spec, root, second)
        checks = ["run", "verify", "result_file", "deterministic_rerun"]
        if (first / "result.json").read_bytes() != (second / "result.json").read_bytes():
            _fail("selfcheck_failed", "fresh reruns produced different result bytes")
        if canonical_bytes(first_receipt) != canonical_bytes(second_receipt):
            _fail("selfcheck_failed", "fresh reruns produced different receipts")
        tampered = dict(first_receipt)
        tampered["scope"] = "tampered selfcheck receipt"
        try:
            verify_spec(spec, tampered, root)
        except AnalysisError:
            checks.append("tampered_receipt_rejected")
        else:
            _fail("selfcheck_failed", "a tampered receipt was accepted")
        return {
            "status": "ok",
            "checks": checks,
            "operations": len(spec["operations"]),
            "result_sha256": verified["result_sha256"],
            "python_version": platform.python_version(),
        }


# ---------------------------------------------------------------- CLI


def _summary(receipt: dict) -> dict:
    return {
        "status": "ran",
        "spec_sha256": receipt["spec_sha256"],
        "result_sha256": receipt["result_sha256"],
        "receipt_sha256": sha256_bytes(canonical_bytes(receipt)),
        "operations": len(receipt["operations"]),
        "outputs": receipt["outputs"],
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m commons_lab.analysis",
                                     description="Deterministic analysis over frozen inputs")
    sub = parser.add_subparsers(dest="command", required=True)

    run_parser = sub.add_parser("run")
    run_parser.add_argument("spec")
    run_parser.add_argument("--root", required=True)
    run_parser.add_argument("--out", required=True)

    verify_parser = sub.add_parser("verify")
    verify_parser.add_argument("spec")
    verify_parser.add_argument("receipt")
    verify_parser.add_argument("--root", required=True)
    verify_parser.add_argument("--result")

    sub.add_parser("selfcheck")

    args = parser.parse_args(argv)
    try:
        if args.command == "selfcheck":
            payload = _selfcheck()
            code = 0
        elif args.command == "run":
            receipt = run_spec(load_spec(args.spec), args.root, args.out)
            payload = _summary(receipt)
            code = 0
        else:
            spec = load_spec(args.spec)
            receipt = _load_json_file(args.receipt, MAX_RECEIPT_BYTES, "receipt")
            payload = verify_spec(spec, receipt, args.root, args.result)
            code = 0
    except AnalysisError as exc:
        payload = {"status": "failed", "code": exc.code, "message": exc.message}
        code = 2
    except OSError as exc:
        payload = {"status": "failed", "code": "io_error", "message": str(exc)}
        code = 2
    print(json.dumps(payload, sort_keys=True, indent=2, ensure_ascii=True))
    return code


def _load_json_file(path: str, limit: int, label: str) -> Any:
    try:
        target = Path(path)
        size = target.stat().st_size
    except OSError as exc:
        _fail(f"{label}_unreadable", f"cannot inspect {label}: {exc}")
    if size > limit:
        _fail(f"{label}_too_large", f"{label} exceeds {limit} bytes")
    try:
        blob = target.read_bytes()
    except OSError as exc:
        _fail(f"{label}_unreadable", f"cannot read {label}: {exc}")
    return _parse_json_text(_decode_utf8(blob, label), label)


if __name__ == "__main__":
    raise SystemExit(main())
