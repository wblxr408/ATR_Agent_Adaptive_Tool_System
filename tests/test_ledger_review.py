"""Independent ledger audit must distinguish bad tables from unsupported experiments."""

from __future__ import annotations

import json
from typing import Any

import pytest

from atr.cost_endpoints import outcomes
from atr.inference_contract import Decision
from atr.ledger_review import validate

MODES = ("units", "cluster", "balanced")
DEFAULT = Decision.parse(".25")
Row = dict[str, Any]


@pytest.mark.parametrize("invalid", ["read", "write", "reasoning"])
def test_impossible_followup_counter_deltas_are_not_units_or_verifiable(invalid):
    rows = _rows()
    first = rows[0]["first_usage"]
    receipt = rows[0]["usage"]
    first.update(input_tokens=100, cached_input_tokens=10, output_tokens=40)
    receipt.update(input_tokens=110, cached_input_tokens=11, output_tokens=200)
    if invalid == "read":
        receipt["cached_input_tokens"] = 90
    elif invalid == "write":
        first["cache_write_input_tokens"] = 2
        receipt["cache_write_input_tokens"] = 14
    else:
        first["reasoning_output_tokens"] = 1
        receipt["reasoning_output_tokens"] = 189
    raw = _encode(rows)
    assert not outcomes(raw, "orig", "alt", "units", DEFAULT)
    assert _audit(raw, "units", []) is None


def _rows() -> list[Row]:
    rows = []
    for batch, name, more, version in [
        ("A", "day", 3, 1),
        ("A", "day", 4, 2),
        ("A", "week", 9, 1),
        ("B", "day", 6, 1),
        ("B", "year", 12, 1),
    ]:
        for arm, cost in (("orig", 20 + more), ("alt", 20)):
            rows.append(
                dict(
                    batch=batch,
                    name=name,
                    trial=1,
                    arm=arm,
                    controls={"version": version, "x": [1, "abc"]}
                    if arm == "orig"
                    else {"x": [1, "abc"], "version": version},
                    passed=True,
                    checks={"ok": True},
                    elapsed_ms=cost * 3,
                    usage=dict(input_tokens=cost, output_tokens=4, cached_input_tokens=4),
                    first_usage=dict(input_tokens=11, output_tokens=1, cached_input_tokens=3),
                )
            )
    return rows


def _encode(rows: list[Row]) -> bytes:
    return json.dumps(rows).encode()


def _generated(body: bytes, mode: str, decision: Decision = DEFAULT) -> list[list[Any]]:
    table = outcomes(body, "orig", "alt", mode, decision)
    assert table
    return table


def _audit(
    body: bytes, mode: str, table: list[list[Any]], decision: Decision = DEFAULT
) -> bool | None:
    return validate(body, "orig", "alt", mode, table, decision)


@pytest.mark.parametrize("mode", MODES)
def test_generated_table_then_single_cell_tamper_and_missing_group(mode: str) -> None:
    raw = _encode(_rows())
    table = _generated(raw, mode)
    assert _audit(raw, mode, table) is True
    for index in (0, 1, len(table) - 1):
        for j, cell in enumerate(table[index]):
            corrupt = [r.copy() for r in table]
            corrupt[index][j] = "other" if isinstance(cell, str) else (cell + 1)
            assert _audit(raw, mode, corrupt) is False
    assert _audit(raw, mode, table[:-1]) is False
    assert _audit(raw, mode, table + [table[-1]]) is False
    assert _audit(raw, mode, table[:-1] + [table[1]]) is False
    assert _audit(raw, mode, []) is False


def test_budget_counts_zero_deliveries_and_charges_failures_and_second_turn_once() -> None:
    rows = _rows()
    for r in rows:
        if r["arm"] == "orig" and r["batch"] == "A":
            r["passed"] = False
    raw = _encode(rows)
    table = _generated(raw, "units")
    assert ["A", "orig", 3, 2, 0, 76, 49, 88, 228, None, None, None] in table
    assert _audit(raw, "units", table) is True
    table[3][-1] = 0
    assert _audit(raw, "units", table) is False


def test_balanced_exact_ties_and_strict_decision() -> None:
    raw = _encode(_rows())
    table = _generated(raw, "balanced")
    # Three strictly positive contrasts. Only the two common-sign assignments tie.
    assert table[1][2:4] == [5, 3]
    assert table[1][5:] == [2, 2, 0.25, 1]
    strict = Decision.parse(".25", strict=True)
    assert _audit(raw, "balanced", table, strict) is False
    assert _audit(raw, "balanced", _generated(raw, "balanced", strict), strict) is True
    table[1][-1] = True
    assert _audit(raw, "balanced", table) is False


def test_cluster_undefined_swaps_omitted_but_failures_still_contribute() -> None:
    rows = _rows()
    for r in rows:
        r["passed"] = (r["name"] == "day") == (r["arm"] == "orig")
    raw = _encode(rows)
    table = _generated(raw, "cluster")
    assert table[1][2:4] == [3, 6]
    assert _audit(raw, "cluster", table) is True
    table[1][3] = 8
    assert _audit(raw, "cluster", table) is False


def test_unsupported_data_cannot_be_certified() -> None:
    rows = _rows()
    inputs = [rows[:-1], rows + rows, [dict(r, checks=[]) for r in rows]]
    patch: Row
    for patch in (
        {"first_usage": rows[0]["usage"] | {"input_tokens": 99}},
        {"elapsed_ms": True},
        {"controls": []},
        {"usage": rows[0]["usage"] | {"cache_write_input_tokens": 80}},
        {"usage": rows[0]["usage"] | {"total_tokens": 1}},
        {"usage": rows[0]["usage"] | {"reasoning_output_tokens": 8}},
    ):
        inputs.append([rows[0] | patch, *rows[1:]])
    for data in inputs:
        assert _audit(_encode(data), "units", []) is None
    assert _audit(_encode(rows), "exact", []) is None
    assert (
        _audit(
            _encode(rows).replace(b'"passed": true', b'"passed": false, "passed": true'),
            "units",
            [],
        )
        is None
    )
    many = [r | {"name": f"r{i}"} for i in range(17) for r in rows]
    assert _audit(_encode(many), "cluster", []) is None


def test_joint_maximum_counts_equal_magnitudes_and_partial_failures() -> None:
    rows = _rows()
    for row in rows:
        if row["name"] == "week":
            row["elapsed_ms"] = 86 if row["arm"] == "orig" else 87
        if row["name"] == "day" and row["batch"] == "B":
            row["passed"] = False
    # Add an exactly reversed task with the same nonintegral mean magnitude.
    rows.extend(
        [
            r | {"name": "night", "arm": "alt" if r["arm"] == "orig" else "orig"}
            for r in rows
            if r["name"] == "day"
        ]
    )
    raw = _encode(rows)
    table = _generated(raw, "balanced")
    assert table[1][2:4] == [6, 4]
    assert table[1][5] == 6  # Both uniform signs, and two tied orientations each way.
    assert _audit(raw, "balanced", table) is True
    measured = next(r for r in table[1:] if r[6] != r[5])
    measured[6] = measured[5]
    assert _audit(raw, "balanced", table) is False


def test_enumeration_budget_is_cumulative_over_all_deletions() -> None:
    pair = _rows()[:2]
    rows = [
        row | {"name": f"n{i}", "batch": f"b{j}"}
        for i in range(16)
        for j in range(30)
        for row in pair
    ]
    assert _audit(_encode(rows), "cluster", []) is None
