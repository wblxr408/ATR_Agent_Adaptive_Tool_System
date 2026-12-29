"""Repeat a frozen synthetic comparison of ordinary synthesis and single-step evolution."""

from __future__ import annotations

import argparse
import json
from collections.abc import Callable
from functools import partial
from pathlib import Path
from random import Random
from time import perf_counter_ns
from typing import Any

from atr.formula_program import evolve, execute, synthesize
from scripts.desktop_formula_study import _behavior

_REPORT = Path(__file__).resolve().parents[1] / "docs" / "formula-evolution.json"
Record = dict[str, Any]
Rows = list[tuple[int, ...]]

# Business arithmetic independent of the AST, its validator and the search engine.
_RULES: dict[str, Callable[[int, int, int], int]] = {
    "billing": lambda x, y, z: max(0, x - y) * z,
    "calibration": lambda x, y, z: (x * y - z) // 10,
    "area": lambda x, y, z: (x - y) * (x + z),
}
_CHANGES: dict[str, Callable[[int, int, int, int], int]] = {
    "add": lambda v, x, y, z: v + 10,
    "sub": lambda v, x, y, z: v - x,
    "mul": lambda v, x, y, z: v * y,
    "floordiv": lambda v, x, y, z: v // 10,
    "min": lambda v, x, y, z: min(v, z),
    "max": lambda v, x, y, z: max(v, y),
}
_REJECT = {
    "ambiguity": "Every observed x is 10. Both adding x and adding 10 fit.",
    "conflict": "The same feature tuple is labelled with two different values.",
    "outside": "The revision is a remainder modulo 17, outside the operation set.",
}


def _measure(
    fit: Callable[[], list | None], blind: Rows, expected: list[int], reject: bool
) -> Record:
    start = perf_counter_ns()
    program = predictions = error = None
    try:
        program = fit()
        if program is not None:
            predictions = execute(program, blind)
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
    duration = perf_counter_ns() - start
    abstained = program is None and error is None
    return dict(
        elapsed_ns=duration,
        program=program,
        predictions=predictions,
        error=error,
        abstained=abstained,
        correct=sum(a == b for a, b in zip(predictions or [], expected, strict=False)),
        passed=abstained if reject else predictions == expected,
    )


def _trial(family: str, name: str, seed: Record, rows: Rows, blind: Rows) -> Record:
    old = _RULES[family]
    change = _CHANGES.get(name, _CHANGES["add"])

    def reference(row: tuple[int, ...]) -> int:
        value = old(*row)
        return value % 17 if name == "outside" else change(value, *row)

    labels = [reference(r) for r in rows]
    if name == "conflict":
        rows.append(rows[0])
        labels.append(labels[0] + 1)
    expected = [reference(r) for r in blind]
    prior = seed["program"]

    def fit(reuse: bool) -> list | None:
        if prior is None or not seed["passed"]:
            raise ValueError("Seed unavailable or wrong on independent data")
        if reuse:
            return evolve(rows, labels, seeds=[prior], exclude=[prior])
        return synthesize(rows, labels, exclude=[prior])

    return dict(
        id=f"{family}.{name}",
        reject_reason=_REJECT.get(name),
        rows=rows,
        labels=labels,
        blind=blind,
        expected=expected,
        ordinary=_measure(partial(fit, False), blind, expected, name in _REJECT),
        evolve=_measure(partial(fit, True), blind, expected, name in _REJECT),
    )


def run() -> Record:
    rng = Random(23019)
    used: set[tuple[int, ...]] = set()

    def draw(count: int, fixed_x: bool = False) -> Rows:
        batch: Rows = []
        while len(batch) < count:
            x, y, z = (rng.randint(-80, 100) for _ in range(3))
            row = (10 if fixed_x else x, y, z)
            if row not in used:
                batch.append(row)
                used.add(row)
        return batch

    seeds, trials = {}, []
    for family, old in _RULES.items():
        initial, holdout = draw(24), draw(64)
        values = [old(*r) for r in initial]
        target = [old(*r) for r in holdout]
        seed = _measure(partial(synthesize, initial, values), holdout, target, False)
        seeds[family] = dict(rows=initial, labels=values, blind=holdout, expected=target, **seed)
        for name in (*_CHANGES, *_REJECT):
            rows, blind = draw(24, name == "ambiguity"), draw(64)
            trials.append(_trial(family, name, seed, rows, blind))
    totals = {}
    for arm in ("ordinary", "evolve"):
        valid = [r[arm] for r in trials if not r["reject_reason"]]
        controls = [r[arm] for r in trials if r["reject_reason"]]
        totals[arm] = dict(
            solved=sum(t["passed"] for t in valid),
            abstained_on_valid=sum(t["abstained"] for t in valid),
            correct_rows=sum(t["correct"] for t in valid),
            safe_refusals=sum(t["passed"] for t in controls),
            errors=sum(t["error"] is not None for t in valid + controls),
            elapsed_ns=sum(t["elapsed_ns"] for t in valid + controls),
        )
    return dict(
        scope="Synthetic engine comparison. No model, desktop, or token measurements.",
        protocol="Each case uses 24 labelled rows plus any explicit conflict. The 64 independent queries are only executed after fitting. Timings include fitting and any predictions, excluding seed construction. Control answers follow the intended clean rule but only refusal passes.",
        totals=totals,
        seeds=seeds,
        trials=trials,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    options = parser.add_mutually_exclusive_group()
    options.add_argument("--record", action="store_true")
    options.add_argument("--check", action="store_true")
    args = parser.parse_args()
    result = run()
    print(result["totals"])
    for trial in result["trials"]:
        if not trial["evolve"]["passed"] or trial["ordinary"]["error"]:
            print(trial["id"], trial["evolve"], trial["ordinary"]["error"])
    if args.record:
        data = json.loads(_REPORT.read_bytes()) if _REPORT.exists() else {"runs": []}
        data["runs"].append(result)
        _REPORT.write_text(
            json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf8", newline="\n"
        )
    if args.check and _behavior(result) != _behavior(json.loads(_REPORT.read_bytes())["runs"][-1]):
        print("Decisions or data changed")
        return 1
    return int(not all(t["evolve"]["passed"] for t in result["trials"]))


if __name__ == "__main__":
    raise SystemExit(main())
