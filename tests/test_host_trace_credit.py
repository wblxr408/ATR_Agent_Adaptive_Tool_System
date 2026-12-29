"""Whole-workflow credit for real workbench processes hidden behind a launcher."""

import json
import os
import subprocess
import sys
from copy import deepcopy
from datetime import UTC, datetime

import pytest
import test_marginal
from test_delivery_study import experiment
from test_desktop_contrasts import observation
from test_workflow_credit import run

from atr import adaptive, first_turn, marginal
from atr.usage_attribution import count_workbench
from scripts.desktop_contrasts import summarize
from scripts.desktop_meter import StudyBinding
from scripts.desktop_study import _attach_operations

project = test_marginal.project
batch = test_marginal.batch


def _zero(rows):
    for arm in ("off", "auto"):
        row = rows[arm][0]
        row.update(submit_receipts=0, delegated_operations=0)
        for meter in (row["meter"], *row["meter"]["turns"]):
            meter.update(workbench_calls=0, atr_mcp=0, workbench_unknown=0, workbench_failures=0)


@pytest.fixture
def launched(project, monkeypatch):
    monkeypatch.chdir(project)
    home = project.parent / "control"

    def wrap(i, *, single=False):
        manifest = [
            dict(
                name="study",
                trial=i,
                mode=arm,
                id=f"wrapped-{i}-{arm}",
                dir=f"outputs/case-{i * 2 + j:08x}",
                children=[],
            )
            for j, arm in enumerate(("off", "auto"))
        ]
        rows = {
            "off": [observation("off", 90, name="study", trial=i)],
            "auto": [observation("auto", 120, name="study", trial=i)],
        }
        _zero(rows)
        rec = manifest[1]
        cwd = project / rec["dir"]
        cwd.mkdir(parents=True)
        (cwd / "history.csv").write_bytes(
            experiment(*([[1] * 8] * 4)).replace(b"T0,x,b,", b"T0,y,b,")
        )
        binding = StudyBinding(project, [])
        auto = rows["auto"][0]
        options = [["costs", "b", "r", "-o", "ledger.csv"]]
        if not single:
            options.append(["holm", "b", "r"])
        for turn, flags in enumerate(options, 1):
            launcher = [
                sys.executable,
                "-I",
                "-B",
                "-c",
                "import subprocess,sys; executable = sys.executable; "
                "subprocess.run([executable,'-I','-B','-m','atr.workbench','delivery',"
                "'history.csv','base','active',*sys.argv[1:]],check=True)",
                *flags,
            ]
            start = datetime.now(UTC)
            result = subprocess.run(
                launcher,
                cwd=cwd,
                env=dict(
                    os.environ, CODEX_HOME=str(project.parent / "client"), CODEX_THREAD_ID=rec["id"]
                ),
                capture_output=True,
                timeout=10,
                check=True,
            )
            binding.close_window(turn, start, datetime.now(UTC))
            payload = json.loads(result.stdout)
            if turn == 1:
                assert payload["verified_rows"] == 4
            else:
                assert payload["table"][1][4] == 1 / 128
            for meter in (auto["meter"], auto["meter"]["turns"][turn - 1]):
                count_workbench(meter, dict(command=launcher, status="completed"), False)
                assert meter["workbench_calls"] == 0
        assert _attach_operations(home, manifest[0], rows["off"][0])
        assert _attach_operations(home, dict(rec, binding=binding), auto)
        assert [e["turn"] for e in auto["local_operations"]] == list(range(1, len(options) + 1))
        return home, rows, manifest

    return wrap


def _review(project, home, rows, manifest):
    return adaptive.review_study(home, project, rows["off"], rows["auto"], manifest[:2])


def test_wrapped_loss_reaches_only_the_observed_combination(project, launched):
    for i in (1, 2):
        home, rows, manifest = launched(i)
        result = _review(project, home, rows, manifest)
        assert result["reviewed"] == 1
        (flow,) = result["workflows"]
        assert flow["attribution"] == "host_trace" and flow["local_calls"] == 2
        assert flow["operations"] == ["delivery.costs", "delivery.holm"]
        assert (flow["baseline"], flow["assisted"]) == (90, 120)
        assert _review(project, home, rows, manifest)["reviewed"] == 0
        assert first_turn.record(home, rows, manifest) == []
    status = adaptive.status(home)
    assert status["matched_pairs"] == status["workflows"]["pairs"] == 2
    assert status["first_turn"]["pairs"] == 0
    saved = json.loads(run(project, "later", "costs", "-o", "delivery.csv").stdout)
    assert saved["verified_rows"] == 4 and "first_choice" not in saved
    final = run(project, "later", "holm")
    assert final.returncode != 0 and b"direct" in final.stderr
    assert json.loads(run(project, "alone", "holm").stdout)["table"][1][4] == 1 / 128


def test_scanner_zero_is_never_standalone_credit(project, launched):
    home, rows, manifest = launched(1, single=True)
    assert _review(project, home, rows, manifest)["reviewed"] == 0
    assert adaptive.status(home)["matched_pairs"] == 0


def test_scanner_zero_demands_a_complete_local_trace_and_turns(project, launched):
    home, original, manifest = launched(1)
    for invalidate in (
        lambda a: a["meter"].pop("workbench_calls"),
        lambda a: a["meter"].update(workbench_calls=False),
        lambda a: a["meter"].update(workbench_calls=-1),
        lambda a: a["meter"]["turns"][0].update(workbench_calls=1),
        lambda a: a["meter"]["turns"][0].update(last_usage_checks=1),
        lambda a: a["meter"]["turns"][0].update(atr_mcp=1),
        lambda a: a["meter"]["turns"][0].update(workbench_help=1),
        lambda a: a["meter"]["turns"][0].update(workbench_unknown=1),
        lambda a: a["meter"].update(receipts=3, last_usage_checks=3),
        lambda a: a["by_turn"][1].update(correct=0, passed=False),
        lambda a: a.update(submit_receipts=1),
        lambda a: a.pop("delegated_operations"),
        lambda a: a["assignment"].update(prompts_matched=False),
        lambda a: a["local_operations"].pop(),
        lambda a: a["local_operations"][1].update(turn=None),
        lambda a: a["local_operations"][1].update(outcome="failed"),
        lambda a: a["local_operations"][0].update(delegated=True),
        lambda a: a["local_operations"][0].update(operation="split"),
    ):
        rows = deepcopy(original)
        invalidate(rows["auto"][0])
        assert _review(project, home, rows, manifest)["reviewed"] == 0
    for pollute in (
        lambda b: b["meter"]["turns"][0].update(workbench_help=1),
        lambda b: b["meter"]["turns"][0].update(workbench_calls=1),
        lambda b: b["local_operations"].append(dict(operation="split", outcome="computed", turn=1)),
        lambda b: b.update(submit_receipts=1),
    ):
        rows = deepcopy(original)
        pollute(rows["off"][0])
        assert _review(project, home, rows, manifest)["reviewed"] == 0
    bad_location = [manifest[0], dict(manifest[1], dir="outputs/case-ffffffff")]
    assert _review(project, home, original, bad_location)["reviewed"] == 0
    assert adaptive.status(home)["matched_pairs"] == 0
    assert _review(project, home, original, manifest)["reviewed"] == 1


def test_hidden_regression_does_not_need_a_second_delivery_failure(project, launched):
    home, rows, manifest = launched(1)
    rows["auto"][0]["diagnostics"]["precision"] = False
    (flow,) = _review(project, home, rows, manifest)["workflows"]
    assert not flow["passed"] and flow["decision"]["state"] == "direct"
    assert (
        json.loads(run(project, "retry", "costs", "-o", "retry.csv").stdout)["verified_rows"] == 4
    )
    denied = run(project, "retry", "holm")
    assert denied.returncode != 0 and b"direct" in denied.stderr
    assert json.loads(run(project, "different", "holm").stdout)["table"][1][4] == 1 / 128


def test_host_trace_preserves_failed_attempts_but_does_not_teach_a_marginal(project, batch):
    home, rows, manifest, _ = batch(failed=True, reviewed=False)
    _zero(rows)
    auto = rows["auto"][0]
    auto["meter"]["workbench_help"] = 2
    for turn in auto["meter"]["turns"]:
        turn["workbench_help"] = 1
    contrast = summarize(rows, {"feature": test_marginal.OP})
    assert contrast["pairs"][0]["identified"]
    result = _review(project, home, rows, manifest)
    assert result["reviewed"] == 1
    assert result["workflows"][0]["operations"] == [
        "delivery.costs",
        "delivery.costs",
        "delivery.holm",
    ]
    assert marginal.record(home, rows, manifest, contrast) == []
    assert adaptive.status(home)["workflows"]["interventions"] == 0
