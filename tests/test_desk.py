import json
import subprocess
import sys
from pathlib import Path


def ask(home: Path, root: Path, *args: str):
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "atr.desk",
            "--home",
            str(home),
            "--workspace",
            str(root),
            "--task",
            "desk",
            *args,
        ],
        text=True,
        capture_output=True,
        encoding="utf8",
    )
    return json.loads(proc.stdout or "{}")


def test_ask_actual_data_and_followup(tmp_path):
    root = tmp_path / "data"
    root.mkdir()
    home = tmp_path / "home"
    source = root / "teams.csv"
    source.write_text("team,score\nA,13.01\nA,2.02\nB,0\n")
    args = ("--read", "teams.csv", "--key", "totals", "按 team 分组汇总 score")
    first = ask(home, root, *args)
    assert first.get("status") == "succeeded", first
    assert first["model_calls"] == 0
    assert first["rows"] == [{"team": "A", "sum:score": "15.03"}, {"team": "B", "sum:score": "0"}]
    assert ask(home, root, *args)["run_id"] == first["run_id"]
    page = ask(home, root, "--read", "teams.csv", "--inspect", first["result_ref"], "--offset", "1")
    assert page["rows"] == first["rows"][1:]
    assert ask(home, root, "--inspect", first["result_ref"])["status"] == "failed"
    source.write_text("team,score\nA,99\n")
    assert (
        ask(home, root, "--read", "teams.csv", "--inspect", first["result_ref"])["status"]
        == "failed"
    )


def test_no_accidental_permissions(tmp_path):
    root = tmp_path / "data"
    root.mkdir()
    home = tmp_path / "home"
    (tmp_path / "private.csv").write_text("a\nsecret\n")
    assert ask(home, root, "--read", "../private.csv", "读取第一行 a")["status"] == "failed"
    for q in ("请解释什么是去重", "19+23"):
        r = ask(home, root, q)
        assert r["decision"] == "DIRECT" and r["model_calls"] == 0


def test_symbol(tmp_path):
    root = tmp_path / "data"
    root.mkdir()
    (root / "example.py").write_text("class Demo:\n    def work(self):\n        return 1\n")
    r = ask(tmp_path / "home", root, "--read", "example.py", "定位函数 Demo.work 的定义")
    assert r["output"]["definitions"][0]["line"] == 2


def test_one_request_real_summary_and_restyle(tmp_path):
    import pytest

    pptx = pytest.importorskip("pptx")
    work = tmp_path / "work"
    work.mkdir()
    (work / "inventory.csv").write_text("area,bytes\nlib,2034\napp,222\nlib,26\n")
    args = (
        "--read",
        "inventory.csv",
        "--report",
        "--title",
        "项目体积",
        "--key",
        "summary",
        "按 area 分组汇总 bytes",
    )
    result = ask(tmp_path / "home", work, *args)
    assert result.get("status") == "succeeded" and result["model_calls"] == 0, result
    deck = pptx.Presentation(result["pptx_path"])
    table = next(s.table for s in deck.slides[0].shapes if s.has_table)
    assert {tuple(c.text for c in row.cells) for row in table.rows} == {
        ("area", "sum:bytes"),
        ("lib", "2060"),
        ("app", "222"),
    }
    revised = ask(tmp_path / "home", work, *args, "--theme", "purple")
    assert revised["reused"] == ["markdown"]
    assert revised["markdown_path"] == result["markdown_path"]
    assert revised["pptx_path"] != result["pptx_path"]
