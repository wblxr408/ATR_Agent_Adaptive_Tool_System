"""Paired repeat requests on the same rows with empty or single-vote state."""

from __future__ import annotations

import json
import tempfile
import time
from pathlib import Path
from statistics import median
from typing import Any

from atr import adaptive
from atr.formula_flow import evaluate
from scripts.desktop_formula_case import _batch


def run() -> dict[str, Any]:
    samples = []
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder).resolve()
        cold, warm = root / "cold", root / "warm"
        with adaptive.connect(cold), adaptive.connect(warm):
            pass
        raw, expected = _batch(0)
        variant = raw.replace(b"\n", b"\r\n")
        trial = evaluate(warm, {"first.csv": raw}, "workbench", target="netunits")
        if not trial:
            raise ValueError("Expected solvable original design")
        with adaptive.connect(warm) as db:
            db.execute("BEGIN IMMEDIATE")
            if not trial.commit(db, time.time(), thread=adaptive.key("a"), turn=adaptive.key("b")):
                raise ValueError("Original evidence was not accepted")
        for i in range(32):
            pair: dict[str, Any] = {"order": "fresh-first" if i % 2 == 0 else "repeat-first"}
            for home in (cold, warm) if i % 2 == 0 else (warm, cold):
                begin = time.perf_counter_ns()
                item = evaluate(home, {"next.csv": variant}, "workbench", target="netunits")
                elapsed = time.perf_counter_ns() - begin
                if (
                    not item
                    or item.output.get("rechecked_examples", False) != (home == warm)
                    or item.output["output"]
                    != {str(j): int(r[-1]) for j, r in enumerate(expected) if j >= 25}
                ):
                    raise ValueError("One arm did not reconstruct all 64 cells")
                pair["fresh_ns" if home == cold else "repeat_ns"] = elapsed
            samples.append(pair)
        status = adaptive.status(warm)["formula"]
        if status["samples"] != 1 or status["eligible"]:
            raise ValueError("Repeat reads must not increase the number of votes")
    fresh = median(p["fresh_ns"] for p in samples)
    repeated = median(p["repeat_ns"] for p in samples)
    return dict(
        scope="in-process inference, includes local database reads and independent verification; excludes process startup, writing and model calls",
        source="desktop_formula_case batch 0",
        known=24,
        hidden=64,
        pairs=len(samples),
        samples=samples,
        after=status,
        correct_each=64,
        medians_ns=dict(fresh=fresh, repeat=repeated),
        saving=1 - repeated / fresh,
        repeat_faster=sum(p["fresh_ns"] > p["repeat_ns"] for p in samples),
    )


if __name__ == "__main__":
    print(json.dumps(run(), indent=2))
