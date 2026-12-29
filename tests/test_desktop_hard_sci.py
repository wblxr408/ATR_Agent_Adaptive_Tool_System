"""Consumers submit numerical findings. Table shape alone cannot earn credit."""

from __future__ import annotations

from pathlib import Path

from scripts.desktop_hard_sci import task


def test_first_turn_verifies_costs_and_missing_groups_independently(tmp_path: Path) -> None:
    study = task()
    (tmp_path / "trials.json").write_bytes(study["files"]["trials.json"])
    columns = "批次,组,配对,任务,成功,非缓存,追问,总量,毫秒,单次非缓存,单次总量,单次耗时\n"
    pooled = "all,off,83,16,81,1940738,45084,8651711,4009733,"
    pooled += f"{1940738 / 81},{8651711 / 81},{4009733 / 81}\n"
    zero = "dialog-pilot,auto,2,2,0,58492,11649,0,0,,,\n"
    budget = tmp_path / "budget.csv"
    budget.write_text(columns + pooled + zero, encoding="utf-8")
    checks = study["verify"](tmp_path, 1)
    assert not all(checks.values()), "Missing groups and wrong costs must block delivery"
    assert checks["budget.all.off.followup"]
    assert checks["budget.all.off.unit_ms"]
    assert checks["budget.dialog-pilot.auto.unit_ms"]
    assert not checks["budget.dialog-pilot.auto.ms"]
    assert not checks["budget.all.auto.tasks"]
    budget.write_text(columns + pooled + pooled, encoding="utf-8")
    assert not study["verify"](tmp_path, 1)["budget.all.off.followup"]


def test_inference_keeps_aligned_tails_and_denominators(tmp_path: Path) -> None:
    # Independently obtained by a Gray-code traversal with fractions and
    # inclusive absolute comparisons on each assignment.
    study = task()
    (tmp_path / "trials.json").write_bytes(study["files"]["trials.json"])
    (tmp_path / "robust.csv").write_text(
        "场景,指标,任务,有效,极端,差,原始,调整,支持\n"
        f"all,noncached,16,65536,10986,{1814129 / 1296},{10986 / 65536},{10986 / 65536},0\n"
        f"trials,total,16,65536,2,{3483220 / 69},{2 / 65536},{6 / 65536},1\n"
        f"desktop,noncached,16,65536,16442,{1081794 / 925},{16442 / 65536},{16442 / 65536},0\n",
        encoding="utf-8",
    )
    (tmp_path / "equal.csv").write_text(
        "场景,指标,配对,任务,均差,极端,联合,校正,支持\n"
        f"all,noncached,80,16,{3574151 / 2880},14006,26254,{26254 / 65536},0\n"
        f"cost_patch,ms,71,15,{2438917 / 150},2,8,{8 / 32768},1\n"
        f"timing_report,total,74,15,{135744841 / 2700},2,2,{2 / 32768},1\n"
        f"all,ms,80,16,{7430141 / 480},2,2,{2 / 65536},1\n",
        encoding="utf-8",
    )
    checks = study["verify"](tmp_path, 3)
    assert not all(checks.values()), "Missing budget and raw instead of maxT must fail"
    for group in (
        "robust.all.noncached",
        "robust.trials.total",
        "robust.desktop.noncached",
        "equal.all.noncached",
        "equal.cost_patch.ms",
        "equal.timing_report.total",
    ):
        sample = [v for k, v in checks.items() if k.startswith(group + ".")]
        assert len(sample) == 7 and all(sample)
    assert checks["equal.all.ms.extreme"]
    assert not checks["equal.all.ms.maxT"]
    assert not checks["equal.all.ms.adjusted"]
