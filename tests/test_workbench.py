"""Consumer checks for native submissions and desktop requests without hook events."""

import csv
import json
import os
import subprocess
import sys
from pathlib import Path

from test_desktop_scope import submit
from test_paired_inference import SUMMARY, _panel
from test_query_evidence import REQ, pack


def invoke(folder, *args):
    env = os.environ.copy()
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
    return subprocess.run(
        [sys.executable, "-B", "-m", "atr.workbench", *args],
        cwd=folder,
        env=env,
        capture_output=True,
        timeout=8,
    )


def test_unbalanced_multi_arm_cli_writes_and_summarizes_requested_artifact(tmp_path):
    from test_delivery_study import UNBALANCED

    (tmp_path / "cases.csv").write_bytes(UNBALANCED)
    args = ("delivery", "cases.csv", "old", "active", "costs", "blue", "red", "-o", "out.csv")
    result = invoke(tmp_path, *args)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["rows"] == 4
    with (tmp_path / "out.csv").open(encoding="utf-8", newline="") as stream:
        data = list(csv.reader(stream))
    assert len(data) == 5
    blue = next(row for row in data if row[:2] == ["active", "blue"])
    assert blue[2:6] == ["2", "2", "2", "1"]
    assert float(blue[7]) == 0.5
    assert invoke(tmp_path, *args).returncode != 0
    assert invoke(tmp_path, *args[:-1], "../out.csv").returncode != 0


def test_units_are_not_inferred_from_unrelated_headers(tmp_path):
    data = _panel().replace(b"wait_ms", b"time_ms")
    (tmp_path / "times.csv").write_bytes(data)
    wrong = invoke(tmp_path, "panel", "times.csv", "old", "new", "sum", "energy", "ms")
    assert wrong.returncode != 0
    ok = invoke(tmp_path, "panel", "times.csv", "old", "new", "sum", "energy", "time_ms")
    assert json.loads(ok.stdout)["east_time_ms"]["old"] == 160


def test_desktop_results_across_three_requests(tmp_path):
    (tmp_path / "metrics.csv").write_bytes(_panel())
    notes = []
    for mode in ("sum", "maxT", "loo"):
        result = invoke(
            tmp_path,
            "panel",
            "metrics.csv",
            "old",
            "new",
            mode,
            "energy",
            "wait_ms",
            "-o",
            mode + ".json",
        )
        assert result.returncode == 0, result.stderr
        notes.append(json.loads(result.stdout))
    assert notes[0]["east_energy"]["saving"] == 7 / 80
    assert "tasks" not in notes[0]["east_energy"]
    assert json.loads((tmp_path / "sum.json").read_bytes())["east_energy"]["tasks"]["case0"] == [
        20,
        17,
    ]
    assert notes[1]["east_energy"]["adjusted_p"] == 0.75
    assert len(json.loads((tmp_path / "loo.json").read_bytes())["east_energy"]["drops"]) == 4
    assert "drops" not in notes[2]["east_energy"]


def test_no_clobber_or_unrequested_inputs(tmp_path):
    (tmp_path / "metrics.csv").write_bytes(_panel())
    (tmp_path / "paper.json").write_bytes(b"draft")
    args = ("panel", "metrics.csv", "old", "new", "sum", "energy", "wait_ms")
    for target in ["paper.json", "../escape.json", "new.py"]:
        assert invoke(tmp_path, *args, "-o", target).returncode != 0
    assert (tmp_path / "paper.json").read_bytes() == b"draft"
    assert invoke(tmp_path, *args[:-1], "-o", "wrong.json").returncode != 0
    assert {f.name for f in tmp_path.iterdir()} == {"metrics.csv", "paper.json"}


def test_named_inputs_in_subfolder_and_no_ambient_scope(tmp_path):
    root = tmp_path / "project"
    folder = root / "panel 1"
    folder.mkdir(parents=True)
    (folder / "metrics.csv").write_bytes(_panel())
    (root / "metrics.csv").write_bytes(_panel().replace(b"east", b"other"))
    prefix = "只在项目的 \x60panel 1\x60 目录里工作，不联网，不提交或推送。"
    extra = submit(root, tmp_path / "state", prefix + SUMMARY)
    assert extra.startswith("ATR/panel")
    result = json.loads(extra.split("\n", 1)[1])["output"]
    assert result["east_energy"]["saving"] == 7 / 80
    assert "other_energy" not in result
    for p in ("等我确认。", "不许读文件。", "别用 ATR。"):
        assert not submit(root, tmp_path / "state", prefix + p + SUMMARY).startswith("ATR/")
    (folder / "metrics.csv").unlink()
    assert not submit(root, tmp_path / "state", prefix + SUMMARY).startswith("ATR/")
    # An unsupported directory qualifier must not accidentally read the namesake in cwd.
    assert not submit(root, tmp_path / "state", "只在 absent 目录里工作。" + SUMMARY).startswith(
        "ATR/"
    )


def test_sql_static_audit_without_evaluating_target(tmp_path):
    root = tmp_path / "workspace"
    root.mkdir()
    for file, body in pack().items():
        (root / file).write_bytes(body)
    prompt = REQ + "先别改代码，只写 review.json。"
    extra = submit(root, tmp_path / "state", prompt)
    assert extra.startswith("ATR/sql")
    assert json.loads(extra.split("\n", 1)[1])["window"]["unmatched_gross"] == 64
    result = invoke(
        root, "sql", "metrics.py", "fixture.py", "-q", "segments PARAMS 列出漏掉的会话名"
    )
    assert result.returncode == 0
    assert json.loads(result.stdout)["window"]["unmatched_ids"] == ["suite-alpha-new"]
    assert not submit(root, tmp_path / "state", "先别打开源码。" + prompt).startswith("ATR/")


def test_verify_selected_statement_in_memory(tmp_path):
    (tmp_path / "rollup.py").write_text(
        'def report(db,team):\n    by_team = db.execute("SELECT team, SUM(points) AS total FROM scores WHERE team=? GROUP BY team",(team,)).fetchall()\n    return by_team\n'
    )
    (tmp_path / "rows.py").write_text(
        'SCHEMA="CREATE TABLE scores(team TEXT,points INTEGER);"\nPARAMS=("A",)\nSCORES=[("A",4),("A",3),("B",10)]\nraise ValueError\n'
    )
    result = invoke(tmp_path, "sql", "rollup.py", "rows.py", "--check", "by_team")
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["by_team"]["totals"]["total"] == 7
