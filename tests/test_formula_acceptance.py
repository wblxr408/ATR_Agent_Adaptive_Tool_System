"""Verify the tool's actual output reaches the paired acceptance policy."""

import json
import os
import subprocess
import sys

import pytest
from test_bottlenecks import pair
from test_workflow_credit import repo as repo_fixture

from scripts import desktop_study as study
from scripts.desktop_formula_case import task

repo = repo_fixture


def test_derive_new_conversions_by_composing_previous_tools(repo, monkeypatch):
    from atr import adaptive
    from scripts.desktop_formula_drift import task as series

    data = series()
    root = repo / "trial"
    root.mkdir()
    monkeypatch.chdir(root)
    for f, raw in data["files"].items():
        (root / f).write_bytes(raw)
    home = repo.parent / "control"
    for i, (src, dst) in enumerate(zip(data["files"], data["outputs"], strict=True), 1):
        job = [
            sys.executable,
            "-I",
            "-B",
            "-m",
            "atr.workbench",
            "infer",
            src,
            "meter" if i < 5 else "code",
            *(["--reuse"] if i == 5 else []),
            "-o",
            dst,
        ]
        process = subprocess.run(
            job,
            cwd=root,
            env=dict(
                os.environ,
                CODEX_HOME=str(repo.parent / "client"),
                CODEX_THREAD_ID="actor-" + str(i),
            ),
            capture_output=True,
            timeout=15,
        )
        assert process.returncode == 0, (src, process.stderr)
        receipt = json.loads(process.stdout)
        assert (
            receipt["basis"]
            == ["synthesized", "synthesized", "evolved", "evolved", "remapped"][i - 1]
        )
        assert receipt["filled"] == 96
        assert all(data["verify"](root, i).values())
        status = adaptive.status(home)["formula"]
        assert status["eligible"] == int(i in (2, 4, 5))
        assert status["rejected"] == int(i >= 3)


@pytest.mark.parametrize("altered", [False, True])
def test_three_file_migration_must_bind_its_deliveries(repo, monkeypatch, altered):
    monkeypatch.chdir(repo)
    home = repo.parent / "control"
    # Separate cost fixture exercises review only. Never counted as live usage.
    native, assisted = pair("ledger-i", 1)
    manifest = []
    for mode, row in zip(("off", "auto"), (native, assisted), strict=True):
        path = study.prepare(repo, "formula_case")["dir"]
        row["name"] = "formula_case"
        manifest.append(
            dict(id="infer-" + mode, mode=mode, name="formula_case", trial=row["trial"], dir=path)
        )
    assisted["local_operations"] = [
        dict(operation="infer", outcome="computed", turn=n) for n in (1, 2, 2)
    ]
    case = task()
    for i, (src, dst) in enumerate(zip(case["files"], case["outputs"], strict=True), 1):
        result = subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                "-m",
                "atr.workbench",
                "infer",
                src,
                "signal" if i == 3 else "netunits",
                *(["--reuse"] if i == 3 else []),
                "-o",
                dst,
            ],
            cwd=repo / path,
            env=dict(
                os.environ, CODEX_HOME=str(repo.parent / "client"), CODEX_THREAD_ID="infer-auto"
            ),
            capture_output=True,
            timeout=15,
        )
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout)["basis"] == ("remapped" if i == 3 else "synthesized")
        if i == 3 and altered:
            dest = repo / path / dst
            dest.write_bytes(dest.read_bytes().replace(b"\n", b"\r\n"))
        study.capture(repo, path, i)
        assert all(case["verify"](repo / path, i).values())
    review = study.review_deliveries(home, repo, [native], [assisted], manifest)
    assert review["reviewed"] == 1, review
    workflow = review["workflows"][0]
    assert workflow["acceptance"]["adoption"] == dict(
        state="partial" if altered else "adopted",
        matched=2 if altered else 3,
        generated=3,
        distinct=3,
    )
    assert workflow["decision"]["state"] == ("observe" if altered else "canary")
