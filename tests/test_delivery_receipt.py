"""Exercise the delivered ledger, exact effects and operator upgrade as desktop consumers."""

import csv
import json
from fractions import Fraction

import pytest
import test_first_turn
from test_delivery_review import _experiment
from test_desktop_workflows import workflow
from test_workbench import invoke

from atr.desktop_workflows import guide
from scripts.desktop_precision_sci import task

project = test_first_turn.project
trial = test_first_turn.trial


def test_paired_report_exposes_the_first_choice_actually_used(project, trial):
    from test_workflow_credit import run

    from atr import first_turn
    from scripts.desktop_study import _attach_operations

    for i in (1, 2):
        home, rows, manifest, _ = trial(i, native=200, full=100)
        first_turn.record(home, rows, manifest)
    delivered = run(project, "future", "costs", "-o", "delivery.csv")
    assert delivered.returncode == 0
    assert run(project, "future", "holm").returncode == 0
    report = {"meter": {"workbench_calls": 2}}
    rec = dict(id="future", children=[], mode="auto", dir="outputs/case-aaaaaaaa")
    assert _attach_operations(home, rec, report)
    first, later = report["local_operations"]
    assert first["first_choice"] == "retain" and "first_choice" not in later


def test_read_back_deltas_keep_the_single_nanosecond_and_common_support(tmp_path):
    (tmp_path / "fleet.csv").write_bytes(task()["files"]["fleet.csv"])
    run = invoke(
        tmp_path,
        "delivery",
        "fleet.csv",
        "standard",
        "final",
        "costs",
        "instant",
        "delayed",
        "--common",
        "-o",
        "exposure.csv",
    )
    assert run.returncode == 0, run.stderr
    got = json.loads(run.stdout)
    rows = list(csv.reader((tmp_path / "exposure.csv").read_text().splitlines()))
    assert got["readback_rows"] == got["verified_rows"] == len(rows) - 1 == 4
    assert got["support"] == "common"
    assert got["saved_ns"][1] == "1" and rows[2][:2] == ["final", "delayed"]
    assert all(Fraction(x) != 0 for x in got["saved_ns"])
    assert got["main"][-1][2:4] == [31, 15]


@pytest.mark.parametrize("mode", ["costs", "holm"])
def test_brief_delivery_preserves_exact_csv_and_decision(tmp_path, mode):
    (tmp_path / "trial.csv").write_bytes(_experiment(7, irregular=False))
    args = ("delivery", "trial.csv", "std", "final", mode, "quick", "portable")
    standard = invoke(tmp_path, *args, "-o", "regular.csv")
    brief = invoke(tmp_path, *args, "--brief", "-o", "short.csv")
    assert brief.returncode == standard.returncode == 0, brief.stderr
    a, b = map(json.loads, [standard.stdout, brief.stdout])
    assert b["verified_rows"] == b["readback_rows"] == a["rows"]
    assert b["support"] == "separate"
    assert len(brief.stdout) < len(standard.stdout)
    assert (tmp_path / "short.csv").read_bytes() == (tmp_path / "regular.csv").read_bytes()
    assert b["main"][0][:2] == ["final", "quick"]
    assert isinstance(b["columns"], list) and len(b["columns"]) == len(b["main"][0])
    if mode == "holm":
        assert a["deletion_count"] == b["deletion_count"] == 7
        assert b["main"][0][-1] == 1
        assert b["recommended_deletions"] == a["recommended_deletions"]
    else:
        assert b["saved_ns"] == a["saved_ns"]
    assert invoke(tmp_path, *args, "--brief").returncode != 0


def test_activate_new_guide_over_exact_previous_install(tmp_path):
    from atr import desktop_workflows

    old = desktop_workflows.guide(prior_receipts=True)
    target = tmp_path / "AGENTS.md"
    target.write_bytes(b"personal" + old + b"after")
    assert workflow(tmp_path, "enable-desktop").returncode == 0
    assert target.read_bytes() == b"personal" + guide() + b"after"
    assert len(guide()) < len(old)
    assert workflow(tmp_path, "disable-desktop").returncode == 0
    assert target.read_bytes() == b"personalafter"
