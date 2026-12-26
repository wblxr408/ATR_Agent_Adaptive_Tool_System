import os
from pathlib import Path

import pytest

from atr.errors import ATRError
from atr.native import NativeSession

PLAN = {
    "task_revision": 4, "next_node": "slides",
    "completed": {"figure": "verified-figure"},
    "versions": {"research.figure": "v1"},
}


def test_temporary_work_reports_no_checkpoint_operations(tmp_path: Path) -> None:
    with NativeSession(tmp_path / "control") as session:
        runtime = session.runtime
        calls = []
        runtime.store.db.set_trace_callback(calls.append)
        task = runtime.recovery(session.context)
        assert task.read() is None
        assert task.save(PLAN, event="milestone", expected_revision=0) is None
        assert task.finish(expected_revision=0) is False
        assert not calls


def test_resumable_state_updates_once_and_survives_reopening(tmp_path: Path) -> None:
    home = tmp_path / "control"
    with NativeSession(home) as session:
        runtime = session.runtime
        context = runtime.control.issue_task()
        task = runtime.recovery(context, resumable=True)
        assert task.read() is None
        assert task.save(PLAN, event="milestone", expected_revision=0)["revision"] == 1
        assert task.save({**PLAN, "next_node": "verify"}, event="waiting", expected_revision=1)["revision"] == 2
        with pytest.raises(ATRError, match="revision"):
            task.save(PLAN, event="handoff", expected_revision=1)

    with NativeSession(home) as session:
        task = session.runtime.recovery(context, resumable=True)
        assert task.read()["state"]["next_node"] == "verify"
        assert task.read()["revision"] == 2
        assert session.runtime.recovery(session.context, resumable=True).read() is None
        assert task.finish(expected_revision=2)
        assert task.read() is None


def test_previous_artifact_survives_collection_while_a_reader_uses_it(tmp_path: Path) -> None:
    with NativeSession(tmp_path / "control") as session:
        rt = session.runtime
        result = session.run("native.csv", {"operation": "parse", "text": "x\n1\n"},
                             "figure", version="v1")
        assert result["status"] == "succeeded"
        ref = rt.store.one("SELECT ref FROM artifacts WHERE run_id=?", (result["run_id"],))["ref"]
        artifact = rt.store.object_path(ref)
        os.utime(artifact, (0, 0))
        rt.store.db.execute("UPDATE artifacts SET created=0 WHERE run_id=?", (result["run_id"],))
        task = rt.recovery(session.context, resumable=True)
        task.save({**PLAN, "artifacts": [ref]}, event="milestone", expected_revision=0)
        with task.borrow() as old:
            assert old and old["state"]["artifacts"] == [ref]
            task.save(PLAN, event="waiting", expected_revision=1)
            rt.lifecycle._retention()
            assert artifact.read_bytes()
            assert rt.store.one("SELECT ref FROM artifacts WHERE ref=?", (ref,))
        rt.lifecycle._retention()
        rt.lifecycle.collect_garbage()
        with pytest.raises(ATRError, match="no longer available"):
            rt.store.get(ref)


def test_rolling_checkpoint_stays_bounded_after_repeated_updates(tmp_path: Path) -> None:
    with NativeSession(tmp_path / "control") as session:
        rt = session.runtime
        task = rt.recovery(session.context, resumable=True)
        samples = []
        for revision in range(2400):
            task.save({**PLAN, "task_revision": revision + 4},
                      event="milestone", expected_revision=revision)
            if revision in (1199, 2399):
                samples.append(task.physical_bytes())
        latest = task.read()
        assert latest and latest["revision"] == 2400
        assert rt.store.one("SELECT count(*) AS heads FROM checkpoint_heads WHERE payload IS NOT NULL")["heads"] == 1
        assert max(samples) <= rt.settings.checkpoint_budget_bytes
        assert samples[1] <= samples[0] + 64 * 1024
        print(f"rolling checkpoint SQLite/WAL/SHM bytes: {samples}")
