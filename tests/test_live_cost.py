"""Unpaired native hook observations can pause a route, never approve one."""

import json
import time

import pytest
import test_workflow_credit
from test_paired_inference import INFER, _panel
from test_workflow_credit import run

from atr import adaptive

repo = test_workflow_credit.repo


@pytest.fixture
def deliver(repo, monkeypatch):
    monkeypatch.chdir(repo)
    home = repo.parent / "control"
    data = _panel()
    (repo / "metrics.csv").write_bytes(data)
    request = dict(prompt=INFER, cwd=str(repo), model="local")

    def send(session, turn="1", cost=150, child=False):
        event = dict(request, turn_id=turn, session_id=session)
        msg, _ = adaptive.submit(home, event, True)
        if not msg:
            return False
        result = json.loads(msg["hookSpecificOutput"]["additionalContext"].split("\n", 1)[1])
        if child:
            adaptive.feedback(home, dict(event, hook_event_name="SubagentStart"))
        if cost:
            usage = dict(input_tokens=cost, cached_input_tokens=10, output_tokens=10)
            adaptive.feedback(
                home,
                dict(
                    event, hook_event_name="PostModelRequest", status="completed", token_usage=usage
                ),
            )
        stop = dict(
            event, hook_event_name="Stop", last_assistant_message=json.dumps(result["output"])
        )
        adaptive.feedback(home, stop)
        adaptive.feedback(home, stop)
        return True

    assert send("previously-reviewed", cost=50)
    with adaptive.connect(home) as db:
        route = db.execute("SELECT route FROM runs").fetchone()[0]
        for i, cost in enumerate([90, 100, 10000]):
            db.execute(
                "INSERT INTO reviews VALUES(?,?,?,?,?,?,1,1)",
                (
                    route,
                    f"control-{i}",
                    adaptive.key("previously-reviewed") if not i else f"candidate-{i}",
                    time.time(),
                    cost,
                    50,
                ),
            )
    return send


def test_cost_spikes_cannot_hide_two_independent_overruns(deliver):
    assert deliver("first") and deliver("second")
    assert not deliver("paused")


def test_post_cooldown_reviewed_session_cannot_replay_old_alarm(repo, deliver, monkeypatch):
    assert deliver("left") and deliver("right")
    original = time.time()
    monkeypatch.setattr(time, "time", lambda: original + 1801)
    assert deliver("previously-reviewed", turn="2", cost=50)
    assert deliver("cheap", cost=50)


def test_one_thread_or_missing_bills_do_not_trip_guard(deliver):
    assert deliver("first") and deliver("first", turn="2")
    assert deliver("child", child=True) and deliver("unbilled", cost=None)
    assert deliver("new")
    assert deliver("another")
    assert not deliver("paused")


def test_actual_workbench_and_incomplete_feedback_are_scoped(repo, deliver, monkeypatch):
    assert deliver("clean") and deliver("child", child=True) and deliver("missing", cost=None)
    assert run(repo, "one", "costs").returncode == 0
    assert run(repo, "one", "costs").returncode == 0
    assert run(repo, "another", "costs").returncode == 0
    assert run(repo, "bad", "costs", "--common", "--alpha", "1").returncode != 0
    assert run(repo, "bad", "costs", "--common", "--alpha", "1").returncode != 0
    home = repo.parent / "control"
    data = adaptive.status(home).get("live_cost", {})
    assert data.get("same_input_repeats") == 2
    assert data["failure_retries"] == 1 and data["workbench_failures"] == 2
    assert data["workbench_runs"] == 5 and data["incomplete_turns"] == 2
    assert data["observed_tokens"] == 150 and data["adopted_turns"] == data["billed_turns"] == 1
    other = repo.parent / "different"
    other.mkdir()
    monkeypatch.chdir(other)
    assert not any(adaptive.status(home)["live_cost"].values())


def test_damaged_optional_observation_table_does_not_lose_a_real_run(repo, deliver):
    home = repo.parent / "control"
    with adaptive.connect(home) as db:
        db.execute("ALTER TABLE live_scope RENAME COLUMN turn TO old_turn")
    assert deliver("independent")
    assert run(repo, "another", "costs").returncode == 0
    status = adaptive.status(home)
    assert status["live_cost"] == {}
    assert status["outcomes"]["adopted"] == 2 and status["outcomes"]["computed"] == 1
