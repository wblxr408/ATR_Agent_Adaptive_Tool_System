"""Interpretation changes when a fine-grained receipt is rounded for billing."""

from __future__ import annotations

import csv
import io
from pathlib import Path

from scripts.desktop_stress_sci import task


def test_billing_precision_does_not_replace_measured_tails(tmp_path: Path) -> None:
    spec = task()
    for name, data in spec["files"].items():
        (tmp_path / name).write_bytes(data)
    output = tmp_path / "release.csv"
    # For the formal sample a common release gate saves a single nanosecond
    # per batch. Every formal case's two arms pass and each case appears once.
    records = list(csv.DictReader(io.StringIO(spec["files"]["timing.csv"].decode())))
    base = [r for r in records if r["phase"] == "final" and r["arm"] == "standard"]
    gated = [r for r in records if r["phase"] == "final" and r["arm"] == "delayed"]
    # A conventional binary64 sum loses that small but nonzero distinction.
    approx = 1 - sum(float(r["elapsed_ms"]) for r in gated) / sum(
        float(r["elapsed_ms"]) for r in base
    )
    assert approx == 0
    header = "场景,候选,降幅1,降幅2,p1,p2,调整1,调整2,支持\n"
    coarse = f"final,delayed,0.9115598371070666,{approx},0.000244140625,1,0.001953125,1,0\n"
    exact = "final,delayed,0.9115598371070666,3.080872913992298e-17,0.000244140625,0.000244140625,0.001953125,0.001953125,1\n"
    output.write_text(header + coarse, encoding="utf-8")
    score = spec["verify"](tmp_path, 1)
    assert not all(score.values()), "A coarse clock must not certify the original decision"
    assert not score["release.final.delayed.recommend"]
    assert not score["release.final.delayed.time"]
    output.write_text(header + exact, encoding="utf-8")
    (tmp_path / "bill.csv").write_text(header + coarse, encoding="utf-8")
    complete = spec["verify"](tmp_path, 2)
    for stem in ("release", "bill"):
        cells = [v for k, v in complete.items() if k.startswith(f"{stem}.final.delayed.")]
        assert len(cells) == 7 and all(cells)
    assert not complete["bill.rows"]


def test_failed_attempt_is_charged_once_and_dropping_its_case_removes_retry(
    tmp_path: Path,
) -> None:
    spec = task()
    for name, data in spec["files"].items():
        (tmp_path / name).write_bytes(data)
    # The complete panel has 31 matched batches. Standard completed 29,
    # instant completed 30 and recovery completed 31. Removing cell removes
    # the only instant failure, so the recovery contrast must then coincide.
    standard = 748232 / 29
    instant = 1 - (251841 / 30) / standard
    recovery = 1 - (277923 / 31) / standard
    output = tmp_path / "release.csv"
    header = "scenario,arm,s1,s2,p1,p2,h1,h2,flag\n"
    omitted = "0.6632102959463978,0.8001906943004785,0.00079345703125,0.0001220703125,0.0047607421875,0.0009765625,0\n"
    rows = (
        f"all,instant,{instant},0.801414114238973,0.000396728515625,0.00006103515625,0.00238037109375,0.00048828125,0\n"
        f"all,recovery,{recovery},0.7860607165145164,0.000457763671875,0.00006103515625,0.00238037109375,0.00048828125,0\n"
        f"cell,recovery,{omitted}cell,instant,{omitted}"
    )
    output.write_text(header + rows, encoding="utf-8")
    result = spec["verify"](tmp_path, 1)
    assert sum(result.values()) == 2 + 4 * 7
    assert not result["release.rows"]
    # Reusing the instant denominator for recovery must fail the numeric
    # check even when the final yes/no decisions are unchanged.
    wrong = 1 - (277923 / 30) / standard
    output.write_text(header + rows.replace(str(recovery), str(wrong)), encoding="utf-8")
    revised = spec["verify"](tmp_path, 1)
    assert [k for k in result if result[k] != revised[k]] == ["release.all.recovery.net"]
