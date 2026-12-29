"""Release evidence must survive averages and affect the next real use."""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from test_bottlenecks import pair
from test_desktop_ledger_acceptance import _pair
from test_workflow_credit import repo as repo_fixture
from test_workflow_credit import run

from atr import acceptance, adaptive
from scripts import desktop_study

repo = repo_fixture


def test_visible_study_flags_a_regression_despite_total_savings():
    both = [pair("ledger-g", i) for i in (0, 1)]
    off, auto = zip(*both, strict=True)
    result = desktop_study.report(list(off), list(reversed(auto)))
    assert result["overall"]["saving"] > 0
    report = result.get("acceptance", {})
    assert report.get("state") == "hold"
    assert report["counts"]["first_overrun"] == 1
    assert report["counts"]["quality_ceiling"] == 2
    assert report["pairs"][1]["first_delta"] == -3987
    assert "expand_coverage" in report["actions"]
    assert "inspect_failed_commands" in report["actions"]
    assert "remove_failed_attempts" not in report["actions"]


def test_direct_only_delivery_can_improve_scores_but_not_release():
    off, auto = pair("ledger-g", 0)
    off["checks"]["1.projects_empty"] = False
    off["by_turn"][0].update(correct=19, passed=False)
    auto["local_operations"] = [dict(turn=1, operation="sql.inspect", outcome="direct")]
    report = desktop_study.report([off], [auto])
    assert report["overall"]["verdict"] == "sample_improved"
    assert report["acceptance"]["state"] == "hold"


@pytest.fixture
def decision(repo):
    """Replay review outcomes under one route without rerunning the model."""
    now = time.time()
    home = repo.parent / "control"

    def record(i, flags, *, native=100, assisted=60, usable=True, full=True):
        control, candidate = f"before-{i}", f"after-{i}"
        when = now + i
        result = dict(
            trusted=True,
            off_passed=usable,
            auto_passed=True,
            flags=flags,
            full_scale=full,
            scale="incomplete" if "scale_incomplete" in flags else "clear",
        )
        for k in ("delivery_delta", "delivery_cold_delta", "parent_delta", "parent_cold_delta"):
            result[k] = native - assisted
        with adaptive.connect(home) as db:
            db.execute(
                "INSERT OR IGNORE INTO reviews VALUES(?,?,?,?,?,?,?,1)",
                ("flow:trial", control, candidate, when, native, assisted, int(usable)),
            )
            acceptance.record(db, repo, "flow:trial", control, candidate, when, result)
            return adaptive.policy(db, "flow:trial", now + 20), result["flags"]

    return record


@pytest.mark.parametrize(
    "missing", ["adoption_unknown", "adoption_partial", "adoption_unmatched", "scale_incomplete"]
)
def test_old_missing_proof_cannot_supply_a_promotion_vote_or_hide_cost(decision, missing):
    decision(1, [missing], native=1000, assisted=1)
    choice, _ = decision(2, [])
    assert choice["history"]["direct_tokens"] == 550
    assert choice["history"]["atr_tokens"] == 30.5
    assert choice["state"] == "canary"
    choice, _ = decision(3, [], assisted=150)
    assert choice["state"] == "observe"
    choice, _ = decision(4, [], assisted=40)
    assert choice["state"] == "approved"


def test_soft_warning_is_not_a_permanent_veto(decision):
    decision(1, ["first_overrun"])
    choice, _ = decision(2, [])
    assert choice["state"] == "approved"


def test_replay_retains_missing_adoption_and_prior_full_scale_evidence(decision):
    decision(1, ["capacity_gain"])
    choice, signals = decision(1, ["adoption_unmatched"], full=False)
    assert choice["state"] == "observe"
    assert set(signals) == {"adoption_unmatched", "capacity_gain"}
    choice, signals = decision(1, [])
    assert choice["state"] == "observe" and "adoption_unmatched" in signals


def test_scale_regression_is_not_weakened_by_no_native_success(decision):
    choice, _ = decision(1, ["adoption_unmatched", "scale_regression"], usable=False)
    assert choice["state"] == "direct"
    assert choice["reason"] == "verified_regression"


def study(repo, i, extra=0, source="ledger-g"):
    off, auto = pair(source, 2)
    for item in (off, auto):
        item["trial"] = i
    # Inject a controlled late expense into an otherwise complete bill.
    meter = auto["meter"]
    for m in (meter, meter["turns"][-1]):
        m["usage"]["output_tokens"] += extra
        m["noncached"] += extra
    meter["cold_start_estimate"] += extra
    thread = f"test-{i}"
    for _ in range(2):
        assert run(repo, thread, "holm").returncode == 0
    manifest = [
        dict(name=off["name"], trial=i, mode=mode, id=identity, dir="outputs/case-" + directory)
        for mode, identity, directory in [
            ("off", thread + "-off", "bbbbbbbb"),
            ("auto", thread, "aaaaaaaa"),
        ]
    ]
    return repo.parent / "control", repo, [off], [auto], manifest


def test_last_two_independent_overruns_block_a_profitable_average(repo, monkeypatch):
    monkeypatch.chdir(repo)
    for i, extra in enumerate([0, 0, 55000, 55000], 1):
        inputs = study(repo, i, extra)
        result = adaptive.review_study(*inputs)
        assert result["reviewed"] == 1
        assert adaptive.review_study(*inputs)["reviewed"] == 0
    assert run(repo, "future", "holm").returncode == 0
    assert run(repo, "future", "holm").returncode != 0
    assert run(repo, "independent", "costs").returncode == 0
    status = adaptive.status(inputs[0])
    assert status["workflows"]["assisted"] < status["workflows"]["control"]
    assert status["acceptance"]["counts"]["delivery_overrun"] == 2
    assert status["acceptance"]["pairs"] == 4
    elsewhere = repo.parent / "unrelated"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    assert adaptive.status(inputs[0])["acceptance"]["pairs"] == 0


def test_two_first_cache_reversals_do_not_veto_an_entire_calculation(repo):
    for i in (1, 2):
        inputs = study(repo, i, source="ledger-f")
        result = adaptive.review_study(*inputs)
        assert result["reviewed"] == 1
    decision = result["workflows"][0]["decision"]
    assert decision["state"] == "observe"
    assert run(repo, "future", "holm").returncode == 0
    assert run(repo, "future", "holm").returncode == 0


def test_unreconciled_turn_must_not_train_even_if_grand_total_matches(repo):
    inputs = study(repo, 1, 55000)
    inputs[3][0]["meter"]["turns"][0]["uncached_input"] += 10
    review = adaptive.review_study(*inputs)
    assert review["reviewed"] == 0
    assert review["findings"][0]["flags"] == ["evidence_gap"]
    assert adaptive.status(inputs[0])["matched_pairs"] == 0


def test_recovery_of_incomplete_screen_can_block_without_rebilling(repo):
    from atr.acceptance import Evidence

    inputs = study(repo, 1)
    before, after = (adaptive.key(r["id"]) for r in inputs[-1])
    for state in ("incomplete", "regression", "clear"):
        item = Evidence(before, after, scale=state, full=True)
        result = adaptive.review_study(*inputs, evidence={("stress_sci", 1): item})
        assert result["reviewed"] == int(state == "incomplete")
    assert adaptive.status(inputs[0])["matched_pairs"] == 1
    assert run(repo, "after", "holm").returncode == 0
    assert run(repo, "after", "holm").returncode != 0


def test_unassisted_delivery_still_shows_scale_failure():
    from atr.acceptance import finalize

    result = desktop_study.report(*[[v] for v in pair("ledger-f", 1)])
    report = result["acceptance"]
    report["scale"] = [
        dict(
            name="frontier_dev", trial=10, state="regression", findings=[dict(code="capacity_loss")]
        )
    ]
    finalize(report, result["overall"]["verdict"])
    assert report["state"] == "regression"
    assert report["counts"]["capacity_loss"] == 1


def _split(repo, folder, thread, nested):
    args = [
        "split",
        "detail",
        "batch,contract",
        "project",
        "net_tokens",
        "contract_credit",
        "billed_tokens",
        "--integer-source",
        "--sparse-credit",
        "--after-cte",
    ]
    if nested:
        args.extend(["--subsplit", "model", "project_credit", "--nulls-last"])
    return subprocess.run(
        [sys.executable, "-I", "-B", "-m", "atr.workbench", *args],
        env=dict(os.environ, CODEX_HOME=str(repo.parent / "client"), CODEX_THREAD_ID=thread),
        cwd=repo / folder,
        capture_output=True,
        timeout=10,
    )


@pytest.mark.parametrize(
    "tag,expected", [("e", "direct"), ("f9", "direct"), ("f10", "observe"), ("h13", "canary")]
)
def test_actual_ledger_correctness_alone_does_not_approve_reuse(repo, monkeypatch, tag, expected):
    monkeypatch.chdir(repo)
    before, after = _pair(repo, tag)
    for nested in (False, True):
        result = _split(repo, after, "candidate", nested)
        assert result.returncode == 0
        if tag == "h13":
            target = desktop_study._folder(repo, Path(after), 2) / (
                "models.sql" if nested else "projects.sql"
            )
            header = target.read_text(encoding="utf8").split(",\natr_leaf", 1)[0]
            target.write_text(header + result.stdout.decode(), encoding="utf8")
    off, auto = pair("ledger-h", 0)
    auto["local_operations"] = auto["local_operations"][1:]
    meter = auto["meter"]
    for m in (meter, meter["turns"][0]):
        m["workbench_calls"] -= 1
    manifest = [
        dict(name=auto["name"], trial=auto["trial"], mode=mode, dir=d, id=identity)
        for mode, d, identity in [("off", before, "native"), ("auto", after, "candidate")]
    ]
    home = repo.parent / "control"
    if tag == "h13":
        from scripts import desktop_ledger_acceptance as ledger

        docs = Path(__file__).resolve().parents[1] / "docs"
        monkeypatch.setattr(
            ledger,
            "benchmark",
            lambda *_: json.loads((docs / "ledger-h13-oracle.json").read_bytes()),
        )
        monkeypatch.setattr(
            ledger,
            "capacity",
            lambda *_: json.loads((docs / "ledger-h13-capacity.json").read_bytes()),
        )
        review = desktop_study.review_deliveries(home, repo, [off], [auto], manifest)
        assert review["scale"][0]["capacity"] is not None
        assert review["scale"][0]["capacity"]["auto"]["max_rows"] == 1428480
    else:
        review = desktop_study.review_deliveries(home, repo, [off], [auto], manifest, full=False)
    assert review["reviewed"] == 1
    gate = review["workflows"][0]
    assert gate["decision"]["state"] == expected
    assert gate["acceptance"]["adoption"]["state"] == ("adopted" if tag == "h13" else "unmatched")
    assert _split(repo, after, "later", False).returncode == 0
    assert (_split(repo, after, "later", True).returncode != 0) == (expected == "direct")
    if tag == "e":
        monkeypatch.chdir(repo / after)
        monkeypatch.setenv("CODEX_HOME", str(repo.parent / "client"))
        monkeypatch.setenv("CODEX_THREAD_ID", "new-engine")
        for nested in (False, True):
            monkeypatch.setattr(
                sys,
                "argv",
                [
                    "workbench",
                    "split",
                    "detail",
                    "batch,contract",
                    "project",
                    "net_tokens",
                    "contract_credit",
                    "billed_tokens",
                    "--integer-source",
                    "--sparse-credit",
                    "--after-cte",
                    *(["--subsplit", "model", "project_credit", "--nulls-last"] if nested else []),
                ],
            )
            updated = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    "-c",
                    "from atr import workbench,adaptive; adaptive.ALLOCATION_VERSION='next'; raise SystemExit(workbench.main())",
                    *sys.argv[1:],
                ],
                capture_output=True,
                timeout=12,
            )
            assert updated.returncode == 0, updated.stderr
        monkeypatch.chdir(repo)
    with adaptive.connect(home) as db:
        adaptive._maintain(db, time.time() + adaptive.WINDOW + 100)
    assert adaptive.status(home)["acceptance"]["pairs"] == 0
