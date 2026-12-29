"""Exercise the desktop SQL consumer and its independent frozen-product review."""

from __future__ import annotations

import csv
import json
import os
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

import pytest
from test_workflow_credit import repo as project

from atr import adaptive, workbench

repo = project
ARGS = ["split", "invoice_lines", "batch", "part", "net", "1", "due"]
PREFIX = "WITH RECURSIVE invoice_lines AS (SELECT * FROM entries)"


def _bill(query: str) -> list[tuple]:
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(
            "CREATE TABLE entries(batch,part,net);"
            "INSERT INTO entries VALUES(1,'alpha',10),(1,'beta',5);"
            "CREATE VIEW invoice_lines AS SELECT * FROM entries;"
        )
        return db.execute(query, (2,)).fetchall()


def test_successful_split_exposes_usable_statement_to_local_reviewer(repo, monkeypatch, capsys):
    monkeypatch.chdir(repo)
    monkeypatch.setenv("CODEX_HOME", str(repo.parent / "client"))
    monkeypatch.setenv("CODEX_THREAD_ID", "adoption")
    monkeypatch.setattr(sys, "argv", ["workbench", *ARGS, "--after-cte"])
    end = adaptive.workbench_end
    reviewed = []

    def receive(args, ok):
        if ok and getattr(args, "_split_query", None):
            reviewed.append(_bill(PREFIX + args._split_query))
        end(args, ok)

    monkeypatch.setattr(adaptive, "workbench_end", receive)
    assert workbench.main() == 0
    delivered = _bill(PREFIX + capsys.readouterr().out)
    assert delivered == [(1, "alpha", 10, 9), (1, "beta", 5, 4)]
    assert reviewed == [delivered]


def _generate(repo: Path, thread: str, *options: str) -> str:
    cmd = [sys.executable, "-I", "-B", "-m", "atr.workbench", *ARGS, *options]
    result = subprocess.run(
        cmd,
        cwd=repo,
        env=dict(os.environ, CODEX_HOME=str(repo.parent / "client"), CODEX_THREAD_ID=thread),
        capture_output=True,
        check=True,
        timeout=10,
    )
    return result.stdout.decode("utf-8")


def test_frozen_adoption_distinguishes_retries_rewrites_and_missing_evidence(repo):
    standalone = _generate(repo, "one")
    repeated = _generate(repo, "one")
    fragment = _generate(repo, "one", "--after-cte", "--nulls-last")
    built = PREFIX + fragment
    embedded = "SELECT * FROM (" + standalone + ");"
    ready = [(1, "alpha", 10, 9), (1, "beta", 5, 4)]
    assert all(_bill(q) == ready for q in (standalone, repeated, built, embedded))
    from atr import adoption

    with adaptive.connect(repo.parent / "control") as db:
        db.execute("PRAGMA query_only=ON")
        thread = adaptive.key("one")
        files = [built.encode(), embedded.encode()]
        now = time.time()
        assert adoption.assess(db, thread, files, now) == dict(
            state="adopted", generated=3, distinct=2, matched=2
        )
        assert adoption.assess(db, thread, files[:1], now)["state"] == "partial"
        assert adoption.assess(db, adaptive.key("two"), files, now)["state"] == "unknown"
        assert adoption.assess(db, thread, files, now + adaptive.WINDOW + 1)["state"] == "unknown"
        assert adoption.assess(db, thread, [], now)["state"] == "unknown"
        assert adoption.assess(db, thread, [b"\xff"], now)["state"] == "unknown"
        assert adoption.assess(db, thread, [b"SELECT 1"], now)["state"] == "unmatched"


def test_fake_copy_or_changed_math_never_counts_as_adoption(repo):
    full = _generate(repo, "copy")
    changed = full.replace("q+(pos<=extra)", "q-(pos<=extra)")
    assert _bill(changed) != _bill(full)
    from atr import adoption

    with adaptive.connect(repo.parent / "control") as db:
        thread = adaptive.key("copy")
        cases = [
            changed,
            "SELECT 1 /*" + full + "*/",
            "SELECT '" + full.replace("'", "''") + "'",
            "WITH unused AS (" + full + ") SELECT 1",
            "SELECT * FROM (" + full + ") WHERE 0",
            "SELECT 0; " + full,
            "-- " + " ".join(full.splitlines()),
        ]
        for text in cases:
            result = adoption.assess(db, thread, [text.encode()], time.time())
            assert result["matched"] == 0
        reformatted = "\ufeff/* intro */ \n" + " ".join(full.split()) + "; -- done"
        assert _bill(reformatted) == _bill(full)
        assert (
            adoption.assess(db, thread, [reformatted.encode()], time.time())["state"] == "adopted"
        )


def test_missing_receipt_table_or_corrupt_optional_store_keeps_grade_unknown(repo):
    from atr import adoption

    home = repo.parent / "control"
    with adaptive.connect(home) as db:
        assert adoption.assess(db, "old", [b"SELECT 1"], time.time())["state"] == "unknown"
        db.execute("CREATE TABLE split_bodies(unrelated INTEGER)")
    generated = _generate(repo, "broken-store")
    assert _bill(generated) == [(1, "alpha", 10, 9), (1, "beta", 5, 4)]
    with adaptive.connect(home) as db:
        thread = adaptive.key("broken-store")
        operation = db.execute(
            "SELECT outcome,closed FROM runs WHERE thread=?", (thread,)
        ).fetchone()
        assert tuple(operation) == ("computed", 1)
        assert adoption.assess(db, thread, [generated.encode()], time.time())["state"] == "unknown"


@pytest.mark.parametrize("issue", ["running", "unbound", "missing", "stale"])
def test_partial_or_unbound_history_never_earns_adoption(repo, issue):
    from atr import adoption

    q = _generate(repo, "partial")
    _generate(repo, "partial")
    thread = adaptive.key("partial")
    with adaptive.connect(repo.parent / "control") as db:
        now = time.time()
        assert adoption.assess(db, thread, [q.encode()], now)["state"] == "adopted"
        turn = db.execute("SELECT turn FROM runs WHERE thread=? LIMIT 1", (thread,)).fetchone()[0]
        if issue == "running":
            db.execute("UPDATE runs SET closed=0,outcome='running' WHERE turn=?", (turn,))
        elif issue == "unbound":
            db.execute("UPDATE runs SET expected='concurrent' WHERE turn=?", (turn,))
        elif issue == "missing":
            db.execute("DELETE FROM split_bodies WHERE turn=?", (turn,))
        else:
            db.execute("UPDATE runs SET started=? WHERE turn=?", (now - adaptive.WINDOW - 1, turn))
        assert adoption.assess(db, thread, [q.encode()], now)["state"] == "unknown"
        adaptive._maintain(db, now + adaptive.WINDOW + 10)
        assert not db.execute("SELECT 1 FROM split_bodies WHERE thread=?", (thread,)).fetchone()


@pytest.fixture
def outputs(repo, monkeypatch):
    from test_delivery_study import UNBALANCED
    from test_paired_inference import _panel

    (repo / "cases.csv").write_bytes(UNBALANCED)
    (repo / "metrics.csv").write_bytes(_panel())
    monkeypatch.chdir(repo)
    monkeypatch.setenv("CODEX_HOME", str(repo.parent / "client"))

    def produce(thread, kind, name=None, *, in_process=False):
        monkeypatch.setenv("CODEX_THREAD_ID", thread)
        args = (
            ["panel", "metrics.csv", "old", "new", "sum", "energy", "wait_ms"]
            if kind == "json"
            else ["delivery", "cases.csv", "old", "active", "costs", "blue", "red"]
        )
        if name:
            args.extend(["-o", name])
        if in_process:
            monkeypatch.setattr(sys, "argv", ["workbench", *args])
            assert workbench.main() == 0
        else:
            subprocess.run(
                [sys.executable, "-I", "-B", "-m", "atr.workbench", *args],
                capture_output=True,
                check=True,
                timeout=10,
            )
        return (repo / name).read_bytes() if name else None

    return produce


def test_actual_csv_and_json_reach_receipt_consumer(outputs, monkeypatch):
    received = {}
    original_end = adaptive.workbench_end

    def receive(args, ok):
        if ok and getattr(args, "_output_bytes", None):
            received[args.o] = args._output_bytes
        original_end(args, ok)

    monkeypatch.setattr(adaptive, "workbench_end", receive)
    study = outputs("study", "csv", "report.csv", in_process=True)
    report = outputs("study", "json", "report.json", in_process=True)
    rows = list(csv.reader(study.decode().splitlines()))
    assert len(rows) == 5
    assert json.loads(report)["east_energy"]["tasks"]["case0"] == [20, 17]
    assert received == {"report.csv": study, "report.json": report}


def test_exact_frozen_outputs_reject_alteration_replacement_or_loss(repo, outputs):
    from atr import adoption

    outputs("study", "csv")
    study = outputs("study", "csv", "report.csv")
    report = outputs("study", "json", "report.json")
    outputs("preview", "json")
    files = {"report.csv": study, "report.json": report}
    with adaptive.connect(repo.parent / "control") as db:
        db.execute("PRAGMA query_only=ON")
        now = time.time()
        thread = adaptive.key("study")
        assert adoption.assess_outputs(db, thread, files, now) == dict(
            state="adopted", generated=2, distinct=2, matched=2
        )
        for changed in (
            {"report.csv": study},
            {**files, "manual.csv": b"sample,total\n1,10\n"},
            {"report.csv": study, "other.json": report},
            {"report.csv": study, "report.json": report + b" "},
            {"report.csv": study.replace(b"blue", b"teal"), "report.json": report},
        ):
            assert adoption.assess_outputs(db, thread, changed, now)["state"] == "partial"
        assert adoption.assess_outputs(db, thread, {}, now)["state"] == "unmatched"
        assert (
            adoption.assess_outputs(db, thread, files, now + adaptive.WINDOW + 1)["state"]
            == "unknown"
        )
        for other in ("preview", "historical"):
            assert (
                adoption.assess_outputs(db, adaptive.key(other), files, now)["state"] == "unknown"
            )


def test_missing_file_evidence_never_reduces_the_expected_set(repo, outputs):
    from atr import adoption

    study = outputs("two", "csv", "approved.csv")
    outputs("two", "json", "approved.json")
    with adaptive.connect(repo.parent / "control") as db:
        now = time.time()
        thread = adaptive.key("two")
        only_first = {"approved.csv": study}
        assert adoption.assess_outputs(db, thread, only_first, now)["state"] == "partial"
        db.execute(
            "DELETE FROM workbench_outputs WHERE thread=? AND turn="
            "(SELECT turn FROM runs WHERE thread=? ORDER BY started DESC LIMIT 1)",
            (thread, thread),
        )
        assert adoption.assess_outputs(db, thread, only_first, now)["state"] == "unknown"
        adaptive._maintain(db, now + adaptive.WINDOW + 1)
        assert not db.execute(
            "SELECT 1 FROM workbench_outputs WHERE thread=?", (thread,)
        ).fetchone()


def test_broken_optional_output_store_does_not_discard_the_paid_run(repo, outputs):
    from atr import adoption

    home = repo.parent / "control"
    with adaptive.connect(home) as db:
        db.execute("CREATE TABLE workbench_outputs(unrelated INTEGER)")
    study = outputs("broken", "csv", "study.csv")
    assert len(list(csv.reader(study.decode().splitlines()))) == 5
    with adaptive.connect(home) as db:
        thread = adaptive.key("broken")
        row = db.execute("SELECT outcome,closed FROM runs WHERE thread=?", (thread,)).fetchone()
        assert tuple(row) == ("computed", 1)
        mark = adoption.assess_outputs(db, thread, {"study.csv": study}, time.time())
        assert mark["state"] == "unknown"
