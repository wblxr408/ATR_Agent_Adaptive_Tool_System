"""Bounded answer projections for native and workflow outputs."""

from __future__ import annotations

import json
from typing import Any

from atr.models import Json

_ANSWERS = ("selected", "value", "summary", "aggregates", "diff")
_MISSING = object()


def _lookup(data: Json, path: str) -> Any:
    if path in data:
        return data[path]
    node: Any = data
    for part in path.split("."):
        if not isinstance(node, dict) or part not in node:
            return _MISSING
        node = node[part]
    return node


def _size(value: Json) -> int:
    # Includes spaces and ASCII escapes, also bounds compact UTF-8 serialization.
    return len(json.dumps(value))


def build_compact_receipt(
    raw_payload: Json,
    *,
    budget_bytes: int = 960,
    artifact_ref: str | None = None,
    fields: list[str] | None = None,
) -> Json:
    data = dict(raw_payload)
    selected = _lookup(data, "select.value")
    if selected is not _MISSING:
        data.setdefault("selected", selected)
    rows = _lookup(data, "parse.value")
    if rows is _MISSING:
        rows = data.get("rows")
    value = data.get("value")
    if isinstance(value, list):
        rows = value
    if isinstance(value, dict) and "rows" in value:
        rows = value["rows"]
        for key, child in value.items():
            if key in _ANSWERS or not isinstance(child, (dict, list)):
                data.setdefault(key, child)
    if isinstance(rows, list):
        data.setdefault("row_count", len(rows))

    answers: Json = {}
    for path in fields or ():
        item = _lookup(data, path)
        if path == "select.value" and item is _MISSING:
            item = data.get("selected", _MISSING)
        if item is _MISSING and isinstance(value, dict):
            item = _lookup(value, path)
        if item is not _MISSING:
            answers[path] = item
    if not fields:
        for name in _ANSWERS:
            if name in data and not (
                name == "value" and isinstance(rows, list) and isinstance(value, (list, dict))
            ):
                answers[name] = data[name]
        for name, item in data.items():
            if name not in ("row_count", "tool", "artifact_ref") and not isinstance(
                item, (list, dict)
            ):
                answers.setdefault(name, item)
        if not answers and "value" in data:
            answers["value"] = value

    result = answers.copy()
    if _size(answers) > budget_bytes:
        marker: Json = {"truncated": True, "artifact_ref": artifact_ref, "prefix": ""}
        if _size(marker) > budget_bytes:
            marker["artifact_ref"] = None
        # Reserve the marker before packing small answers. A large first field
        # must not evict a later selection, even when it fits by itself.
        result = marker.copy()
        overflow = []
        for name in sorted(
            answers,
            key=lambda key: (key not in ("selected", "select.value"), _size({key: answers[key]})),
        ):
            if name not in marker and _size({**result, name: answers[name]}) + 1 <= budget_bytes:
                result[name] = answers[name]
            else:
                overflow.append(name)
        key = overflow[0]
        answer = answers[key]
        if _size({**result, "field": key}) + 12 <= budget_bytes:
            result["field"] = key
        text = answer if isinstance(answer, str) else json.dumps(answer, ensure_ascii=False)
        lo, hi = 0, min(len(text), budget_bytes)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if _size({**result, "prefix": text[:mid]}) <= budget_bytes:
                lo = mid
            else:
                hi = mid - 1
        result["prefix"] = text[:lo]
        return result if _size(result) <= budget_bytes else {"truncated": True}
    extras = {}
    if "row_count" in data:
        extras["row_count"] = data["row_count"]
    if artifact_ref is not None:
        extras["artifact_ref"] = artifact_ref
    omitted_rows = False
    if not fields and isinstance(rows, list) and "value" not in result:
        if len(rows) <= budget_bytes:
            extras["rows"] = rows
        else:
            omitted_rows = True
    for key, item in extras.items():
        if key not in result and _size({**result, key: item}) <= budget_bytes:
            result[key] = item
        elif key == "rows":
            omitted_rows = True
    if omitted_rows and "truncated" not in result:
        if _size({**result, "truncated": True}) <= budget_bytes:
            result["truncated"] = True
        elif (
            "artifact_ref" in result
            and _size(
                {**{k: v for k, v in result.items() if k != "artifact_ref"}, "truncated": True}
            )
            <= budget_bytes
        ):
            result["truncated"] = True
            result.pop("artifact_ref", None)
    return result
