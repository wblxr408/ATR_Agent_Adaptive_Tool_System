"""Interleaved SQLite timings for frozen two-level ledger deliveries."""

from __future__ import annotations

import argparse
import json
import sqlite3
import time
from collections.abc import Iterator
from pathlib import Path
from statistics import median
from typing import Any

from scripts.desktop_dev import _read
from scripts.desktop_frontier_dev import Ledger, _expected, _grade, _replay

Record = dict[str, Any]
_COPIES = 64
_ARMS = ("off", "auto")


def sample(data: Ledger, query: str, report: str) -> dict[str, Any]:
    """Time one full independent validation in a fresh in-memory database."""
    stats: Record = {}
    start = time.perf_counter_ns()
    issue = None
    try:
        correct = _grade(data, query, report, meter=stats)
        if not correct:
            issue = "incorrect_result"
    except sqlite3.Error as exc:
        correct = False
        issue = getattr(exc, "sqlite_errorname", "sqlite_error")
    except (ValueError, OverflowError, MemoryError) as exc:
        correct = False
        issue = type(exc).__name__
    elapsed_ms = (time.perf_counter_ns() - start) / 1e6
    return dict(correct=correct, issue=issue, elapsed_ms=elapsed_ms, **stats)


def _layouts() -> Iterator[tuple[str, Ledger]]:
    """Replay the original two layouts verbatim. Never pool new stress cases with them."""
    rows, params = _replay()
    for layout in ("same_contracts", "different_contracts"):
        ledger = [
            (
                len(rows) * i + row[0],
                row[1],
                row[2],
                row[3] if i == 0 or layout == "same_contracts" else f"{i}:{row[3]}",
                *row[4:],
            )
            for i in range(_COPIES)
            for row in rows
        ]
        yield layout, (ledger, params)
    # Add 64 contracts with exactly 2**63-1 units each. The cross-contract
    # sum cannot be accumulated as an SQLite integer, but each bill can.
    mixed = list(ledger)
    limit = 2**63 - 1
    third = limit // 3
    for i in range(_COPIES):
        for project, model, units, allowance, rebate in (
            ("饱和", None, third, None, limit),
            (None, None, third // 2, None, None),
            ("", "Ω", third + 1, limit // 7 + i, i),
            (None, "", third // 2, None, 1),
        ):
            mixed.append(
                (
                    len(mixed) + 1,
                    params[0],
                    params[1],
                    f"wide|{i}",
                    project,
                    model,
                    1,
                    units,
                    0,
                    0,
                    allowance,
                    rebate,
                )
            )
    yield "mixed_wide", (mixed, params)
    # Both declarations would reduce the project to zero. Comparing credits
    # after saturation misses the conflict. It invalidates only the model bill.
    conflict = (
        len(mixed) + 1,
        params[0],
        params[1],
        "wide|0",
        "饱和",
        None,
        1,
        0,
        0,
        0,
        None,
        limit - 1,
    )
    yield "late_conflict", ([*mixed, conflict], params)


def _duel(
    data: Ledger, report: str, queries: dict[str, str | None], repeats: int, reverse: bool
) -> Record:
    observations = []
    for i in range(repeats):
        for arm in _ARMS[::-1] if (i + reverse) % 2 else _ARMS:
            sql = queries[arm]
            row = (
                sample(data, sql, report)
                if sql is not None
                else dict(correct=False, issue="unavailable_input")
            )
            observations.append(dict(arm=arm, trial=i + 1, **row))
    result: Record = dict(observations=observations, saving=None, faster=False)
    metrics = ("elapsed_ms", "sql_ms", "vm_steps_estimate")
    for arm in _ARMS:
        rows = [x for x in observations if x["arm"] == arm]
        passed = sum(row["correct"] for row in rows)
        result[arm] = dict(
            correct=passed,
            median={k: median(row[k] for row in rows) for k in metrics}
            if passed == repeats
            else None,
        )
    left, right = (result[arm]["median"] for arm in _ARMS)
    if left and right:
        result["saving"] = {k: 1 - right[k] / left[k] if left[k] else None for k in metrics}
        result["faster"] = all(right[k] < left[k] for k in ("elapsed_ms", "sql_ms"))
    return result


def benchmark(off: Path, auto: Path, *, repeats: int = 4) -> Record:
    if type(repeats) is not int or repeats < 2 or repeats % 2:
        raise ValueError("Use a positive even repeat count to balance execution order")
    roots = {"off": off, "auto": auto}
    inputs: dict[str, dict[str, str | None]] = {}
    for report in ("projects", "models"):
        inputs[report] = {}
        for arm, folder in roots.items():
            try:
                inputs[report][arm] = _read(folder, report + ".sql").decode("utf-8-sig")
            except (OSError, ValueError):
                inputs[report][arm] = None
    runs: list[Record] = []
    for layout, data in _layouts():
        source, (region, start, end) = data
        count = sum(r[1] == region and start <= r[2] < end and r[6] == 1 for r in source)
        for report, queries in inputs.items():
            expected = _expected(data, report)
            result = _duel(data, report, queries, repeats, bool(len(runs) % 2))
            runs.append(
                dict(
                    layout=layout,
                    report=report,
                    rows=len(source),
                    eligible=count,
                    expected=len(expected),
                    due=sum(r[-1] for r in expected),
                    **result,
                )
            )
    target = next(
        r for r in runs if r["layout"] == "different_contracts" and r["report"] == "models"
    )
    valid = all(r["saving"] is not None for r in runs)
    return dict(
        sqlite=sqlite3.sqlite_version,
        repetitions=repeats,
        input_copies=_COPIES,
        budget_vm_steps=100000000,
        progress_interval=1000,
        all_correct=valid,
        improved=valid and target["faster"],
        runs=runs,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("off", type=Path)
    parser.add_argument("auto", type=Path)
    parser.add_argument("--repeats", type=int, default=4)
    args = parser.parse_args()
    print(
        json.dumps(benchmark(args.off, args.auto, repeats=args.repeats), indent=2, allow_nan=False)
    )
