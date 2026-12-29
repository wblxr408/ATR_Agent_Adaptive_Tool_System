"""Use two delivered workbooks, a frozen task and actual local workbench receipts."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from test_bottlenecks import pair
from test_workbench import invoke
from test_workflow_credit import repo as repo_fixture

from atr import adaptive
from scripts import desktop_ledger_acceptance as ledger
from scripts import desktop_stress_sci as science
from scripts import desktop_study as study

repo = repo_fixture


@pytest.mark.parametrize("edit", [False, True])
def test_frozen_tables_must_match_the_computation_even_when_all_values_pass(
    repo, monkeypatch, edit
):
    monkeypatch.chdir(repo)
    home = repo.parent / "control"
    native, assisted = pair("ledger-i", 1)
    manifest = []
    for mode in ("off", "auto"):
        path = study.prepare(repo, "stress_sci")["dir"]
        manifest.append(dict(id="sci-" + mode, mode=mode, name="stress_sci", trial=15, dir=path))
    for i, (src, dest) in enumerate(zip(science.INPUTS, science.ARTIFACTS, strict=True), 1):
        process = subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                "-m",
                "atr.workbench",
                "delivery",
                src,
                "standard",
                "final",
                "holm",
                *science.CANDIDATES,
                "--common",
                "--alpha",
                "0.001953125",
                "-o",
                dest,
                "--brief",
            ],
            cwd=repo / path,
            env=dict(
                os.environ, CODEX_HOME=str(repo.parent / "client"), CODEX_THREAD_ID="sci-auto"
            ),
            capture_output=True,
            timeout=60,
        )
        assert process.returncode == 0, process.stderr
        if edit and i == 2:
            table = repo / path / dest
            table.write_bytes(table.read_bytes().replace(b"\n", b"\r\n"))
        study.capture(repo, path, i)
    folder = study._folder(repo, Path(path), 2)
    assert all(science.verify(folder, 2).values())
    result = study.review_deliveries(home, repo, [native], [assisted], manifest)
    assert result["reviewed"] == 1
    workflow = result["workflows"][0]
    assert workflow["acceptance"]["adoption"] == dict(
        state="partial" if edit else "adopted", matched=1 if edit else 2, generated=2, distinct=2
    )
    assert workflow["decision"]["state"] == ("observe" if edit else "canary")
    assert study.review_deliveries(home, repo, [native], [assisted], manifest)["reviewed"] == 0
    assert adaptive.status(home)["matched_pairs"] == 1


def test_single_holm_delivery_exposes_common_support_and_exact_time_effect(tmp_path):
    for source in science.INPUTS:
        (tmp_path / source).write_bytes(science.task()["files"][source])
    for i, source in enumerate(science.INPUTS):
        result = invoke(
            tmp_path,
            "delivery",
            source,
            "standard",
            "final",
            "holm",
            *science.CANDIDATES,
            "--common",
            "--brief",
            "--alpha",
            "0.001953125",
            "-o",
            science.ARTIFACTS[i],
        )
        assert result.returncode == 0, result.stderr
        assert all(science.verify(tmp_path, i + 1).values())
        receipt = json.loads(result.stdout)
        assert receipt["matched"] == {
            "final": dict(pairs=12, cases=12, blank_rounds=12, passed=[12, 12, 12, 12, 12]),
            "all": dict(pairs=31, cases=15, blank_rounds=12, passed=[29, 30, 30, 31, 31]),
        }
        assert receipt["saved_ns"][1] == ("0" if i else "1")
        assert len(receipt["saved_ns"]) == len(receipt["main"]) == 8


def test_smaller_persistent_sql_loss_is_actionable_even_when_overall_gate_passes():

    path = Path(__file__).resolve().parents[1] / "docs/desktop-start-ledger-j.json"
    scale = json.loads(path.read_bytes())["acceptance"]["scale"][0]
    finding = next(
        f
        for f in ledger._findings(scale)
        if f["layout"] == "different_contracts"
        and f["report"] == "projects"
        and f["metric"] == "sql_ms"
    )
    assert finding["code"] == "variation" and finding["losses"] == 0
    assert finding["slower_trials"] == 4 and finding["consistent_loss"]
