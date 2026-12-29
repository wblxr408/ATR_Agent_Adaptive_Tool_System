"""Reproduce the bounded SQLite retrieval study with python -m scripts.formula_store_study.

Run from the project root. Prints JSON to stdout and discards the temporary
host DB. Clock samples are synthetic. Timings use the real local clock.
"""

from __future__ import annotations

import json
import sqlite3
import statistics
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter_ns
from typing import Any

from atr import adaptive
from atr import formula_store as store

_ORIGINAL = ["mul", ["sub", ["col", 0], ["col", 1]], ["col", 2]]
_PATCH = ["mul", ["max", ["sub", ["col", 0], ["col", 1]], ["const", 0]], ["col", 2]]
_SCOPES = 128
_MEMBERS = 128
_READS = 1024


def _require(condition: bool) -> None:
    if not condition:
        raise RuntimeError("formula retrieval invariant violated")


def _measure(times: list[int]) -> dict[str, Any]:
    return dict(
        count=len(times),
        median_us=statistics.median(times) / 1000,
        p95_us=statistics.quantiles(times, n=100)[94] / 1000,
        max_us=max(times) / 1000,
        observations_ns=times,
    )


def _interleaved(db: sqlite3.Connection, project: str, contracts: list[str]) -> dict[str, Any]:
    """Isolate metadata read cost on the same connection and same updated decoder."""
    arms: dict[str, list[int]] = {"metadata_then_snapshot": [], "snapshot": []}
    names = list(arms)
    for i in range(_READS):
        contract = contracts[i % len(contracts)]
        for arm in names[::-1] if (i + i // len(contracts)) % 2 else names:
            start = perf_counter_ns()
            if arm == "metadata_then_snapshot":
                _require(
                    bool(
                        db.execute(
                            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='formula_evidence'"
                        ).fetchone()
                    )
                )
                _require(
                    any(
                        row[1] == "family"
                        for row in db.execute("PRAGMA table_info(formula_evidence)")
                    )
                )
            value = store.snapshot(db, project, contract, 1002.0)
            arms[arm].append(perf_counter_ns() - start)
            _require(value == (_PATCH, [_ORIGINAL], [_PATCH]))
    a, b = arms.values()
    return dict(
        scope="Same updated decoder for both arms. Reference includes the prior two metadata queries.",
        order="Reverse when (i + floor(i/128)) is odd, zero-based",
        faster_pairs=sum(y < x for x, y in zip(a, b, strict=True)),
        median_saving=1 - statistics.median(b) / statistics.median(a),
        **{k: _measure(v) for k, v in arms.items()},
    )


def run() -> dict[str, Any]:
    """Exercise independent votes, competing history, replacement and expiry."""
    project = adaptive.key("P")
    family = adaptive.key("model", 3)
    contracts = [adaptive.key(i) for i in range(_SCOPES)]
    with TemporaryDirectory() as folder:
        home = Path(folder).resolve()
        with adaptive.connect(home) as db:
            for contract in contracts:
                for i, program in enumerate((_ORIGINAL, _PATCH)):
                    timestamp = 1000.0 + i
                    if i:
                        store.record(
                            db,
                            project,
                            contract,
                            adaptive.key(2),
                            _ORIGINAL,
                            timestamp,
                            passed=False,
                            family=family,
                        )
                        _require(
                            store.snapshot(db, project, contract, timestamp)
                            == (None, [_ORIGINAL], [])
                        )
                    for j in (0, 1):
                        members = tuple(
                            adaptive.key(contract, k)
                            for k in range(j * _MEMBERS, (j + 1) * _MEMBERS)
                        )
                        store.record(
                            db,
                            project,
                            contract,
                            adaptive.key(j),
                            program,
                            timestamp,
                            passed=True,
                            members=members,
                            family=family,
                        )
                        _require(
                            store.snapshot(db, project, contract, timestamp)
                            == (program if j else None, [_ORIGINAL] if i else [], [program])
                        )
        times = []
        library_times = []
        with adaptive.connect(home, create=False) as db:
            for n in range(_READS):
                contract = contracts[n % _SCOPES]
                start = perf_counter_ns()
                value = store.snapshot(db, project, contract, 1002.0)
                times.append(perf_counter_ns() - start)
                _require(value == (_PATCH, [_ORIGINAL], [_PATCH]))
            for _ in range(32):
                start = perf_counter_ns()
                programs = store.library(db, project, family, 1002.0)
                library_times.append(perf_counter_ns() - start)
                _require(programs == [_PATCH])
            summary = store.summary(db, project, 1002.0)
            _require(summary["eligible"] == summary["rejected"] == _SCOPES)
            expiry = store.summary(db, project, 1002.0 + adaptive.WINDOW)
            _require(expiry["contracts"] == 0)
            paired = _interleaved(db, project, contracts)
    return dict(
        scope="synthetic host judgments, local SQLite only, no model bills or synthesis timing",
        sqlite=sqlite3.sqlite_version,
        python=sys.version.split()[0],
        independent_sets=2,
        members_per_vote=_MEMBERS,
        contracts=_SCOPES,
        programs=[_ORIGINAL, _PATCH],
        transitions=[
            "candidate",
            "promoted",
            "withdrawn",
            "replacement_candidate",
            "replacement_promoted",
        ],
        live=summary,
        expired=expiry,
        exact_read=_measure(times),
        all_contracts_one_family_read=_measure(library_times),
        interleaved=paired,
    )


if __name__ == "__main__":
    print(json.dumps(run(), allow_nan=False, indent=2))
