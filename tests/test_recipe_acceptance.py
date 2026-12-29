"""Use a historical meter only to exercise the host's file attribution path."""

import json
import os
import subprocess
import sys

import pytest
from test_bottlenecks import pair
from test_workflow_credit import repo as repo_fixture

from scripts import desktop_study as study

repo = repo_fixture


@pytest.mark.parametrize("changed", [False, True])
def test_mixed_delivery_needs_both_code_and_measurements(repo, monkeypatch, changed):
    monkeypatch.chdir(repo)
    native, assisted = pair("ledger-i", 1)
    manifest = []
    for mode, row in zip(("off", "auto"), (native, assisted), strict=True):
        row["name"] = "recipe_case"
        directory = study.prepare(repo, row["name"])["dir"]
        manifest.append(
            dict(id="mixed-" + mode, mode=mode, name=row["name"], trial=row["trial"], dir=directory)
        )
    assisted["local_operations"] = [
        dict(operation=op, outcome="computed", turn=n)
        for op, n in [("derive.python", 1), ("derive.python", 2), ("derive.research", 2)]
    ]
    case = study._task("recipe_case")
    root = repo / directory
    for n, (inputs, output) in enumerate(zip(case["sources"], case["outputs"], strict=True)):
        attempt = subprocess.run(
            [sys.executable, "-I", "-B", "-m", "atr.workbench", "derive", *inputs, "-o", output],
            cwd=root,
            env=dict(
                os.environ, CODEX_HOME=str(repo.parent / "client"), CODEX_THREAD_ID="mixed-auto"
            ),
            capture_output=True,
            timeout=15,
        )
        assert attempt.returncode == 0, attempt.stderr
        assert json.loads(attempt.stdout)["verified"]
        if n == 0:
            assert all(case["verify"](root, 1).values())
            study.capture(repo, directory, 1)
    assert all(case["verify"](root, 2).values())
    if changed:
        path = root / case["outputs"][0]
        path.write_bytes(path.read_bytes().replace(b"fmean(", b"mean("))
        assert not all(case["verify"](root, 2).values())
    study.capture(repo, directory, 2)
    report = study.review_deliveries(repo.parent / "control", repo, [native], [assisted], manifest)
    assert report["reviewed"] == 1
    assert report["workflows"][0]["acceptance"]["adoption"] == dict(
        state="partial" if changed else "adopted",
        matched=2 if changed else 3,
        generated=3,
        distinct=3,
    )
