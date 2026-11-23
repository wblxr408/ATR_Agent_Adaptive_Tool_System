"""Validate capability records at the host boundary."""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

from jsonschema import Draft202012Validator, FormatChecker

from atr.errors import ATRError
from atr.models import Json


@lru_cache(maxsize=15)
def _validator(number: int, kind: str) -> Draft202012Validator:
    package = Path(__file__).resolve().parent
    schema_path = package / "schemas" / "capabilities.schema.json"
    if not schema_path.is_file():
        schema_path = package.parent / "docs/atr-capability-todo/capabilities.schema.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    return Draft202012Validator(
        {"$ref": f"#/$defs/Cap{number:02}{kind.title()}", "$defs": schema["$defs"]},
        format_checker=FormatChecker(),
    )


def validate(number: int, kind: str, record: Json) -> Json:
    error = next(_validator(number, kind).iter_errors(record), None)
    if error is not None:
        raise ATRError("capability_contract", f"ATR-{number:02} {kind}: {error.json_path}")
    return record


def record(number: int, kind: str, payload: Json) -> Json:
    return validate(number, kind, {
        "plan_version": "1.0.0", "capability_id": f"ATR-{number:02}", "kind": kind,
        "payload": payload,
    })
