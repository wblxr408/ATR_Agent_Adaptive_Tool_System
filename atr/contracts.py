"""Conservative output inclusion and native operation preconditions."""

from __future__ import annotations

from typing import Literal

from jsonschema import Draft202012Validator

from atr.models import Json, canonical

Verdict = Literal["yes", "no", "unknown"]
_SUPPORTED = {
    "type",
    "enum",
    "const",
    "properties",
    "required",
    "additionalProperties",
    "items",
    "title",
    "description",
    "default",
    "examples",
    "$comment",
}


def _supported(schema: Json | bool) -> bool:
    if isinstance(schema, bool):
        return True
    if not isinstance(schema, dict) or schema.keys() - _SUPPORTED:
        return False
    props = schema.get("properties", {})
    return isinstance(props, dict) and all(
        _supported(child)
        for child in (
            *props.values(),
            schema.get("items", True),
            schema.get("additionalProperties", True),
        )
    )


def _subsumes(producer: Json | bool, consumer: Json | bool) -> Verdict:
    if consumer is True or producer is False or consumer == {}:
        return "yes"
    if consumer is False:
        return "no"
    if producer is True:
        producer = {}
    if "enum" in producer or "const" in producer:
        values = producer.get("enum", [producer.get("const")])
        validator = Draft202012Validator(consumer)
        return "yes" if all(validator.is_valid(value) for value in values) else "no"
    if "enum" in consumer or "const" in consumer:
        return "no"
    source = producer.get("type")
    target = consumer.get("type")
    if isinstance(source, list) or isinstance(target, list):
        return "unknown"
    if target and source != target and (source, target) != ("integer", "number"):
        return "no"
    if source in (None, "array") and "items" in consumer:
        items = _subsumes(producer.get("items", True), consumer["items"])
        if items != "yes":
            return items
    if source not in (None, "object"):
        return "yes"
    if set(consumer.get("required", ())) - set(producer.get("required", ())):
        return "no"
    provided = producer.get("properties", {})
    expected = consumer.get("properties", {})
    extra = producer.get("additionalProperties", True)
    allowed = consumer.get("additionalProperties", True)
    for name in provided.keys() | expected.keys():
        verdict = _subsumes(provided.get(name, extra), expected.get(name, allowed))
        if verdict != "yes":
            return verdict
    return _subsumes(extra, allowed) if allowed is not True else "yes"


def output_satisfies(produced: Json, required: Json) -> Verdict:
    """Only 'yes' authorizes reuse. Keep JSON booleans distinct from numbers."""
    try:
        if produced == required and canonical(produced) == canonical(required):
            return "yes"
        if not _supported(produced) or not _supported(required):
            return "unknown"
        return _subsumes(produced, required)
    except (TypeError, ValueError, KeyError, RecursionError):
        return "unknown"


_FIELDS: dict[str, dict[str, tuple[str, ...]]] = {
    "native.csv": {"parse": ("text",), "write": ("fields", "rows")},
    "native.text": {op: ("text",) for op in ("count", "unique_lines", "sort_lines")},
    "native.json": {op: ("value",) for op in ("select", "format", "keys")},
    "native.table": {"query": (), "cell": ("row", "column"), "aggregate": ("metrics",)},
    "native.diff": {"json_diff": ("left", "right"), "table_diff": ("left", "right", "key")},
    "native.pipeline": {"run": ("steps",)},
}


def validate_operation_inputs(tool_id: str, inputs: Json) -> list[str]:
    tool = tool_id.split("@", 1)[0]
    if tool not in _FIELDS:
        return []
    operation = inputs.get("operation", "run" if tool == "native.pipeline" else None)
    if not isinstance(operation, str) or operation not in _FIELDS[tool]:
        return ["missing or unsupported operation"]
    errors = [f"missing {name}" for name in _FIELDS[tool][operation] if name not in inputs]
    if tool in ("native.table", "native.pipeline") and ("text" in inputs) == ("rows" in inputs):
        errors.append("provide exactly one of text or rows")
    if tool == "native.pipeline" and "steps" in inputs:
        steps = inputs["steps"]
        if not isinstance(steps, list) or not 1 <= len(steps) <= 16:
            errors.append("expected 1..16 steps")
    return errors
