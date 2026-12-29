"""Use real desktop workbench receipts with controlled task outcomes and token bills."""

import json
import time
from copy import deepcopy
from pathlib import Path

import pytest
import test_workflow_credit
from test_desktop_contrasts import observation
from test_workflow_credit import run

from atr import adaptive, marginal
from scripts.desktop_contrasts import summarize

OP = "delivery.holm"
project = test_workflow_credit.repo


@pytest.fixture
def batch(project, monkeypatch):
    monkeypatch.chdir(project)
    home = project.parent / "control"
    switches = home / "desktop-meter"
    switches.mkdir(parents=True, exist_ok=True)

    def prepare(
        trial=1,
        *,
        full=80,
        minus=150,
        ok=True,
        partial_ok=True,
        parameters=(),
        extra=False,
        repeat=False,
        prefix=False,
        failed=False,
        reviewed=True,
    ):
        names = ["off", "auto", "minus"]
        manifest = [
            dict(
                name="feature",
                trial=trial,
                mode=arm,
                id=f"private-{trial}-{arm}",
                dir=f"outputs/case-{trial * 10 + i:08x}",
            )
            for i, arm in enumerate(names)
        ]
        rows = {}
        for rec, tokens, passed in zip(
            manifest, (200, full, minus), (True, ok, partial_ok), strict=True
        ):
            arm = rec["mode"]
            item = observation(arm, tokens, OP, trial=trial)
            item["diagnostics"]["precision"] = passed
            rows[arm] = [item]
            if arm == "off":
                continue
            folder = rec["dir"].split("/")[-1]
            suppressed = arm == "minus"
            if suppressed:
                (switches / (folder + ".json")).write_text(
                    json.dumps(
                        dict(mode="auto", cwd=str(project), until=time.time() + 600, without=OP)
                    )
                )

            def invoke(step, *options, thread=rec["id"], location=folder):
                return run(project, thread, step, *options, folder=location)

            events = []
            if failed:
                assert invoke("costs", "--alpha", "0.05").returncode != 0
                events.append(dict(operation="delivery.costs", outcome="failed"))
            if not prefix:
                assert invoke("costs").returncode == 0
                events.append(dict(operation="delivery.costs", outcome="computed"))
            for _ in range(2 if repeat else 1):
                result = invoke("holm", *(parameters if suppressed else ()))
                if suppressed:
                    assert result.returncode != 0 and b"direct" in result.stderr
                else:
                    assert json.loads(result.stdout)["table"][1][4] == 1 / 128
                events.append(dict(operation=OP, outcome="withheld" if suppressed else "computed"))
            if prefix or (extra and suppressed):
                assert invoke("costs").returncode == 0
                events.append(dict(operation="delivery.costs", outcome="computed"))
            item["local_operations"] = [dict(e, turn=1) for e in events]
            item["meter"]["workbench_calls"] = len(events)
        contrasts = summarize(rows, {"feature": OP})
        assert contrasts["pairs"][0]["identified"]
        if reviewed:
            review = adaptive.review_study(home, project, rows["off"], rows["auto"], manifest[:2])
            assert review["reviewed"] == 1
        return home, rows, manifest, contrasts

    return prepare


def test_costly_terminal_step_pauses_only_inside_the_measured_workflow(batch, project):
    for trial in (1, 2):
        args = batch(trial, full=130, minus=75)
        (event,) = marginal.record(*args)
        assert event["advice"] == ("observe" if trial == 1 else "direct")
        assert event["delta"] == -55 and event["cold_delta"] == -95
        assert not marginal.record(*args)
        assert adaptive.status(args[0])["matched_pairs"] == trial
    assert run(project, "future", "costs").returncode == 0
    result = run(project, "future", "holm")
    assert result.returncode != 0 and b"direct" in result.stderr
    assert run(project, "standalone", "holm").returncode == 0
    from test_native_loop import status

    report = status(project)
    assert report.get("workflows") == dict(
        pairs=2,
        paths=1,
        control=400,
        assisted=260,
        control_passed=2,
        assisted_passed=2,
        interventions=2,
        advice={"direct": 1},
    )
    assert not any(name in str(report) for name in ("private-", str(project), "history.csv"))


def test_preserve_a_helpful_last_step_after_the_prefix_cost_was_already_spent(batch, project):
    # Starting from native (200) was cheaper than the entire workflow (240).
    # Once the first step is sunk, fallback (350) would make it even worse.
    attempts = [batch(i, full=240, minus=350, reviewed=False) for i in (1, 2)]
    for home, rows, manifest, contrasts in attempts:
        assert (
            adaptive.review_study(home, project, rows["off"], rows["auto"], manifest[:2])[
                "reviewed"
            ]
            == 1
        )
        evidence = marginal.record(home, rows, manifest, contrasts)
    assert evidence[0]["advice"] == "prefer"
    assert run(project, "continue", "costs").returncode == 0
    terminal = run(project, "continue", "holm")
    assert terminal.returncode == 0, terminal.stderr
    assert json.loads(terminal.stdout)["table"][1][4] == 1 / 128


@pytest.mark.parametrize(
    ("settings", "vote", "reason"),
    [
        ({}, "prefer", "comparable"),
        ({"full": 120, "minus": 70, "partial_ok": False}, "prefer", "comparable"),
        ({"full": 80, "minus": 150, "ok": False}, "direct", "comparable"),
        ({"full": 100, "minus": 110}, "observe", "cache_reversal"),
        ({"extra": True}, "observe", "different_branch"),
        ({"prefix": True}, "observe", "nonterminal"),
        ({"repeat": True}, "observe", "repeated_target"),
        ({"failed": True}, "prefer", "comparable"),
    ],
)
def test_only_the_matching_terminal_computation_can_supply_advice(batch, settings, vote, reason):
    # Gather both sets of calls before publishing any feedback.
    args = [batch(i, reviewed=False, **settings) for i in (1, 2)]
    for i, (home, rows, manifest, contrasts) in enumerate(args):
        assert (
            adaptive.review_study(home, Path.cwd(), rows["off"], rows["auto"], manifest[:2])[
                "reviewed"
            ]
            == 1
        )
        (event,) = marginal.record(home, rows, manifest, contrasts)
        assert event["reason"] == reason and event["vote"] == vote
        assert event["advice"] == ("observe" if i == 0 else vote)
        assert (
            event["auto_calls"] == event["withheld_calls"] == (2 if settings.get("repeat") else 1)
        )
        assert "private" not in json.dumps(event)
    with adaptive.connect(home) as db:
        flow = db.execute("SELECT route FROM reviews LIMIT 1").fetchone()[0]
        assert marginal.advice(db, flow, "delivery.costs", time.time()) == "observe"
        assert marginal.advice(db, flow, OP, time.time() + adaptive.WINDOW + 1) == "observe"


def test_unverified_or_rebound_trial_never_reuses_real_evidence(batch):
    home, rows, manifest, contrasts = batch(reviewed=False)
    with adaptive.connect(home) as db:
        assert marginal.advice(db, "flow:unseen", OP, time.time()) == "observe"
    assert not marginal.record(home, rows, manifest, contrasts)
    adaptive.review_study(home, Path.cwd(), rows["off"], rows["auto"], manifest[:2])
    for key, val in [
        ("dir", "outputs/case-ccddffee"),
        ("dir", manifest[1]["dir"]),
        ("id", manifest[0]["id"]),
        ("id", "unknown"),
        ("trial", 2),
    ]:
        altered = deepcopy(manifest)
        altered[2][key] = val
        assert not marginal.record(home, rows, altered, contrasts)
    changed = deepcopy(rows)
    changed["auto"][0]["diagnostics"]["precision"] = False
    assert not marginal.record(home, changed, manifest, contrasts)
    changed = deepcopy(rows)
    changed["off"][0]["meter"]["noncached"] += 1
    assert not marginal.record(home, changed, manifest, contrasts)
    changed = deepcopy(rows)
    changed["minus"][0]["local_operations"].pop()
    assert not marginal.record(home, changed, manifest, contrasts)
    assert len(marginal.record(home, rows, manifest, contrasts)) == 1


def test_mismatched_parameter_is_not_the_same_calculation(batch):
    assert not marginal.record(*batch(parameters=("--alpha", "0.01")))


def test_opposing_evidence_keeps_the_default(batch):
    (first,) = marginal.record(*batch())
    (second,) = marginal.record(*batch(2, full=130, minus=70))
    assert first["vote"] == "prefer" and second["vote"] == "direct"
    assert second["advice"] == "observe"


def test_reaudit_legacy_whole_bills_once_only_after_matching_local_receipts(batch, project):
    batches = [batch(i) for i in (1, 2)]
    home = batches[0][0]
    with adaptive.connect(home) as db:
        db.execute("""CREATE TABLE marginals(
            flow TEXT, operation TEXT, control TEXT UNIQUE, candidate TEXT PRIMARY KEY,
            withheld TEXT UNIQUE, at REAL, profile TEXT, delta INTEGER, cold_delta INTEGER,
            reason TEXT, vote TEXT)""")
        for _, _, manifest, _ in batches:
            db.execute(
                """INSERT INTO marginals
                SELECT route,?,control,candidate,?,at,'legacy',70,30,'comparable','direct'
                FROM reviews WHERE candidate=?""",
                (OP, adaptive.key(manifest[2]["id"]), adaptive.key(manifest[1]["id"])),
            )
    assert run(project, "legacy", "costs").returncode == 0
    assert run(project, "legacy", "holm").returncode == 0
    for index, values in enumerate(batches, 1):
        (event,) = marginal.record(*values)
        assert event["from_turn"] == 1 and event["window_delta"] == 70
        assert event["advice"] == ("observe" if index == 1 else "prefer")
        assert not marginal.record(*values)
    status = adaptive.status(home)["workflows"]
    assert status["interventions"] == status["pairs"] == 2
    assert status["control"] == 400 and status["assisted"] == 160
