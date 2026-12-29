"""Whole-delivery credit must affect only an observed, scoped sequence."""

import csv
import json
import os
import subprocess
import sys
import time

import pytest
from test_delivery_study import experiment

from atr import adaptive
from atr.client_install import install_codex


@pytest.fixture
def repo(tmp_path):
    project = tmp_path / "repo"
    (project / ".git").mkdir(parents=True)
    install_codex(tmp_path / "control", tmp_path / "client")
    return project


def run(repo, thread, step, *extra, folder="case-aaaaaaaa"):
    cwd = repo / "outputs" / folder
    cwd.mkdir(parents=True, exist_ok=True)
    if not (cwd / "history.csv").exists():
        (cwd / "history.csv").write_bytes(
            experiment(*([[1] * 8] * 4)).replace(b"T0,x,b,", b"T0,y,b,")
        )
    return subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            "-m",
            "atr.workbench",
            "delivery",
            "history.csv",
            "base",
            "active",
            step,
            "b",
            "r",
            *extra,
        ],
        cwd=cwd,
        env=dict(os.environ, CODEX_HOME=str(repo.parent / "client"), CODEX_THREAD_ID=thread),
        capture_output=True,
        timeout=8,
    )


def review(repo, name, *, paid=170, ok=True, count=2, isolated=True):
    def row(on, cost):
        return dict(
            name="trial",
            trial=1,
            checks={"business": True},
            diagnostics={"precision": ok if on else True},
            assignment=dict(isolated=isolated, prompts_matched=True, guide_events=[on]),
            meter=dict(
                complete=True,
                noncached=cost,
                receipts=1,
                last_usage_checks=1,
                workbench_calls=count if on else 0,
                usage=dict(input_tokens=cost + 20, cached_input_tokens=30, output_tokens=10),
                turns=[dict(model="astra", effort="ultra", turn_trigger="app_tool_create_thread")],
            ),
        )

    manifest = [
        dict(name="trial", trial=1, mode="auto", id=name, dir="outputs/case-aaaaaaaa"),
        dict(name="trial", trial=1, mode="off", id=name + "-off", dir="outputs/case-bbbbbbbb"),
    ]
    return adaptive.review_study(
        repo.parent / "control", repo, [row(False, 100)], [row(True, paid)], manifest
    )


def test_shared_support_is_an_explicit_cli_design(repo):
    result = run(repo, "study", "costs", "--common", "-o", "ledger.csv")
    assert result.returncode == 0, result.stderr
    with (repo / "outputs/case-aaaaaaaa/ledger.csv").open() as f:
        rows = list(csv.reader(f))
    assert [int(r[2]) for r in rows[1:]] == [7, 7, 7, 7]
    assert [int(r[2]) for r in json.loads(run(repo, "normal", "costs").stdout)["table"][1:]] == [
        7,
        8,
        7,
        8,
    ]


def test_every_delivered_contrast_is_independently_recomputed(repo):
    for i, (mode, flags, expected) in enumerate(
        [("costs", [], 4), ("holm", [], 20), ("holm", ["--common"], 18)]
    ):
        result = run(repo, "review", mode, *flags, "-o", f"table{i}.csv")
        payload = json.loads(result.stdout)
        assert payload.get("verified_rows") == expected == payload["rows"]
        if mode == "holm":
            assert payload["main"][0][4] == 1 / 128


def test_review_consumed_once_and_only_after_same_order_and_same_input(repo):
    for name in ("first", "second"):
        assert run(repo, name, "costs").returncode == 0
        assert json.loads(run(repo, name, "holm").stdout)["table"][1][4] == 1 / 128
        assert review(repo, name)["reviewed"] == 1
        assert review(repo, name)["reviewed"] == 0
    status = adaptive.status(repo.parent / "control")
    assert status["matched_pairs"] == 2 and status["policies"] == {"direct": 1}
    assert run(repo, "fresh", "costs").returncode == 0
    blocked = run(repo, "fresh", "holm")
    assert blocked.returncode != 0 and b"direct" in blocked.stderr
    assert (
        run(repo, "reverse", "holm").returncode == 0
        and run(repo, "reverse", "costs").returncode == 0
    )
    assert run(repo, "other-dir", "costs").returncode == 0
    assert run(repo, "other-dir", "holm", folder="case-cccccccc").returncode == 0
    assert run(repo, "change", "costs").returncode == 0
    path = repo / "outputs/case-aaaaaaaa/history.csv"
    path.write_bytes(path.read_bytes().replace(b"T1", b"T9"))
    assert run(repo, "change", "holm").returncode == 0


def test_precision_regression_and_incomplete_traces_are_not_promoted(repo):
    for name in ("valid", "mixed", "short", "cross"):
        assert run(repo, name, "costs").returncode == 0
        assert (
            run(
                repo, name, "holm", folder="case-dddddddd" if name == "cross" else "case-aaaaaaaa"
            ).returncode
            == 0
        )
    assert review(repo, "mixed", isolated=False)["reviewed"] == 0
    assert review(repo, "short", count=3)["reviewed"] == 0
    assert review(repo, "cross")["reviewed"] == 0
    assert review(repo, "valid", paid=40, ok=False)["reviewed"] == 1
    assert run(repo, "future", "costs").returncode == 0
    assert run(repo, "future", "holm").returncode != 0
    assert run(repo, "standalone", "holm").returncode == 0


def test_withheld_trial_records_intent_but_never_trains_full_policy(repo):
    switches = repo.parent / "control/desktop-meter"
    switches.mkdir(parents=True, exist_ok=True)
    path = switches / "case-aaaaaaaa.json"
    path.write_text(
        json.dumps(
            dict(mode="auto", cwd=str(repo), until=time.time() + 900, without="delivery.holm")
        )
    )
    assert run(repo, "treatment", "costs").returncode == 0
    blocked = run(repo, "treatment", "holm")
    assert blocked.returncode and b"direct" in blocked.stderr
    assert review(repo, "treatment")["reviewed"] == 0
    assert run(repo, "daily", "holm", folder="case-cccccccc").returncode == 0
    path.write_text(
        json.dumps(dict(mode="auto", cwd=str(repo), until=time.time() - 1, without="delivery.holm"))
    )
    assert run(repo, "expired", "holm").returncode == 0


@pytest.mark.parametrize("flags", [["--audit-desktop"], []])
def test_host_three_arm_audit_learns_only_from_freshly_bound_trials(
    repo, monkeypatch, capsys, flags
):
    from datetime import UTC, datetime

    from test_desktop_contrasts import observation

    from scripts import desktop_study as study

    monkeypatch.chdir(repo)
    home = repo.parent / "control"
    switches = home / "desktop-meter"
    switches.mkdir(parents=True, exist_ok=True)
    manifest = []
    deliveries = {}
    windows = {}
    for i, (arm, cost) in enumerate((("off", 200), ("auto", 85), ("minus", 135))):
        ident = f"thread-{arm}"
        folder = f"case-{i:08x}"
        rec = dict(id=ident, mode=arm, name="scale_dev", trial=1, dir="outputs/" + folder)
        if arm == "minus":
            rec["without"] = "delivery.holm"
            (switches / (folder + ".json")).write_text(
                json.dumps(
                    dict(
                        mode="auto", cwd=str(repo), without=rec["without"], until=time.time() + 600
                    )
                )
            )
        if arm != "off":
            begin = datetime.now(UTC)
            assert not run(repo, ident, "costs", folder=folder).returncode
            boundary = datetime.now(UTC)
            assert bool(run(repo, ident, "holm", folder=folder).returncode) == (arm == "minus")
            windows[ident] = [(begin, boundary), (boundary, datetime.now(UTC))]
        deliveries[ident] = observation(arm, cost, "delivery.holm", name="scale_dev")
        deliveries[ident].pop("local_operations")
        # The three-arm summary alone has no per-turn command/child receipts.
        # Supply the host meter fields used in the live two-arm audit too.
        meter = deliveries[ident]["meter"]
        for turn in meter["turns"]:
            child = meter["agent_noncached"] if turn["turn"] == 1 else 0
            turn.update(
                agent_usage=dict(input_tokens=child, cached_input_tokens=0, output_tokens=0),
                agent_turns=int(bool(child)),
                agent_noncached=child,
                uncached_input=turn["noncached"] - turn["usage"]["output_tokens"],
                elapsed_ms=100,
                commands=1,
                command_failures=int(arm == "minus" and turn["turn"] == 2),
                workbench_calls=int(arm != "off"),
                workbench_failures=int(arm == "minus" and turn["turn"] == 2),
                workbench_unknown=0,
                workbench_help=0,
                atr_mcp=0,
            )
        for field in (
            "uncached_input",
            "elapsed_ms",
            "commands",
            "command_failures",
            "workbench_calls",
            "workbench_failures",
            "workbench_unknown",
            "workbench_help",
        ):
            meter[field] = sum(t[field] for t in meter["turns"])
        manifest.append(rec)

    def replay(ident, n, binding):
        binding.turns = binding.matches = n
        binding.guides = [ident != "thread-off"]
        for num, (start, end) in enumerate(windows.get(ident, []), 1):
            binding.close_window(num, start, end)
        return deliveries[ident]["meter"]

    monkeypatch.setattr(study, "measure", replay)
    monkeypatch.setattr(
        study, "grade", lambda root, folder, *args: deliveries[manifest[int(folder[-1])]["id"]]
    )
    path = repo / "cases.json"
    path.write_text(json.dumps(manifest))
    monkeypatch.setattr(
        sys, "argv", ["study", "report", str(path), *flags, "--learn-home", str(home)]
    )
    study.main()
    data = json.loads(capsys.readouterr().out)
    assert data["contrasts"]["spent"] == 420
    assert data["contrasts"]["pairs"][0]["identified"]
    assert data["learning"]["reviewed"] == 1
    assert data["learning"]["marginal"][0]["delta"] == 50
    event = data["learning"]["marginal"][0]
    assert event["from_turn"] == 2 and event["window_delta"] == 0
    assert event["vote"] == "observe"
    assert data["learning"]["first_turn"][0]["delta"] == 115
    assert adaptive.status(home)["first_turn"]["pairs"] == 1
    study.main()
    repeated = json.loads(capsys.readouterr().out)["learning"]
    assert repeated["reviewed"] == 0 and not repeated["first_turn"]
    log = switches / "case-00000000.jsonl"
    log.write_text(json.dumps(dict(mode="off", bytes=0, evidence=False, ms=1)) + "\n")
    study.main()
    empty = json.loads(capsys.readouterr().out)
    assert empty["overall"]["saving"] == pytest.approx(1 - 85 / 200)
    assert empty["contrasts"]["pairs"][0]["native_comparable"]
    log.write_text(json.dumps(dict(mode="auto", bytes=60, evidence=True, ms=3)) + "\n")
    study.main()
    mixed = json.loads(capsys.readouterr().out)
    assert mixed["overall"]["saving"] is None
    assert not mixed["contrasts"]["pairs"][0]["native_comparable"]
    assert mixed["contrasts"]["spent"] == 420
