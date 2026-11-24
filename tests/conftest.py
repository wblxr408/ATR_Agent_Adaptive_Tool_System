import json
from collections.abc import Callable

import pytest

from atr.capability_contract import record, validate
from atr.models import Json


@pytest.fixture
def contract_evidence(record_property: Callable[[str, str], None]) -> Callable[[int, Json, Json, Json], None]:
    def capture(number: int, request: Json, result: Json, observations: Json) -> None:
        if result.get("kind") != "result":
            result = record(number, "result", result)
        record_property("contract_evidence", json.dumps({
            "request": validate(number, "request", request),
            "result": validate(number, "result", result),
            "observations": observations,
        }, ensure_ascii=False))
    return capture
