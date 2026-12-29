"""Cross-turn evidence must survive edits, failed runs and cache skew."""

import pytest
from test_desktop_meter import ID, sample, write

from scripts import desktop_meter


def test_preserve_first_failed_delivery_and_exclude_raw_logs(tmp_path):
    from scripts.desktop_study import capture, grade, prepare

    case = prepare(tmp_path, "repair")
    root = tmp_path / case["dir"]
    assert case["prompts"][0].count(case["dir"]) == 1
    capture(tmp_path, case["dir"], 1)
    path = root / "billing.py"
    path.write_text("raise ValueError('PRIVATE_RESULT')")
    with pytest.raises(FileExistsError):
        capture(tmp_path, case["dir"], 1)
    capture(tmp_path, case["dir"], 2)
    write(tmp_path, sample())
    result = grade(tmp_path, case["dir"], "repair", desktop_meter.measure(ID, 2, home=tmp_path), 1)
    assert not all(result["checks"].values()) and len(result["by_turn"]) == 2
    assert not result["by_turn"][0]["passed"] and not result["by_turn"][1]["passed"]
    assert "PRIVATE_RESULT" not in str(result)
    assert case["dir"] not in str(result) and ID not in str(result)
    assert result["meter"]["cold_start_estimate"] == 175


def test_no_partly_billed_or_unmatched_sample_can_win(tmp_path):
    from scripts.desktop_study import report

    write(tmp_path, sample())
    good = dict(
        name="dev",
        trial=2,
        meter=desktop_meter.measure(ID, 2, home=tmp_path),
        checks=dict(aligned=True),
        by_turn=[{"passed": True}, {"passed": True}],
    )
    bad = dict(good, trial=3, meter=desktop_meter.measure(ID, 3, home=tmp_path))
    assert report([good], [bad])["overall"]["verdict"] == "incomplete"
    assert report([good], [good])["overall"]["verdict"] == "hold"
    assert report([good], [good])["overall"]["cold_saving"] == 0
    assert report([good], [good])["overall"]["followup_saving"] == 0
    assert report([good], [good])["overall"]["off"]["turns_passed"] == 2
