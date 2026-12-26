"""Operator-owned, stdin-only table, reconciliation and pipeline bundles."""

from __future__ import annotations

from typing import Any

from atr.control.authority import BehaviorRule, TrustedCase
from atr.models import Check, Json, Manifest, Program

_READER = r"""
import csv
import io
import json
import math
import sys


def read_rows(source):
    if "rows" in source:
        yield from source["rows"]
        return
    stream = io.StringIO(source["text"], newline="")
    if source.get("format", "csv") == "jsonl":
        for line in stream:
            if line.strip():
                row = json.loads(line)
                if not isinstance(row, dict):
                    raise ValueError("expected JSONL objects")
                yield row
        return
    reader = csv.reader(stream, strict=True)
    header = next(reader, [])
    if not header or not all(header) or len(header) != len(set(header)):
        raise ValueError("expected distinct nonempty column names")
    for cells in reader:
        if cells:
            yield dict(zip(header, cells, strict=True))
"""

_TABLE = r"""
def number(value):
    if isinstance(value, bool):
        raise ValueError("boolean is not a measure")
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.lstrip("+-").isdigit():
        return int(value)
    n = float(value)
    if not math.isfinite(n):
        raise ValueError("expected finite number")
    return n


def sortable(value):
    try:
        return (0, number(value))
    except (ValueError, TypeError):
        return (1, str(value))


def matches(row, condition):
    a = row[condition["field"]]
    if "value" in condition:
        op, b = condition["op"], condition["value"]
    else:
        op, = (key for key in condition if key not in ("field", "op"))
        b = condition[op]
    if op == "contains":
        return b in a
    if op == "in":
        return a in b
    if op in ("eq", "ne"):
        if type(b) in (float, int) and isinstance(a, str):
            try:
                a = number(a)
            except ValueError:
                return op == "ne"
        equal = a == b and isinstance(a, bool) == isinstance(b, bool)
        return equal if op == "eq" else not equal
    left, right = sortable(a), sortable(b)
    if left[0] != right[0]:
        raise ValueError("incompatible comparison")
    return {"gt": left > right, "gte": left >= right,
            "lt": left < right, "lte": left <= right}[op]


def ordered(rows, spec, descending=False):
    if isinstance(spec, str):
        spec = {"field": spec}
    return sorted(rows, key=lambda r: sortable(r[spec["field"]]),
                  reverse=spec.get("desc", descending))


def project(rows, columns):
    return [{key: row[key] for key in columns} for row in rows]


def aggregate(rows, spec):
    fields = spec.get("group_by", [])
    if isinstance(fields, str):
        fields = [fields]
    groups = {} if fields else {(): []}
    for row in rows:
        groups.setdefault(tuple(row[key] for key in fields), []).append(row)
    result = []
    for key, group in groups.items():
        out = dict(zip(fields, key, strict=True))
        for metric in spec["metrics"]:
            op = metric["op"]
            alias = metric.get("as", op)
            if alias in out:
                raise ValueError("duplicate result column")
            if op == "count":
                out[alias] = len(group)
            else:
                values = [number(r[metric["field"]]) for r in group]
                if op == "avg":
                    out[alias] = sum(values) / len(values) if values else None
                elif op == "sum":
                    out[alias] = sum(values)
                else:
                    out[alias] = {"min": min, "max": max}[op](values, default=None)
        result.append(out)
    return result


def table(x):
    source = read_rows(x)
    if x["operation"] == "cell":
        for index, row in enumerate(source):
            if index == x["row"]:
                return row[x["column"]]
        raise IndexError("row out of range")
    total = 0
    rows = []
    for row in source:
        total += 1
        if all(matches(row, rule) for rule in x.get("filters", [])):
            rows.append(row)
    result = {"total_rows": total, "matched_count": len(rows)}
    if x["operation"] == "aggregate":
        result["aggregates"] = aggregate(rows, x)
    else:
        if "sort" in x:
            rows = ordered(rows, x["sort"], "top_k" in x)
        rows = rows[:min(x.get("limit", len(rows)), x.get("top_k", len(rows)))]
        result["rows"] = project(rows, x["select"]) if "select" in x else rows
    return result
"""

_PIPELINE = r"""
def pipeline(x):
    steps = x["steps"]
    if not 1 <= len(steps) <= 16:
        raise ValueError("expected 1..16 steps")
    if steps[0]["op"] in ("table", "csv.parse", "jsonl", "jsonl.parse"):
        first = steps[0]
        if first["op"].startswith("jsonl"):
            x["format"] = "jsonl"
        elif first["op"] == "csv.parse":
            x["format"] = "csv"
        elif "format" in first:
            x["format"] = first["format"]
        steps = steps[1:]
    rows = read_rows(x)
    for i, step in enumerate(steps):
        op = step["op"]
        if op == "filter":
            rows = [r for r in rows if matches(r, step)]
        elif op == "select":
            rows = project(rows, step["columns"])
        elif op == "sort":
            rows = ordered(rows, step)
        elif op == "top_k":
            if "field" in step:
                rows = ordered(rows, step, True)
            rows = list(rows)[:step["k"]]
        elif op == "aggregate":
            rows = aggregate(rows, step)
        elif op in ("count", "group_count") and i == len(steps) - 1:
            if op == "count":
                return sum(1 for row in rows)
            counts = {}
            for row in rows:
                key = str(row[step["by"]])
                counts[key] = counts.get(key, 0) + 1
            return counts
        else:
            raise ValueError("invalid step or step order")
    return list(rows)
"""

_DIFF = r"""
def diff(x):
    remaining = x.get("max_changes", 100)
    result = {"changed": [], "truncated": False}

    def add(kind, key):
        nonlocal remaining
        if remaining:
            result[kind].append(key)
            remaining -= 1
        else:
            result["truncated"] = True

    def walk(a, b, path):
        if isinstance(a, list) and isinstance(b, list):
            a, b = dict(enumerate(a)), dict(enumerate(b))
        if isinstance(a, dict) and isinstance(b, dict):
            for k in sorted(a.keys() | b.keys()):
                if result["truncated"]:
                    break
                pointer = path + "/" + str(k).replace("~", "~0").replace("/", "~1")
                if k not in a:
                    add("added", pointer)
                elif k not in b:
                    add("removed", pointer)
                else:
                    walk(a[k], b[k], pointer)
        elif a != b or isinstance(a, bool) != isinstance(b, bool):
            add("changed", path)

    if x["operation"] == "json_diff":
        result.update(added=[], removed=[])
        walk(x["left"], x["right"], "")
        return result

    result.update(only_left=[], only_right=[], duplicate_keys=[])
    duplicates = set()

    def keyed(source):
        rows = read_rows({"text": source}) if isinstance(source, str) else source
        index = {}
        for row in rows:
            key = row[x["key"]]
            if key in index:
                duplicates.add(key)
            else:
                index[key] = row
        return index

    left, right = keyed(x["left"]), keyed(x["right"])
    for key in sorted(duplicates, key=str):
        add("duplicate_keys", key)
    for key in left:
        if key not in right:
            add("only_left", key)
        elif key not in duplicates and left[key] != right[key]:
            add("changed", key)
    for key in right:
        if key not in left:
            add("only_right", key)
    return result
"""


def _object(props: Json, *required: str) -> Json:
    return {
        "type": "object",
        "properties": props,
        "required": list(required),
        "additionalProperties": False,
    }


def _list(items: Json, maximum: int, minimum: int = 0) -> Json:
    return {"type": "array", "items": items, "minItems": minimum, "maxItems": maximum}


_NAME = {"type": "string", "minLength": 1, "maxLength": 512}
_COLUMNS = {**_list(_NAME, 128, 1), "uniqueItems": True}
_ROWS = _list({"type": "object"}, 100000)
_TEXT = {"type": "string", "maxLength": 131072}
_FORMAT = {"enum": ["csv", "jsonl"]}
_SOURCE = {"text": _TEXT, "format": _FORMAT, "rows": _ROWS}
_COUNT = {"type": "integer", "minimum": 0, "maximum": 100000}
_SORT = {"field": _NAME, "desc": {"type": "boolean"}}
_COMPARISONS = ("eq", "ne", "gt", "gte", "lt", "lte", "contains", "in")
_FILTER = _object(
    {"field": _NAME, "op": {"enum": list(_COMPARISONS)}, "value": {}}, "field", "op", "value"
)
_FILTER["if"] = {"properties": {"op": {"const": "in"}}}
_FILTER["then"] = {"properties": {"value": {"type": "array"}}}
_METRIC = {
    "oneOf": [
        _object({"op": {"const": "count"}, "field": _NAME, "as": _NAME}, "op"),
        _object(
            {"op": {"enum": ["sum", "min", "max", "avg"]}, "field": _NAME, "as": _NAME},
            "op",
            "field",
        ),
    ]
}
_AGG = {"group_by": {"oneOf": [_NAME, _COLUMNS]}, "metrics": _list(_METRIC, 64, 1)}


def _source(props: Json, *required: str) -> Json:
    return {
        **_object({**_SOURCE, **props}, *required),
        "oneOf": [{"required": ["text"]}, {"required": ["rows"]}],
        "dependentRequired": {"format": ["text"]},
    }


def _table_schema() -> Json:
    filters = {"filters": _list(_FILTER, 64)}
    return {
        "type": "object",
        "oneOf": [
            _source(
                {
                    "operation": {"const": "query"},
                    **filters,
                    "select": _COLUMNS,
                    "sort": {"oneOf": [_NAME, _object(_SORT, "field")]},
                    "limit": _COUNT,
                    "top_k": _COUNT,
                },
                "operation",
            ),
            _source(
                {"operation": {"const": "cell"}, "row": _COUNT, "column": _NAME},
                "operation",
                "row",
                "column",
            ),
            _source(
                {"operation": {"const": "aggregate"}, **filters, **_AGG}, "operation", "metrics"
            ),
        ],
    }


def _diff_schema() -> Json:
    bound = {"max_changes": {"type": "integer", "minimum": 1, "maximum": 10000}}
    table = {"oneOf": [_TEXT, _ROWS]}
    return {
        "type": "object",
        "oneOf": [
            _object(
                {"operation": {"const": "json_diff"}, "left": {}, "right": {}, **bound},
                "operation",
                "left",
                "right",
            ),
            _object(
                {
                    "operation": {"const": "table_diff"},
                    "left": table,
                    "right": table,
                    "key": _NAME,
                    **bound,
                },
                "operation",
                "left",
                "right",
                "key",
            ),
        ],
    }


def _pipeline_schema() -> Json:
    def step(name: str, props: Json, *required: str) -> Json:
        return _object({"op": {"const": name}, **props}, "op", *required)

    steps = [
        step("table", {"format": _FORMAT}),
        step("csv.parse", {}),
        step("jsonl", {}),
        step("jsonl.parse", {}),
        step("group_count", {"by": _NAME}, "by"),
        step("aggregate", _AGG, "metrics"),
        step("select", {"columns": _COLUMNS}, "columns"),
        step("sort", _SORT, "field"),
        step("top_k", {**_SORT, "k": _COUNT}, "k"),
        step("count", {}),
        *(
            step(
                "filter", {"field": _NAME, op: {"type": "array"} if op == "in" else {}}, "field", op
            )
            for op in _COMPARISONS
        ),
    ]
    return _source(
        {"operation": {"const": "run"}, "steps": _list({"oneOf": steps}, 16, 1)}, "steps"
    )


def high_roi_builtins() -> list[tuple[Program, list[TrustedCase], BehaviorRule]]:
    """Independent fixed examples are reviewed by the host before admitting each version."""
    examples: dict[str, list[tuple[Json, Any]]] = {
        "table": [
            (
                {
                    "operation": "query",
                    "text": "id,n\n01,4\n02,9\n",
                    "select": ["id"],
                    "filters": [{"field": "n", "op": "gte", "value": 5}],
                },
                {"total_rows": 2, "matched_count": 1, "rows": [{"id": "02"}]},
            ),
            ({"operation": "cell", "text": 'id,n\n01,"x,y"\n', "row": 0, "column": "n"}, "x,y"),
            (
                {
                    "operation": "aggregate",
                    "rows": [{"n": 2}, {"n": 4}],
                    "metrics": [{"op": "avg", "field": "n"}],
                },
                {"total_rows": 2, "matched_count": 2, "aggregates": [{"avg": 3.0}]},
            ),
        ],
        "diff": [
            (
                {"operation": "json_diff", "left": {"a/b": 1}, "right": {"a/b": 2}},
                {"added": [], "removed": [], "changed": ["/a~1b"], "truncated": False},
            ),
            (
                {
                    "operation": "table_diff",
                    "left": [{"k": "a"}],
                    "right": [{"k": "b"}],
                    "key": "k",
                },
                {
                    "only_left": ["a"],
                    "only_right": ["b"],
                    "changed": [],
                    "duplicate_keys": [],
                    "truncated": False,
                },
            ),
        ],
        "pipeline": [
            (
                {
                    "text": '{"id":"A","n":1}\n{"id":"B","n":3}',
                    "steps": [
                        {"op": "jsonl.parse"},
                        {"op": "filter", "field": "n", "gt": 2},
                        {"op": "group_count", "by": "id"},
                    ],
                },
                {"B": 1},
            ),
            ({"rows": [], "steps": [{"op": "count"}]}, 0),
        ],
    }
    bundles = []
    for name, description, schema, source in (
        (
            "table",
            "CSV / JSONL query, aggregate or zero-based cell lookup",
            _table_schema(),
            _TABLE,
        ),
        ("diff", "Compare JSON paths or keyed CSV tables", _diff_schema(), _DIFF),
        (
            "pipeline",
            "Filter, group and project rows in up to 16 steps",
            _pipeline_schema(),
            _TABLE + _PIPELINE,
        ),
    ):
        tool = "native." + name
        code = (
            _READER
            + source
            + f"\nvalue = {name}(json.load(sys.stdin))\n"
            + (
                f'json.dump({{"tool": {tool!r}, "value": value}}, sys.stdout, ensure_ascii=False, allow_nan=False)\n'
            )
        )
        program = Program(
            manifest=Manifest(
                id=tool,
                version="v1",
                scope="global",
                description=description,
                aliases=[name],
                kind="script",
                side_effect="pure",
                entrypoint=["python", "/tool/main.py"],
                input_schema=schema,
                output_schema=_object({"tool": {"const": tool}, "value": {}}, "tool", "value"),
            ),
            files={"main.py": code},
        )
        cases = [
            TrustedCase(
                name=f"{name} example {i}",
                inputs=inputs,
                rule=BehaviorRule(checks=[Check(expected={"tool": tool, "value": expected})]),
            )
            for i, (inputs, expected) in enumerate(examples[name], 1)
        ]
        rule = BehaviorRule(checks=[Check(expected_path="tool", expected=tool)])
        bundles.append((program, cases, rule))
    return bundles
