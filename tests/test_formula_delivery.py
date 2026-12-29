"""Desktop consumers request a new, fully populated CSV or keep the normal preview."""

import csv
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from test_formula_native import table

from atr import adaptive, formula_flow, workbench
from atr.client_install import install_codex


@pytest.fixture
def project(tmp_path, monkeypatch):
    root = tmp_path / "project"
    root.mkdir()
    monkeypatch.chdir(root)
    install_codex(tmp_path / "control", tmp_path / "client")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "client"))
    monkeypatch.delenv("ATR_NATIVE_MODE", raising=False)
    return root


def request(project, thread, *args):
    return subprocess.run(
        [sys.executable, "-I", "-B", "-m", "atr.workbench", "infer", *args],
        cwd=project,
        env=dict(os.environ, CODEX_THREAD_ID=thread),
        capture_output=True,
        timeout=10,
    )


def learned(project):
    return adaptive.status(project.parent / "control")["formula"].get("samples", 0)


@pytest.mark.parametrize("ext", ["csv", "tsv"])
def test_preserves_known_values_column_and_row_order_and_returns_only_summary(project, ext):
    source = project / f"prices.{ext}"
    table(source, swap=True)
    sep = "," if ext == "csv" else "\t"
    raw = source.read_bytes() + f"-0{sep}11{sep}11\n{sep}10{sep}120\n".encode()
    source.write_bytes(raw)
    preview = request(project, "preview", source.name, "net")
    assert json.loads(preview.stdout)["output"] == {"13": -41, "14": 83, "16": 110}
    result = request(project, "export", source.name, "net", "-o", "filled.csv")
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["basis"] == "synthesized" and payload["inferred"] is True
    assert payload["known"] == 13 and payload["filled"] == 3
    assert payload["rows"] == payload["readback_rows"] == 16
    assert "output" not in payload and payload["formula"] == json.loads(preview.stdout)["formula"]
    assert payload["columns"] == ["credit", "gross"] and payload["target"] == "net"
    assert source.read_bytes() == raw
    expected = list(csv.reader(raw.decode().splitlines(), delimiter=sep))
    expected[13][0], expected[14][0], expected[16][0] = "-41", "83", "110"
    with (project / "filled.csv").open(encoding="utf8", newline="") as stream:
        assert list(csv.reader(stream)) == expected
    assert learned(project) == 1


def test_user_must_request_transfer_to_renamed_columns(project):
    for i in (1, 2):
        table(project / "a.csv", offset=100 * i)
        assert request(project, str(i), "a.csv", "net").returncode == 0
    path = project / "new.tsv"
    table(path, offset=300, size=4, swap=True)
    path.write_bytes(
        path.read_bytes()
        .replace(b"net", b"result")
        .replace(b"gross", b"signal")
        .replace(b"credit", b"dark")
    )
    assert request(project, "ordinary", path.name, "result", "-o", "filled.csv").returncode != 0
    report = request(project, "reuse", path.name, "result", "--reuse", "-o", "filled.csv")
    assert report.returncode == 0, report.stderr
    assert json.loads(report.stdout)["basis"] == "remapped"
    with (project / "filled.csv").open(encoding="utf8", newline="") as stream:
        assert list(csv.reader(stream))[-2:] == [["-41", "54", "13"], ["83", "7", "90"]]
    assert learned(project) == 2


def test_repeat_delivery_rechecks_rows_without_search_or_new_vote(project):
    source = project / "bill.csv"
    table(source)
    first = request(project, "one", "bill.csv", "net")
    assert json.loads(first.stdout)["output"]["13"] == -41
    source.write_bytes(source.read_bytes().replace(b"13,54,", b"14,54,"))
    second = request(project, "one", "bill.csv", "net", "-o", "sent.csv")
    receipt = json.loads(second.stdout)
    with (project / "sent.csv").open(newline="") as f:
        assert list(csv.reader(f))[-2][-1] == "-40"
    assert receipt.get("rechecked_examples") is True
    assert learned(project) == 1
    table(source, offset=200)
    new = request(project, "next", "bill.csv", "net", "-o", "changed.csv")
    assert not json.loads(new.stdout).get("rechecked_examples")
    assert learned(project) == 2


def test_refuses_replacement_escape_and_disabled_mode_without_learning(project, monkeypatch):
    table(project / "a.csv")
    (project / "taken.csv").write_bytes(b"previous value")
    for i, name in enumerate(["taken.csv", "../away.csv", "bad.tsv", "a.csv"]):
        assert request(project, f"blocked-{i}", "a.csv", "net", "-o", name).returncode != 0
    assert (project / "taken.csv").read_bytes() == b"previous value"
    assert not (project.parent / "away.csv").exists()
    monkeypatch.setenv("ATR_NATIVE_MODE", "off")
    assert request(project, "disabled", "a.csv", "net", "-o", "empty.csv").returncode != 0
    assert not (project / "empty.csv").exists()
    assert learned(project) == 0


def test_preview_rechecks_the_source_inside_the_write_transaction(project, monkeypatch, capsys):
    table(project / "a.csv")
    monkeypatch.setenv("CODEX_THREAD_ID", "preview")
    monkeypatch.setattr(adaptive, "_home", lambda: project.parent / "control")
    monkeypatch.setattr(sys, "argv", ["workbench", "infer", "a.csv", "net"])
    real_commit = formula_flow.Trial.commit

    def changed(*args, **kwargs):
        table(project / "a.csv", offset=200)
        return real_commit(*args, **kwargs)

    monkeypatch.setattr(formula_flow.Trial, "commit", changed)
    assert workbench.main() != 0
    assert capsys.readouterr().out == ""
    assert learned(project) == 0


@pytest.mark.parametrize(
    "problem", ["source", "database", "receipt", "readback", "changed_during_write"]
)
def test_rejected_publication_never_supplies_a_positive_sample(
    project, monkeypatch, capsys, problem
):
    table(project / "a.csv")
    monkeypatch.setenv("CODEX_THREAD_ID", "local")
    monkeypatch.setattr(adaptive, "_home", lambda: project.parent / "control")
    monkeypatch.setattr(sys, "argv", ["workbench", "infer", "a.csv", "net", "-o", "filled.csv"])
    real_eval = formula_flow.evaluate
    real_connect = adaptive.connect
    real_open = Path.open
    if problem == "source":

        def changed(*args, **kwargs):
            trial = real_eval(*args, **kwargs)
            table(project / "a.csv", offset=200)
            return trial

        monkeypatch.setattr(formula_flow, "evaluate", changed)
    elif problem in ("database", "receipt"):

        def locked(*args, **kwargs):
            raise sqlite3.OperationalError("database locked")

        if problem == "database":
            monkeypatch.setattr(formula_flow.Trial, "commit", locked)
        else:
            monkeypatch.setattr(adaptive, "connect", locked)
    else:

        def damaged(path, *args, **kwargs):
            stream = real_open(path, *args, **kwargs)
            if path.name == "filled.csv" and problem == "readback":
                stream.read = lambda *_: b"wrong,contents\n"
            if path.name == "filled.csv" and problem == "changed_during_write":
                table(project / "a.csv", offset=300)
            return stream

        monkeypatch.setattr(Path, "open", damaged)
    assert workbench.main() != 0
    assert capsys.readouterr().out == ""
    monkeypatch.setattr(adaptive, "connect", real_connect)
    assert learned(project) == 0
    if problem not in ("readback", "changed_during_write"):
        assert not (project / "filled.csv").exists()
