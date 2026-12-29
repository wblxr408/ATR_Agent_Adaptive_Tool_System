"""Recompute the fixed-seed development set for the integer formula search.

Run with python -m scripts.formula_search_study. With --check, also reconcile
the current implementation against the archived per-trial observations.
Historical time measurements are deliberately never regenerated or overwritten.
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Callable, Iterator
from pathlib import Path
from random import Random
from statistics import median
from time import perf_counter_ns
from typing import Any

from atr.formula_program import execute, synthesize

_RULES: tuple[tuple[str, int, Callable[..., int]], ...] = (
    ("rebate", 3, lambda a, b, c: (a - b) * c),
    ("clamped_rebate", 3, lambda a, b, c: max(a - b, 0) * c),
    ("ratio", 3, lambda a, b, c: (a + b) // c),
    ("four_price", 4, lambda a, b, c, d: a * b + c * d),
    ("lower_bound", 3, lambda a, b, c: min(a + b, c)),
    ("net_unit", 4, lambda a, b, c, d: (a - b) // (c - d)),
    ("discount", 2, lambda a, b: a * (100 - b) // 100),
    ("compound_cap", 3, lambda a, b, c: min(max(a - b, 0), c)),
)
_SEED = 115831
_TRIALS = 12
_LABELLED = 24
_UNSEEN = 512


def _sample(rng: Random, size: int, width: int) -> list[tuple[int, ...]]:
    rows: list[tuple[int, ...]] = []
    while len(rows) < size:
        row = tuple(rng.randint(-1000, 1000) for _ in range(width))
        if width >= 3 and (row[2] == 0 or (width == 4 and row[2] == row[3])):
            continue
        rows.append(row)
    return rows


def trials() -> Iterator[dict[str, Any]]:
    """Use the original draw order. The search receives only the labelled examples."""
    rng = Random(_SEED)
    for name, width, rule in _RULES:
        for trial in range(1, _TRIALS + 1):
            examples = _sample(rng, _LABELLED, width)
            hold = _sample(rng, _UNSEEN, width)
            labels = [rule(*row) for row in examples]
            start = perf_counter_ns()
            program = synthesize(examples, labels)
            ms = round((perf_counter_ns() - start) / 1e6, 3)
            expected = [rule(*row) for row in hold]
            actual = None
            verdict = "declined"
            if program is not None:
                try:
                    actual = execute(program, hold)
                except ValueError:
                    verdict = "execution_error"
                else:
                    verdict = "correct" if actual == expected else "incorrect"
            yield dict(
                family=name,
                trial=trial,
                training=[[*x, y] for x, y in zip(examples, labels, strict=True)],
                unseen=[[*x, y] for x, y in zip(hold, expected, strict=True)],
                program=program,
                observed=actual,
                verdict=verdict,
                synthesis_ms=ms,
            )


def run() -> list[dict[str, Any]]:
    return list(trials())


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Compare outcomes, ignoring timings.")
    args = parser.parse_args()
    rows = run()
    if not args.check:
        print(json.dumps(rows, separators=(",", ":"), allow_nan=False))
        return
    archive = Path(__file__).resolve().parents[1] / "docs/formula-search.json"
    reference = json.loads(archive.read_bytes())["trials"]
    for current, record in zip(rows, reference, strict=True):
        for field in ("family", "trial", "training", "unseen"):
            if current[field] != record[field]:
                raise ValueError(f"Changed input data: {field}")
        if current["verdict"] != record["after"]["verdict"]:
            raise ValueError(f"Changed behavior in {current['family']} trial {current['trial']}")
    for name, _, _ in _RULES:
        group = [r for r in rows if r["family"] == name]
        print(
            name,
            sum(r["verdict"] == "correct" for r in group),
            len(group),
            median(r["synthesis_ms"] for r in group),
        )


if __name__ == "__main__":
    main()
