"""35 independent host-scope, revocation, rejection and recovery cases."""

import csv
from concurrent.futures import ThreadPoolExecutor

import pytest

from atr.desk import Desk
from atr.errors import ATRError


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "workspace"
    root.mkdir()
    (root / "scores.csv").write_text("group,score\nA,10\nB,30\nA,5\n")
    (root / "app.log").write_text("ERROR invalid dataset\n")
    (root / "private.log").write_text("ERROR only-for-owner\n")
    (root / "report.csv").write_text("original,owner\nprivate,yes\n")
    return root


def desk(path, **changes):
    options = {"read_paths": ["scores.csv", "app.log"], "task_id": "study"}
    options.update(changes)
    return Desk(path.parent / "host", path, **options)


def execute(consumer, steps, key="summarize", source="source_1"):
    return consumer.execute("workflow", {"input": source, "steps": steps}, business_key=key)


TOTAL = {"op": "aggregate", "group_by": ["group"], "metrics": ["sum:score"]}
EXPORT = {"op": "export", "format": "csv", "path": "grouped.csv"}


@pytest.mark.parametrize("method", ["bind", "inspect", "ask", "diagnose", "workflow", "present"])
def test_guard_denies_access_after_success(project, method):
    active = True
    consumer = desk(project, guard=lambda: active)
    original = execute(consumer, [TOTAL])
    assert original["rows"] == [
        {"group": "A", "sum:score": "15"},
        {"group": "B", "sum:score": "30"},
    ]
    active = False
    action = {
        "bind": consumer.bind,
        "inspect": lambda: consumer.inspect("source_2"),
        "ask": lambda: consumer.ask("分析日志错误", business_key="log"),
        "diagnose": lambda: consumer.execute(
            "log.analyze", {"paths": ["source_2"]}, business_key="dev"
        ),
        "workflow": lambda: execute(consumer, [TOTAL]),
        "present": lambda: consumer.presentation("explain results", original),
    }[method]
    try:
        denied = action()
    except ATRError as error:
        assert error.code == "permission_denied"
    else:
        assert isinstance(denied, dict) and denied.get("status") == "failed", denied
        assert not ({"rows", "output", "evidence", "sources"} & set(denied))


def test_recheck_right_before_returning_evidence(project):
    # Permit a read but expire the grant before the result can leave the host.
    guard = iter([True, False])
    consumer = desk(project, guard=lambda: next(guard, False))
    try:
        result = consumer.execute("log.analyze", {"paths": ["source_2"]}, business_key="diagnose")
    except ATRError as error:
        assert error.code == "permission_denied"
    else:
        assert result["status"] == "failed" and "output" not in result


@pytest.mark.parametrize(
    "alias",
    [
        "private.log",
        "./private.log",
        "../private.log",
        "source_3",
        "app.log",
        "source_1/../../private.log",
    ],
)
def test_devtool_selects_by_capability_not_file_name(project, alias):
    consumer = desk(project)
    result = consumer.execute("context.retrieve", {"paths": [alias]}, business_key="page")
    assert result["status"] == "failed" and result["error"] == "permission_denied"
    assert "only-for-owner" not in str(result)


@pytest.mark.parametrize("change", ["task", "rights", "version", "source"])
def test_recheck_cached_result_on_reopen(project, change):
    first = execute(desk(project), [TOTAL])
    options = {
        "task": {"task_id": "other"},
        "rights": {"read_paths": ["app.log"]},
        "version": {"auth_version": "2"},
        "source": {},
    }[change]
    if change == "source":
        (project / "scores.csv").write_text("group,score\nB,4\n")
    result = desk(project, **options).inspect(first["result_ref"])
    assert result["status"] == "failed" and "rows" not in result


@pytest.mark.parametrize(
    "target,create,modify",
    [
        ("grouped.csv", [], []),
        ("grouped.csv", [], ["grouped.csv"]),
        ("report.csv", ["report.csv"], []),
        ("report.csv", [], ["report.csv"]),
        ("scores.csv", ["scores.csv"], ["scores.csv"]),
    ],
)
def test_reject_amplified_writes(project, target, create, modify):
    consumer = desk(project, write_paths=create, modify_paths=modify)
    result = execute(consumer, [TOTAL, {**EXPORT, "path": target}])
    assert result["status"] == "failed"
    assert (project / "scores.csv").read_text() == "group,score\nA,10\nB,30\nA,5\n"
    assert (project / "report.csv").read_text() == "original,owner\nprivate,yes\n"
    assert not (project / "grouped.csv").exists()


@pytest.mark.parametrize(
    "bad_step",
    [
        {"op": "shell", "command": "echo unsafe"},
        {"op": "filter", "cmp": "eval", "field": "score", "value": "unknown"},
        {"op": "select", "fields": ["does_not_exist"]},
        {"op": "export", "path": "../outside.csv", "format": "csv"},
        {"op": "count", "from": "unapproved_rows"},
    ],
)
def test_invalid_step_cannot_publish_staged_export(project, bad_step):
    consumer = desk(project, write_paths=["grouped.csv"])
    outcome = execute(consumer, [TOTAL, EXPORT, bad_step])
    assert outcome["status"] == "failed"
    assert not (project / "grouped.csv").exists() and not (project.parent / "outside.csv").exists()


@pytest.mark.parametrize(
    "record",
    [
        {"status": "failed", "rows": [{"x": "1"}]},
        {"status": "succeeded", "truncated": True, "rows": [{"x": "1"}]},
        {"status": "succeeded", "output": {"truncated": True, "evidence": "hidden"}},
        {"status": "succeeded", "rows": [{"x": "X" * 8200}]},
    ],
)
def test_cannot_forward_bad_evidence_to_model(project, record):
    with pytest.raises(ValueError):
        desk(project).presentation("summarize", record)


def test_parallel_retries_commit_one_grouped_table(project):
    def retry(_):
        return execute(desk(project, write_paths=["grouped.csv"]), [TOTAL, EXPORT])

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.map(retry, range(2))
    assert first["status"] == second["status"] == "succeeded"
    assert first["run_id"] == second["run_id"]
    with (project / "grouped.csv").open(newline="") as handle:
        assert list(csv.reader(handle)) == [["group", "sum:score"], ["A", "15"], ["B", "30"]]


def test_conflicting_retry_does_not_change_user_data(project):
    consumer = desk(project, write_paths=["grouped.csv"], modify_paths=["grouped.csv"])
    first = execute(consumer, [TOTAL, EXPORT])
    assert first["status"] == "succeeded"
    other = execute(consumer, [{"op": "select", "fields": ["score"]}, EXPORT])
    assert other["error"] == "operation_conflict"
    assert (project / "grouped.csv").read_text() == "group,sum:score\nA,15\nB,30\n"


def test_stale_user_edit_is_not_overwritten(project):
    consumer = desk(project, write_paths=["grouped.csv"], modify_paths=["grouped.csv"])
    assert execute(consumer, [TOTAL, EXPORT])["status"] == "succeeded"
    (project / "grouped.csv").write_text("version,flag\nmanual,keep\n")
    rejected = execute(consumer, [TOTAL, EXPORT])
    assert rejected["error"] == "output_changed"
    assert (project / "grouped.csv").read_text() == "version,flag\nmanual,keep\n"


def test_cached_inspection_preserves_secret_redaction(project):
    (project / "scores.csv").write_text("group,password\nA,private-code\nB,another-secret\n")
    consumer = desk(project)
    preview = execute(consumer, [{"op": "select", "fields": ["group", "password"]}])
    assert preview["rows"][0] == {"group": "A", "password": "[REDACTED]"}
    page = consumer.inspect(preview["result_ref"], offset=1, limit=1)
    assert page["rows"] == [{"group": "B", "password": "[REDACTED]"}]
