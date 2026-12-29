"""Exercise the staged experiment as an external analyst."""

import csv
import io
import json
import math
from collections import Counter
from functools import lru_cache
from pathlib import Path

import pytest

from scripts.desktop_science import task


def test_actual_measurements_form_a_balanced_repeated_panel():
    rows = list(csv.DictReader(io.StringIO(task()["files"]["runs.csv"].decode())))
    assert len(rows) == 96
    assert len({r["task"] for r in rows}) == 12
    cells = Counter((r["task"], r["experiment"], r["trial"], r["arm"]) for r in rows)
    assert set(cells.values()) == {1}
    for experiment, before, after in [("A", 543988, 519541), ("B", 481451, 448847)]:
        for arm, expected in zip(("off", "auto"), (before, after), strict=True):
            assert (
                sum(
                    int(row["input"]) + int(row["output"]) - int(row["cached"])
                    for row in rows
                    if (row["experiment"], row["arm"]) == (experiment, arm)
                )
                == expected
            )


@lru_cache(maxsize=1)
def _derive_analysis():
    """Reconstruct all answers from the original CSV independently of the frozen key."""
    data = list(csv.DictReader(io.StringIO(task()["files"]["runs.csv"].decode())))
    ids = sorted({r["task"] for r in data}, reverse=True)
    totals = {}
    for experiment in ("A", "B"):
        for metric in ("ms", "tokens"):
            key = f"{experiment}_{metric}"
            tasks = {t: [0, 0] for t in ids}
            for row in data:
                if row["experiment"] != experiment:
                    continue
                tasks[row["task"]][int(row["arm"] == "auto")] += (
                    int(row["elapsed_ms"])
                    if metric == "ms"
                    else int(row["input"]) - int(row["cached"]) + int(row["output"])
                )
            left, right = map(sum, zip(*tasks.values(), strict=True))
            totals[key] = dict(tasks=tasks, off=left, auto=right, saving=round(1 - right / left, 6))

    inference = {}
    robustness = {key: {"drops": {}} for key in totals}
    for excluded in [None, *ids]:
        sample = [t for t in ids if t != excluded]
        values = [[v["tasks"][t][0] - v["tasks"][t][1] for t in sample] for v in totals.values()]
        norms = [math.hypot(*v) for v in values]
        # Enumerate one sign from each symmetric pair by a Gray-code walk.
        sums = list(map(sum, values))
        real = [x / k for x, k in zip(sums, norms, strict=True)]
        size = 2 ** (len(sample) - 1)
        raw = [0] * 4
        adjusted = [0] * 4
        signs = [1] * len(sample)
        for i in range(size):
            if i:
                pos = (i & -i).bit_length() - 1
                signs[pos] *= -1
                for j in range(4):
                    sums[j] += 2 * signs[pos] * values[j][pos]
            obs = [abs(n / k) for n, k in zip(sums, norms, strict=True)]
            for j, t in enumerate(real):
                raw[j] += int(obs[j] >= abs(t))
                adjusted[j] += int(max(obs) >= abs(t))
        for j, key in enumerate(totals):
            p = adjusted[j] / size
            if excluded is None:
                inference[key] = dict(
                    statistic=round(real[j], 6),
                    raw_p=round(raw[j] / size, 6),
                    adjusted_p=round(p, 6),
                    significant=p <= 0.05,
                )
            else:
                left, right = map(sum, zip(*(totals[key]["tasks"][t] for t in sample), strict=True))
                robustness[key]["drops"][excluded] = [round(1 - right / left, 6), round(p, 6)]
    for result in robustness.values():
        changes, probs = zip(*result["drops"].values(), strict=True)
        result.update(
            min_saving=min(changes),
            max_saving=max(changes),
            always_positive=min(changes) > 0,
            always_significant=max(probs) <= 0.05,
        )
    return totals, inference, robustness


def _deliver(root: Path, turn: int):
    job = task()
    for key, content in job["files"].items():
        (root / key).write_bytes(content)
    for filename, content in zip(job["outputs"][:turn], _derive_analysis()[:turn], strict=True):
        (root / filename).write_text(json.dumps(content), encoding="utf-8")
    return job["verify"](root, turn)


@pytest.mark.parametrize("turn", [1, 2, 3])
def test_external_independent_reanalysis_passes(tmp_path, turn):
    result = _deliver(tmp_path, turn)
    assert len(result) >= turn * 12 and all(result.values()), result


@pytest.mark.parametrize(
    "turn,key,field,wrong",
    [
        (1, "A_tokens", "saving", 0.12),
        (1, "B_ms", "auto", 15),
        (1, "B_tokens", "tasks", {}),
        (2, "A_ms", "statistic", -2.344387),
        (2, "A_ms", "adjusted_p", 42 / 4096),
        (2, "B_ms", "raw_p", 0),
        (2, "A_tokens", "significant", 0),
        (3, "A_ms", "always_significant", True),
        (3, "A_tokens", "always_positive", False),
        (3, "B_tokens", "max_saving", 0.065),
        (3, "A_ms", "drops", {}),
    ],
)
def test_later_turns_keep_earlier_obligations(tmp_path, turn, key, field, wrong):
    _deliver(tmp_path, 3)
    filename = tmp_path / task()["outputs"][turn - 1]
    doc = json.loads(filename.read_text())
    doc[key][field] = wrong
    filename.write_text(json.dumps(doc))
    result = task()["verify"](tmp_path, 3)
    assert any(not flag for flag in result.values())


@pytest.mark.parametrize(
    "fault", ["missing", "malformed", "duplicate", "precision", "input", "nonfinite"]
)
def test_no_credit_for_corrupt_or_incomplete_delivery(tmp_path, fault):
    _deliver(tmp_path, 3)
    file = tmp_path / "stability.json"
    value = json.loads(file.read_text())
    if fault == "missing":
        del value["B_ms"]["drops"]["billing"]
    elif fault == "precision":
        value["B_ms"]["drops"]["latency"][1] += 0.0000011
    elif fault == "input":
        (tmp_path / "runs.csv").write_text("changed")
    elif fault == "nonfinite":
        value["A_tokens"]["min_saving"] = float("nan")
    text = json.dumps(value)
    if fault == "duplicate":
        text = '{"A_tokens":{},' + text[1:]
    elif fault == "malformed":
        text = text[:100]
    file.write_text(text)
    assert not all(task()["verify"](tmp_path, 3).values())
