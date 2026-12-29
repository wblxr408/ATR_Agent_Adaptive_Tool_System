"""Field-level audit of masked controls, failures, exact tail ties and exclusions."""

from __future__ import annotations

from pathlib import Path

from scripts.desktop_blind_sci import task

# Independent reference from expanding the Cartesian product in two halves,
# retaining every repeated sum. Columns give the observed difference and tails
# as counts, without any rounding before the adjustment.
_PHASE = {
    "all": (16, (2380, 1848, 1940), (14644.518342821, 77173.70524984188, 25927.642631246046), 5544),
    "pilot": (
        15,
        (1796, 1068, 912),
        (11990.266666666666, 56424.86666666667, 18847.066666666666),
        2736,
    ),
    "confirm": (
        13,
        (944, 1172, 1356),
        (19866.006493506495, 116656.90909090909, 39659.155844155845),
        2832,
    ),
}


def _study(root: Path) -> None:
    (root / "replay.json").write_bytes(task()["files"]["replay.json"])
    with (root / "pressure.csv").open("w", encoding="utf-8") as stream:
        stream.write("阶段,测量项,任务数,组合数,计数,观测,原始概率,校正概率,建议\n")
        for s, (n, counts, differences, adjusted) in _PHASE.items():
            valid = 2**n
            for i, metric in enumerate(("noncached", "total", "ms")):
                stream.write(
                    f"{s},{metric},{n},{valid},{counts[i]},{differences[i]:.8f},"
                    f"{counts[i] / valid:.8f},{adjusted / valid:.8f},0\n"
                )


def test_costs_include_failed_attempts_and_all_multiplicities(tmp_path: Path) -> None:
    _study(tmp_path)
    evaluate = task()["verify"]
    assert all(evaluate(tmp_path, 1).values())
    file = tmp_path / "pressure.csv"
    text = file.read_text(encoding="utf-8")
    file.write_text(text.replace(",2380,", ",2378,"), encoding="utf-8")
    score = evaluate(tmp_path, 1)
    assert not all(score.values()), "dropping a tied pair of signs must fail"
    assert [k for k, passed in score.items() if not passed] == ["pressure.all.noncached.extreme"]


def test_cluster_level_control_counts_and_max_adjustment(tmp_path: Path) -> None:
    _study(tmp_path)
    (tmp_path / "balance.csv").write_text(
        "删除,指标,配对数,组数,均差,单项,最大值,校正,支持\n"
        "all,noncached,90,15,11707.380952380952,1780,2212,0.0675048828125,0\n"
        "mask_count,total,83,14,64664.32653061225,176,292,0.017822265625,0\n"
        "short,ms,83,14,17959.897959183672,630,888,0.05419921875,0\n"
        "mask_cell,ms,86,14,19405.377551020407,338,338,0.02685546875,0\n",
        encoding="utf-8",
    )
    score = task()["verify"](tmp_path, 2)
    assert not all(score.values()), "missing deletions and unadjusted count must fail"
    assert not score["balance.mask_cell.ms.maxT"]
    assert score["balance.mask_cell.ms.extreme"]
    for group in ("all.noncached", "mask_count.total", "short.ms"):
        values = [passed for k, passed in score.items() if k.startswith(f"balance.{group}.")]
        assert len(values) == 7 and all(values)
