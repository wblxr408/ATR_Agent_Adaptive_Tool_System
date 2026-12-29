"""Exercise combinations through installed, isolated workbench consumers."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from test_workflow_credit import repo as workbench_repo
from test_workflow_credit import review, run

from atr import adaptive

project = workbench_repo


def _ok(project: Path, thread: str, step: str, *extra: str, **kw: str) -> None:
    output = run(project, thread, step, *extra, **kw)
    assert output.returncode == 0, output.stderr
    assert json.loads(output.stdout)["table"][1][1] == "b"


def _regression(project: Path, thread: str = "pair") -> None:
    _ok(project, thread, "costs")
    _ok(project, thread, "holm")
    assert review(project, thread, paid=35, ok=False)["reviewed"] == 1


def _direct(project: Path, thread: str, step: str) -> None:
    result = run(project, thread, step)
    assert result.returncode != 0 and b"direct" in result.stderr and not result.stdout


def test_an_immediate_retry_cannot_bypass_a_delivery_veto(project: Path) -> None:
    _regression(project)
    _ok(project, "next", "costs")
    _direct(project, "next", "holm")
    _direct(project, "next", "holm")
    _direct(project, "next", "holm")
    _ok(project, "next", "holm", "--alpha", "0.01")
    _ok(project, "other", "holm")


def test_repetition_cannot_poison_the_standalone_operation(project: Path) -> None:
    _ok(project, "twice", "costs")
    _ok(project, "twice", "costs")
    result = review(project, "twice", paid=50, ok=False)
    _ok(project, "fresh", "costs")
    if result["reviewed"]:
        assert result["workflows"][0]["operations"] == ["delivery.costs", "delivery.costs"]
        _direct(project, "fresh", "costs")


def test_two_directories_cannot_be_credited_to_one_operation(project: Path) -> None:
    _ok(project, "mixed", "costs")
    _ok(project, "mixed", "costs", folder="case-dddddddd")
    assert review(project, "mixed", paid=10)["reviewed"] == 0
    assert adaptive.status(project.parent / "control")["matched_pairs"] == 0


def _elapse_lease(project: Path, thread: str) -> None:
    # Isolated processes use the system clock. Age only this fixture's real command receipts.
    with adaptive.connect(project.parent / "control", create=False) as db:
        db.execute(
            "UPDATE runs SET started=started-? WHERE thread=?",
            (adaptive.LEASE + 60, adaptive.key(thread)),
        )


def test_widely_separated_calculations_do_not_form_a_delivery(project: Path) -> None:
    _regression(project)
    _ok(project, "slow", "costs")
    _elapse_lease(project, "slow")
    _ok(project, "slow", "holm")
    assert review(project, "slow", paid=30)["reviewed"] == 0
    assert adaptive.status(project.parent / "control")["matched_pairs"] == 1


def test_veto_does_not_leak_to_new_data_or_another_directory(project: Path) -> None:
    _regression(project)
    thread = "retry"
    _ok(project, thread, "costs")
    _direct(project, thread, "holm")
    _ok(project, thread, "holm", folder="case-eeeeeeee")
    path = project / "outputs" / "case-aaaaaaaa" / "history.csv"
    path.write_bytes(path.read_bytes().replace(b"T2,", b"T8,"))
    _ok(project, thread, "holm")
    assert review(project, thread, paid=60, count=4)["reviewed"] == 0


def test_new_calculation_contract_does_not_inherit_a_veto(project: Path) -> None:
    _regression(project)
    _ok(project, "family", "costs")
    result = run(project, "family", "holm", "--common")
    assert result.returncode == 0
    assert [row[4] for row in json.loads(result.stdout)["table"][1:3]] == [1 / 128, 1 / 128]
    _ok(project, "cutoff", "costs")
    _ok(project, "cutoff", "holm", "--strict", "--alpha", "0.1")


def test_sql_query_selection_is_part_of_the_workflow_and_retry_contract(project: Path) -> None:
    _ok(project, "first", "costs")
    cwd = project / "outputs" / "case-aaaaaaaa"
    (cwd / "report.py").write_text(
        'by_team = db.execute("SELECT team, SUM(points) FROM scores GROUP BY team")\n'
        'by_year = db.execute("SELECT year, COUNT(*) FROM scores GROUP BY year")\n'
    )

    def inspect(thread: str, query: str) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(
            [sys.executable, "-I", "-B", "-m", "atr.workbench", "sql", "report.py", "-q", query],
            cwd=cwd,
            env=dict(os.environ, CODEX_HOME=str(project.parent / "client"), CODEX_THREAD_ID=thread),
            capture_output=True,
            timeout=8,
        )

    result = inspect("first", "by_team")
    assert [q["label"] for q in json.loads(result.stdout)["queries"]] == ["by_team"]
    assert review(project, "first", paid=40, ok=False)["reviewed"] == 1
    _ok(project, "again", "costs")
    blocked = inspect("again", "by_team")
    assert blocked.returncode != 0 and b"direct" in blocked.stderr and not blocked.stdout
    _ok(project, "new", "costs")
    for thread in ("new", "again"):
        other = inspect(thread, "by_year")
        assert other.returncode == 0, other.stderr
        assert [q["sql"] for q in json.loads(other.stdout)["queries"]] == [
            "SELECT year, COUNT(*) FROM scores GROUP BY year"
        ]


def test_same_pair_or_reused_control_in_another_role_cannot_count_twice(project: Path) -> None:
    _ok(project, "one", "costs")
    _ok(project, "one", "holm")
    assert review(project, "one")["reviewed"] == 1
    assert review(project, "one")["reviewed"] == 0
    # "one-off" was the control in the first pairing. Now it has its own trace.
    _ok(project, "one-off", "costs")
    _ok(project, "one-off", "holm")
    assert review(project, "one-off")["reviewed"] == 0
    assert adaptive.status(project.parent / "control")["matched_pairs"] == 1
    _ok(project, "still-observing", "costs")
    _ok(project, "still-observing", "holm")


@pytest.mark.parametrize("count", [2, 3])
def test_incomplete_trace_cannot_promote_first_operation(project: Path, count: int) -> None:
    _ok(project, "partial", "costs")
    assert review(project, "partial", count=count)["reviewed"] == 0
    _ok(project, "fresh", "costs")


def test_one_shell_lower_bound_keeps_the_complete_three_operation_trace(project: Path) -> None:
    # A compound shell command may expose just one invocation to desktop accounting.
    _ok(project, "three", "costs")
    _ok(project, "three", "holm")
    _ok(project, "three", "holm", "--strict")
    report = review(project, "three", paid=60, ok=False, count=1)
    assert report["reviewed"] == 1
    assert report["workflows"][0]["operations"] == [
        "delivery.costs",
        "delivery.holm",
        "delivery.holm",
    ]
    _ok(project, "future", "costs")
    _ok(project, "future", "holm")
    denied = run(project, "future", "holm", "--strict")
    assert denied.returncode != 0 and b"direct" in denied.stderr and not denied.stdout
    _ok(project, "single", "holm", "--strict")


def test_destination_rename_does_not_change_a_vetoed_computation(project: Path) -> None:
    _ok(project, "save", "costs")
    original = run(project, "save", "holm", "-o", "original.csv")
    assert json.loads(original.stdout)["rows"] == 20
    assert review(project, "save", paid=60, ok=False)["reviewed"] == 1
    _ok(project, "retry", "costs")
    for destination in ("new.csv", "renamed.csv"):
        result = run(project, "retry", "holm", "-o", destination)
        assert result.returncode != 0 and b"direct" in result.stderr and not result.stdout
    _ok(project, "retry", "holm")


def test_real_output_collision_can_be_fixed_by_selecting_a_new_destination(project: Path) -> None:
    result = run(project, "save", "holm", "-o", "existing.csv")
    assert json.loads(result.stdout)["rows"] == 20
    for _ in range(2):
        collision = run(project, "save", "holm", "-o", "existing.csv")
        assert collision.returncode != 0 and not collision.stdout
    result = run(project, "save", "holm", "-o", "another.csv")
    assert json.loads(result.stdout)["rows"] == 20


def test_successful_prefix_cannot_inherit_the_penalty_from_a_failed_one(project: Path) -> None:
    assert run(project, "owner", "costs", "-o", "taken.csv").returncode == 0
    assert run(project, "bad", "costs", "-o", "taken.csv").returncode != 0
    _ok(project, "bad", "holm")
    assert review(project, "bad", paid=240, ok=False)["reviewed"] == 1
    assert run(project, "good", "costs", "-o", "saved.csv").returncode == 0
    _ok(project, "good", "holm")
    assert run(project, "again", "costs", "-o", "taken.csv").returncode != 0
    _direct(project, "again", "holm")
