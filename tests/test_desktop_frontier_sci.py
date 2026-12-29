"""Turn-level acceptance for the archived policy comparison."""

from __future__ import annotations

from pathlib import Path

from scripts.desktop_frontier_sci import task


def test_empty_replay_and_omissions_cannot_pass(tmp_path: Path) -> None:
    spec = task()
    (tmp_path / "routes.csv").write_bytes(spec["files"]["routes.csv"])
    assert not all(spec["verify"](tmp_path, 1).values()), "missing numerical decisions"
    assert not all(spec["verify"](tmp_path, 2).values()), "missing common support"


_HEADER = "样本,策略,非缓存,时间,净概率,耗时概率,校正一,校正二,支持\n"
_FIRST = _HEADER + (
    "all,limited,0.04639406696004942,0.1143637904390093,0.234039306640625,0.156707763671875,0.31341552734375,0.31341552734375,0\n"
    "holdout,dialog,0.09086848508216225,0.06990457676342127,0.00390625,0.03515625,0.015625,0.10546875,0\n"
    "report,full,0.4725945366444769,0.2854104799883275,6.198883056640625e-06,0.00025081634521484375,4.9591064453125e-05,0.001708984375,0\n"
    "all,batch,0.47452580447681275,0.3632001912252483,0.0001220703125,0.0006103515625,0.0008544921875,0.0030517578125,1\n"
)
_COMMON = _HEADER + (
    "all,limited,0.04639406696004942,0.1143637904390093,0.234039306640625,0.156707763671875,0.5,0.5,0\n"
    "all,batch,0.4926808220661194,0.3291609989022302,0.000244140625,0.000244140625,0.00146484375,0.00146484375,1\n"
)


def test_recalculate_family_and_support_for_every_policy(tmp_path: Path) -> None:
    spec = task()
    (tmp_path / "routes.csv").write_bytes(spec["files"]["routes.csv"])
    (tmp_path / "selection.csv").write_text(_FIRST, encoding="utf-8")
    (tmp_path / "coverage.csv").write_text(_COMMON, encoding="utf-8")
    result = spec["verify"](tmp_path, 2)
    assert not all(result.values()), "a subset of scenarios is not a full delivery"
    for key in (
        "selection.all.limited",
        "selection.holdout.dialog",
        "selection.report.full",
        "selection.all.batch",
        "coverage.all.limited",
        "coverage.all.batch",
    ):
        cells = [v for k, v in result.items() if k.startswith(key + ".")]
        assert len(cells) == 7 and all(cells)
    assert "coverage.report.full.recommend" not in result
    (tmp_path / "coverage.csv").write_text(_FIRST, encoding="utf-8")
    failed = spec["verify"](tmp_path, 2)
    assert not failed["coverage.all.limited.holm_time"]
    assert failed["coverage.all.limited.p_time"]
    assert not failed["coverage.all.batch.net"]


def test_both_savings_and_significance_cannot_override_failure_rate(tmp_path: Path) -> None:
    spec = task()
    (tmp_path / "routes.csv").write_bytes(spec["files"]["routes.csv"])
    text = _FIRST.replace("0.001708984375,0", "0.001708984375,1")
    (tmp_path / "selection.csv").write_text(text, encoding="utf-8")
    score = spec["verify"](tmp_path, 1)
    assert not all(score.values()), "wrong recommendation after omitting a failure cluster"
    assert not score["selection.report.full.recommend"]
