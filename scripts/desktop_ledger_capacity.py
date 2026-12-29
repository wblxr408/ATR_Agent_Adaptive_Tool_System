"""Independent contract scaling for two frozen models.sql deliveries."""

from __future__ import annotations

import argparse
import json
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import cast

from scripts.desktop_dev import _read
from scripts.desktop_frontier_dev import Ledger, Row, _expected, _replay
from scripts.desktop_ledger_benchmark import Record, sample

SCALES = (128, 256, 512, 1024)


class _Rows:
    """Regenerate the same stream for the rational oracle and SQLite ingestion."""

    def __init__(self, source: list[Row], copies: int):
        self.source = source
        self.copies = copies

    def __len__(self) -> int:
        return len(self.source) * self.copies

    def __iter__(self) -> Iterator[Row]:
        for index in range(self.copies):
            offset = index * len(self.source)
            for row in self.source:
                contract = f"{index}:{row[3]}" if index else row[3]
                yield (offset + row[0], row[1], row[2], contract, *row[4:])


def _ledger(copies: int) -> Ledger:
    source, params = _replay()
    # The existing grader's list annotation is stricter than its read-only
    # contract (two passes and len). Keep that API and avoid 1.4M resident tuples.
    return cast(Ledger, (_Rows(source, copies), params))


def capacity(off: Path, auto: Path) -> Record:
    """Run each requested size even after an interruption at a lower scale."""
    roots = {"off": off, "auto": auto}
    queries: dict[str, str | None] = {}
    for arm, folder in roots.items():
        try:
            queries[arm] = _read(folder, "models.sql").decode("utf-8-sig")
        except (OSError, ValueError):
            queries[arm] = None
    base = _replay()
    source, (region, start, end) = base
    eligible = sum(r[1] == region and start <= r[2] < end and r[6] == 1 for r in source)
    expected = _expected(base, "models")
    runs: list[Record] = []
    for index, copies in enumerate(SCALES):
        ledger = _ledger(copies)
        observations = []
        for arm in reversed(roots) if index % 2 else roots:
            sql = queries[arm]
            row = (
                sample(ledger, sql, "models")
                if sql is not None
                else dict(correct=False, issue="unavailable_input")
            )
            observations.append(dict(arm=arm, executed="sql_ms" in row, **row))
        runs.append(
            dict(
                copies=copies,
                rows=len(ledger[0]),
                eligible=eligible * copies,
                expected=len(expected) * copies,
                due=sum(r[-1] for r in expected) * copies,
                observations=observations,
            )
        )
    summary: Record = {}
    for arm in roots:
        trials = [(r, obs) for r in runs for obs in r["observations"] if obs["arm"] == arm]
        passed = [r for r, obs in trials if obs["executed"] and obs["correct"]]
        summary[arm] = dict(
            executed=sum(obs["executed"] for _, obs in trials),
            passed=len(passed),
            max_copies=max((r["copies"] for r in passed), default=None),
            max_rows=max((r["rows"] for r in passed), default=None),
        )
    return dict(
        sqlite=sqlite3.sqlite_version,
        layout="different_contracts",
        report="models",
        budget_vm_steps=100000000,
        progress_interval=1000,
        complete=all(summary[a]["executed"] == len(SCALES) for a in roots),
        all_correct=all(summary[a]["passed"] == len(SCALES) for a in roots),
        runs=runs,
        **summary,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("off", type=Path)
    parser.add_argument("auto", type=Path)
    args = parser.parse_args()
    print(json.dumps(capacity(args.off, args.auto), indent=2, allow_nan=False))
