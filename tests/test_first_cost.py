"""The previous two split overruns must change browsing, not pricing or permission."""

import json
import os
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from copy import deepcopy
from pathlib import Path

import pytest
import test_first_turn
from test_workflow_credit import run

from atr import adaptive, first_turn

project = test_first_turn.project
trial = test_first_turn.trial


@pytest.fixture
def review(project, monkeypatch):
    monkeypatch.chdir(project)
    monkeypatch.setenv("CODEX_HOME", str(project.parent / "client"))
    home = project.parent / "control"

    def prepare(tag, i=1, change=None, distinct=False):
        # Replay real usage vectors with matching local executions in a test
        # control directory. These are controlled tests, never fresh trials.
        source = Path(__file__).resolve().parents[1] / "docs" / f"desktop-start-{tag}.json"
        rows = {
            arm: [next(r for r in records if r["name"] == "frontier_dev")]
            for arm, records in json.loads(source.read_bytes())["rows"].items()
        }
        manifest = [
            dict(
                id=f"{tag}-{i}-{arm}",
                mode=arm,
                name="frontier_dev",
                trial=rows[arm][0]["trial"],
                dir=f"outputs/case-{2 * i + j:08x}",
            )
            for j, arm in enumerate(rows)
        ]
        rec = manifest[1]
        cwd = project / rec["dir"]
        cwd.mkdir(parents=True)
        for index, ev in enumerate(rows["auto"][0]["local_operations"]):
            if ev["operation"] == "sql.inspect":
                (cwd / "plain.py").write_text("data = []")
                args = ["sql", "plain.py"]
            else:
                args = ["split", "units", "batch", "part", "size", "1", "paid"]
                if distinct:
                    args[-1] += str(index)
            p = subprocess.run(
                [sys.executable, "-I", "-B", "-m", "atr.workbench", *args],
                cwd=cwd,
                env=dict(os.environ, CODEX_THREAD_ID=rec["id"]),
                capture_output=True,
                timeout=10,
            )
            if ev["outcome"] == "failed":
                assert p.returncode
            else:
                assert p.returncode == 0, p.stderr
                with closing(sqlite3.connect(":memory:")) as db:
                    db.execute("CREATE TABLE units(batch,part,size)")
                    db.execute("INSERT INTO units VALUES(1,'x',10)")
                    assert db.execute(p.stdout.decode(), (2,)).fetchall() == [(1, "x", 10, 8)]
        if change:
            change(rows["auto"][0])
        assert (
            adaptive.review_study(home, project, rows["off"], rows["auto"], manifest)["reviewed"]
            == 1
        )
        return home, rows, manifest

    return prepare


def _choice(monkeypatch, name):
    monkeypatch.setenv("CODEX_THREAD_ID", name)
    Path("records.py").write_text(
        'SCHEMA="CREATE TABLE facts(id INTEGER PRIMARY KEY, label TEXT);"\n'
        'FACTS=[(1,"private"),(2,None)]\n'
    )
    process = subprocess.run(
        [sys.executable, "-I", "-B", "-m", "atr.workbench", "sql", "records.py", "--layout"],
        capture_output=True,
        timeout=10,
        check=True,
    )
    result = json.loads(process.stdout)
    assert result["literal_rows"] == {"FACTS": 2}
    assert result["tables"]["facts"]["fields"]["label"] == "TEXT"
    assert b"private" not in process.stdout
    nulls = result["tables"]["facts"].get("null_counts")
    assert nulls is None if result.get("compact") else nulls == {"label": 1}
    return result.get("compact", False)


def test_layout_and_query_inspection_have_separate_decisions(project, review, monkeypatch):
    home = project.parent / "control"
    inspect = adaptive.route_key(project, "workbench", "sql.inspect", 80)
    with adaptive.connect(home) as db:
        adaptive._trip(db, inspect, time.time(), "noncached_cost")
    assert not _choice(monkeypatch, "read-layout")
    with adaptive.connect(home) as db:
        route = db.execute("SELECT route FROM runs WHERE outcome='computed'").fetchone()[0]
        adaptive._trip(db, route, time.time(), "noncached_cost")
    monkeypatch.setenv("CODEX_THREAD_ID", "veto-layout")
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-m", "atr.workbench", "sql", "records.py", "--layout"],
        capture_output=True,
        timeout=10,
    )
    assert result.returncode == 2 and not result.stdout


@pytest.mark.parametrize("tag", ("reverse", "challenge"))
def test_first_turn_overrun_targets_sample_detail_only(project, review, monkeypatch, tag):
    home, rows, manifest = review(tag)
    before = adaptive.status(home)
    assert first_turn.record(home, rows, manifest) == []
    assert _choice(monkeypatch, "next")
    status = adaptive.status(home)
    assert status["matched_pairs"] == before["matched_pairs"] == 1
    assert status["first_turn"]["pairs"] == 0
    assert status["workflows"] == before["workflows"]
    bill = status["sample_status"]
    if tag == "reverse":
        assert (bill["delta"], bill["cold_delta"], bill["agent_delta"]) == (-20759, -3863, -3247)
        assert bill["parent_cold_delta"] == -616 and bill["repeated"] == 0
    else:
        assert (bill["delta"], bill["cold_delta"], bill["agent_delta"]) == (-13740, -13740, -18939)
        assert bill["parent_cold_delta"] == 5199 and bill["repeated"] == 3
    assert first_turn.record(home, rows, manifest) == []
    assert adaptive.status(home)["sample_status"] == bill
    with adaptive.connect(home) as db:
        assert not first_turn.sample_advice(db, project.parent, time.time())
        assert not first_turn.sample_advice(db, project, time.time() + adaptive.WINDOW)


def test_replay_order_cannot_restore_an_old_loss(project, review, monkeypatch):
    home, rows, manifest = review("reverse")
    newer = review("bounded", 2)
    first_turn.record(*newer)
    first_turn.record(home, rows, manifest)
    assert not _choice(monkeypatch, "next")
    assert adaptive.status(home)["matched_pairs"] == 2


@pytest.mark.parametrize("distinct", (False, True))
def test_a_repeated_operation_with_different_arguments_is_not_duplicate(
    review, monkeypatch, distinct
):
    def limit_child(row):
        t = row["meter"]["turns"][0]
        row["meter"]["agent_noncached"] -= t["agent_noncached"] - 100
        t["agent_noncached"] = 100
        t["agent_usage"] = dict(input_tokens=90, cached_input_tokens=0, output_tokens=10)

    home, rows, manifest = review("challenge", change=limit_child, distinct=distinct)
    first_turn.record(home, rows, manifest)
    assert _choice(monkeypatch, "later") is not distinct
    assert adaptive.status(home)["sample_status"]["repeated"] == (0 if distinct else 3)


def test_cache_reversal_does_not_disable_detail(review, monkeypatch):
    # Keep the full bill the same, changing only which turn bore the extra
    # noncached input. Remove the benefit of native's larger first cache hit.
    def shift(row):
        for t, amount in zip(row["meter"]["turns"], (-5000, 5000), strict=True):
            t["usage"]["input_tokens"] += amount
            t["noncached"] += amount
            t["uncached_input"] += amount

    home, rows, manifest = review("reverse", change=shift)
    first_turn.record(home, rows, manifest)
    assert not _choice(monkeypatch, "later")
    assert adaptive.status(home)["sample_status"]["reason"] == "cache_reversal"


def test_inconsistent_breakdown_never_enables_compaction(review, monkeypatch):
    home, rows, manifest = review("reverse")
    for mutate in (
        lambda r: r["meter"].update(agent_noncached=0),
        lambda r: r["meter"]["turns"][0].update(agent_noncached=0),
        lambda r: r["meter"]["turns"][0].pop("agent_usage"),
        lambda r: r["meter"]["turns"][0].update(workbench_calls=0),
        lambda r: r["meter"]["turns"][0].update(atr_mcp=1),
        lambda r: r["meter"]["turns"][0].update(agent_turns=0),
        lambda r: r["meter"]["turns"][0].update(first_request_cached=True),
        lambda r: r["meter"]["turns"][0].update(agent_noncached=True),
        lambda r: r["local_operations"][0].update(turn=2),
        lambda r: r["meter"]["turns"][0].update(first_request_input=10**6),
    ):
        bad = deepcopy(rows)
        mutate(bad["auto"][0])
        first_turn.record(home, bad, manifest)
        assert not _choice(monkeypatch, "missing")
    first_turn.record(home, rows, manifest)
    assert _choice(monkeypatch, "revalidated")


def test_child_cost_cannot_change_an_unrelated_receipt(project, trial):
    for i in (1, 2):
        home, rows, manifest, _ = trial(i)
        for arm, n in (("off", 0), ("auto", 81)):
            meter = rows[arm][0]["meter"]
            meter.update(agent_noncached=n)
            for t, amount in zip(meter["turns"], (n, 0), strict=True):
                t.update(
                    agent_turns=int(bool(amount)),
                    agent_noncached=amount,
                    agent_usage=dict(input_tokens=amount, cached_input_tokens=0, output_tokens=0),
                )
        first_turn.record(home, rows, manifest)
    response = json.loads(run(project, "later", "costs", "-o", "delivery.csv").stdout)
    assert "first_choice" not in response
    assert response["verified_rows"] == response["readback_rows"] == 4
