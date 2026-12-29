"""Controlled desktop bills and real workbench invocations for first-turn feedback."""

import csv
import json
import time

import pytest
import test_workflow_credit
from test_desktop_contrasts import observation
from test_workflow_credit import run

from atr import adaptive

project = test_workflow_credit.repo


@pytest.fixture
def trial(project, monkeypatch):
    monkeypatch.chdir(project)
    home = project.parent / "control"

    def prepare(i, *, native=90, full=120, common=False, reviewed=True, preview=False, brief=False):
        manifest = [
            dict(
                name="study",
                trial=i,
                mode=arm,
                id=f"owned-{i}-{arm}",
                dir=f"outputs/case-{2 * i + j:08x}",
            )
            for j, arm in enumerate(("off", "auto"))
        ]
        rows = {
            "off": [observation("off", native, name="study", trial=i)],
            "auto": [observation("auto", full, name="study", trial=i)],
        }
        for entries in rows.values():
            meter = entries[0]["meter"]
            meter["agent_noncached"] = 0
            for turn in meter["turns"]:
                turn.update(
                    agent_turns=0,
                    agent_noncached=0,
                    agent_usage=dict(input_tokens=0, cached_input_tokens=0, output_tokens=0),
                )
        rec = manifest[1]
        opts = ["--common"] if common else []
        folder = rec["dir"].split("/")[-1]
        if preview:
            table = run(project, rec["id"], "costs", *opts, folder=folder)
            assert len(json.loads(table.stdout)["table"]) == 5
        if brief:
            opts.append("--brief")
        first = run(project, rec["id"], "costs", *opts, "-o", "ledger.csv", folder=folder)
        assert first.returncode == 0, first.stderr
        if brief:
            opts.remove("--brief")
        second = run(project, rec["id"], "holm", *opts, folder=folder)
        assert json.loads(second.stdout)["table"][1][4] == 1 / 128
        auto = rows["auto"][0]
        auto["local_operations"] = [
            dict(operation=f"delivery.{mode}", outcome="computed", turn=n)
            for n, mode in enumerate(("costs", "holm"), 1)
        ]
        for turn in auto["meter"]["turns"]:
            turn["workbench_calls"] = 1
        auto["meter"]["workbench_calls"] = 2
        if preview:
            from scripts.desktop_study import _attach_operations

            auto["meter"]["turns"][0]["workbench_calls"] = 2
            auto["meter"]["workbench_calls"] = 3
            assert _attach_operations(home, dict(rec, children=[]), auto)
            for event, turn in zip(auto["local_operations"], (1, 1, 2), strict=True):
                event["turn"] = turn
        if reviewed:
            assert (
                adaptive.review_study(home, project, rows["off"], rows["auto"], manifest)[
                    "reviewed"
                ]
                == 1
            )
        return home, rows, manifest, first

    return prepare


def test_two_first_turn_overruns_compact_the_receipt_but_not_the_delivery(project, trial):
    from atr import first_turn

    for i in (1, 2):
        home, rows, manifest, full = trial(i)
        (event,) = first_turn.record(home, rows, manifest)
        assert event["delta"] == -30 and event["cold_delta"] == -80
        assert event["advice"] == ("observe" if i == 1 else "prefer_compact")
        assert first_turn.record(home, rows, manifest) == []
    delivered = run(project, "future", "costs", "-o", "next.csv")
    assert delivered.returncode == 0, delivered.stderr
    a = project / manifest[1]["dir"] / "ledger.csv"
    b = project / "outputs" / "case-aaaaaaaa" / "next.csv"
    with a.open(encoding="utf8", newline="") as left, b.open(encoding="utf8", newline="") as right:
        actual = list(csv.DictReader(right))
        assert actual == list(csv.DictReader(left))
        assert [int(r["pairs"]) for r in actual] == [7, 8, 7, 8]
    assert len(delivered.stdout) < len(full.stdout)
    assert json.loads(delivered.stdout)["first_choice"] == "prefer_compact"
    for key in ("columns", "main", "verified_rows", "readback_rows"):
        assert json.loads(delivered.stdout)[key] == json.loads(full.stdout)[key]
    manual = run(project, "no-destination", "costs")
    assert len(json.loads(manual.stdout)["table"]) == 5
    common = run(project, "different-design", "costs", "--common", "-o", "other.csv")
    assert isinstance(json.loads(common.stdout)["columns"], list)
    altered = project / "outputs" / "case-aaaaaaaa" / "history.csv"
    altered.write_bytes(altered.read_bytes().replace(b"T0,", b"T8,"))
    changed = run(project, "different-input", "costs", "-o", "changed.csv")
    assert isinstance(json.loads(changed.stdout)["columns"], list)


def test_two_successful_savings_retain_one_contract_once_and_expire(project, trial):
    from atr import first_turn

    for i in (1, 2):
        home, rows, manifest, previous = trial(i, native=200, full=100)
        (event,) = first_turn.record(home, rows, manifest)
        assert event["vote"] == "retain"
        assert event["advice"] == ("observe" if i == 1 else "retain")
        assert (event["delta"], event["cold_delta"]) == (100, 50)
    with adaptive.connect(home) as db:
        now = time.time()
        assert first_turn.status(db, now) == dict(pairs=2, contracts=1, advice={"retain": 1})
        assert db.execute("SELECT COUNT(*),SUM(cost) FROM reviews").fetchone()[:] == (2, 200)
        owner = adaptive.key(manifest[1]["id"])
        route, marker = db.execute(
            "SELECT route,expected FROM runs WHERE thread=? ORDER BY started", (owner,)
        ).fetchone()
        future = adaptive.key("next")
        assert first_turn.advice(db, future, route, marker, now) == "retain"
        assert first_turn.advice(db, owner, route, marker, now) == "observe"
        assert first_turn.advice(db, future, route, marker[:-1] + "!", now) == "observe"
        assert first_turn.advice(db, future, route, marker, now + adaptive.WINDOW) == "observe"
        assert first_turn.status(db, now + adaptive.WINDOW)["pairs"] == 0
    current = json.loads(run(project, "next", "costs", "-o", "after.csv").stdout)
    assert current.pop("first_choice") == "retain"
    assert current == json.loads(previous.stdout)
    explicit = json.loads(run(project, "brief", "costs", "--brief", "-o", "brief.csv").stdout)
    assert "first_choice" not in explicit
    assert explicit["verified_rows"] == current["verified_rows"] == 4


def test_avoid_cache_reversal_or_penalizing_a_helpful_first_turn(trial):
    from atr import first_turn

    home, rows, manifest, _ = trial(1, native=150, full=120)
    rows["auto"][0]["meter"]["workbench_help"] = 1
    (event,) = first_turn.record(home, rows, manifest)
    assert (event["delta"], event["cold_delta"], event["vote"]) == (30, -20, "observe")
    home, rows, manifest, _ = trial(2, native=300, full=200)
    for turn, offset in zip(rows["off"][0]["meter"]["turns"], (-180, 180), strict=True):
        turn["usage"]["input_tokens"] += offset
        turn["noncached"] += offset
    (event,) = first_turn.record(home, rows, manifest)
    assert (event["delta"], event["cold_delta"]) == (-80, -130)
    assert (event["delivery_delta"], event["delivery_cold_delta"]) == (100, 50)
    assert event["vote"] == "observe"


def test_one_identical_preview_can_precede_the_first_delivery(project, trial):
    from atr import first_turn

    for i in (1, 2):
        home, rows, manifest, _ = trial(i, native=200, full=100)
        first_turn.record(home, rows, manifest)
    result = run(project, "fresh", "costs")
    assert len(json.loads(result.stdout)["table"]) == 5
    saved = run(project, "fresh", "costs", "-o", "saved.csv")
    assert json.loads(saved.stdout).get("first_choice") == "retain"
    assert "first_choice" not in json.loads(
        run(project, "fresh", "costs", "-o", "later.csv").stdout
    )
    with adaptive.connect(home) as db:
        assert (
            db.execute(
                "SELECT COUNT(*) FROM runs WHERE thread=? AND outcome='computed'",
                (adaptive.key("fresh"),),
            ).fetchone()[0]
            == 3
        )
    for name, args in (("other", ["--common"]), ("failed", ["--alpha", "0.05"])):
        run(project, name, "costs", *args)
        assert "first_choice" not in json.loads(
            run(project, name, "costs", "-o", f"{name}.csv").stdout
        )
    assert run(project, "moved", "costs", folder="case-cccccccc").returncode == 0
    assert "first_choice" not in json.loads(
        run(project, "moved", "costs", "-o", "moved.csv").stdout
    )


def test_explicit_help_cost_is_observed_without_inferring_a_format_preference(trial):
    from atr import first_turn

    home, rows, manifest, _ = trial(1)
    rows["auto"][0]["meter"]["workbench_help"] = 1
    (event,) = first_turn.record(home, rows, manifest)
    assert event["delta"] == -30 and event["vote"] == "observe"


@pytest.mark.parametrize(
    "grade", ["failed", "unlocated", "shifted", "mismatch", "later_grade", "passed", "explicit"]
)
def test_review_follows_the_actual_receipt_after_a_preview(project, trial, grade):
    from atr import first_turn

    for i in (1, 2):
        home, rows, manifest, _ = trial(i)
        first_turn.record(home, rows, manifest)
    explicit = grade == "explicit"
    if explicit:
        prior = run(project, "outside", "costs", "-o", "unrelated.csv")
        assert json.loads(prior.stdout)["first_choice"] == "prefer_compact"
    home, rows, manifest, saved = trial(3, reviewed=False, preview=True, brief=explicit)
    auto = rows["auto"][0]
    preview, delivery, later = auto["local_operations"]
    assert "first_choice" not in preview and "first_choice" not in later
    assert (
        delivery.get("first_choice")
        == json.loads(saved.stdout).get("first_choice")
        == (None if explicit else "prefer_compact")
    )
    if grade == "unlocated":
        delivery["turn"] = None
    if grade == "shifted":
        delivery["turn"] = 2
    if grade == "later_grade":
        auto["by_turn"][1].update(passed=False, correct=0)
    if grade == "mismatch":
        delivery["first_choice"] = "retain"
    if grade == "failed" or explicit:
        auto["diagnostics"]["precision"] = False
    if explicit:
        # The reported event cannot substitute for an actual host-side choice.
        delivery["first_choice"] = "prefer_compact"
    assert (
        adaptive.review_study(home, project, rows["off"], rows["auto"], manifest)["reviewed"] == 1
    )
    events = first_turn.record(home, rows, manifest)
    assert all(e["vote"] == "observe" for e in events)
    assert first_turn.record(home, rows, manifest) == []
    follow = run(project, "after", "costs", "-o", "after.csv")
    receipt = json.loads(follow.stdout)
    assert receipt["readback_rows"] == 4
    keep = explicit or grade == "passed"
    assert receipt.get("first_choice") == ("prefer_compact" if keep else None)
    with adaptive.connect(home) as db:
        status = first_turn.status(db, time.time())
        assert status["advice"] == {("prefer_compact" if keep else "observe"): 1}
        assert status["pairs"] == 2
        assert db.execute("SELECT COUNT(*),SUM(cost) FROM reviews").fetchone()[:] == (3, 360)


def test_new_failed_grade_stops_reuse_even_when_costs_are_lower(project, trial):
    from atr import first_turn

    for i in (1, 2):
        home, rows, manifest, _ = trial(i, native=200, full=100)
        first_turn.record(home, rows, manifest)
    home, rows, manifest, _ = trial(3, native=200, full=100, reviewed=False)
    rows["auto"][0]["diagnostics"]["precision"] = False
    assert (
        adaptive.review_study(home, project, rows["off"], rows["auto"], manifest)["reviewed"] == 1
    )
    with adaptive.connect(home) as db:
        assert first_turn.status(db, time.time())["advice"].get("retain", 0) == 0
    (event,) = first_turn.record(home, rows, manifest)
    assert event["vote"] == event["advice"] == "observe"


def test_only_exact_reviewed_first_step_supplies_evidence(project, trial):
    from atr import first_turn

    home, rows, manifest, _ = trial(1, reviewed=False)
    assert first_turn.record(home, rows, manifest) == []
    assert (
        adaptive.review_study(home, project, rows["off"], rows["auto"], manifest)["reviewed"] == 1
    )
    assert first_turn.record(home, rows, manifest + [manifest[0]]) == []
    assert (
        first_turn.record(home, rows, [manifest[0], dict(manifest[1], dir="outputs/other")]) == []
    )
    auto = rows["auto"][0]
    auto["local_operations"][0]["turn"] = 2
    assert first_turn.record(home, rows, manifest) == []
    auto["local_operations"][0]["turn"] = 1
    auto["meter"]["turns"][0]["usage"]["input_tokens"] += 1
    assert first_turn.record(home, rows, manifest) == []
    auto["meter"]["turns"][0]["usage"]["input_tokens"] -= 1
    auto["local_operations"][1]["turn"] = 1
    assert first_turn.record(home, rows, manifest) == []
    auto["local_operations"][1]["turn"] = 2
    assert first_turn.record(home, rows, manifest)[0]["advice"] == "observe"
