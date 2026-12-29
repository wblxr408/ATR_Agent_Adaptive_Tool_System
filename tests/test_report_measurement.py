"""Exercise real report files. Never invoke the Codex service in the test suite."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.measure_desk import tasks

pptx = pytest.importorskip("pptx")


@pytest.fixture(scope="module")
def inventory():
    return tasks()[1]


def write_pair(root, item, defect=None):
    (root / "inventory.csv").write_bytes(item["files"]["inventory.csv"])
    rows = [[area, str(size)] for area, size in item["expected"].items()]
    first = rows[0][:]
    if defect == "both_wrong":
        rows[0][1] = "0"
    md = ["# 项目体积", "", "| area | sum:bytes |", "| :--- | ---: |"]
    md.extend(f"| {area} | {count} |" for area, count in rows)
    if defect == "duplicate":
        md.append(md[-1])
    if defect == "md_wrong":
        md[4] = f"| {first[0]} | {int(first[1]) + 1} |"
    if defect == "header":
        md[2] = "| area | count |"
    if defect == "fenced":
        md = [*md[:2], "```md", *md[2:], "```"]
    if defect == "split":
        md.insert(5, "")
    (root / "report.md").write_text("\n".join(md), encoding="utf-8-sig")
    deck = pptx.Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[5])
    slide.shapes.title.text = "项目数量" if defect == "title" else "项目体积"
    if defect == "pptx_wrong":
        rows[0][1], rows[1][1] = rows[1][1], rows[0][1]
    if defect == "formatted":
        rows[0][1] = f"{int(rows[0][1]):,}"
    data = [["area", "sum:bytes"], *reversed(rows)]
    if defect == "text_only":
        slide.shapes.add_textbox(0, 0, 5000000, 3000000).text = str(data)
    else:
        table = slide.shapes.add_table(len(data), 2, 0, 1200000, 5000000, 3000000).table
        for i, row in enumerate(data):
            for j, value in enumerate(row):
                table.cell(i, j).text = value
    deck.save(root / "report.pptx")
    if defect == "extra":
        (root / "helper.py").write_text("pass\n")
    if defect == "input":
        (root / "inventory.csv").write_text("file,area,bytes\n")


@pytest.mark.parametrize(
    "defect,expected",
    [
        (None, (True, True, True, 0)),
        ("both_wrong", (False, False, True, 0)),
        ("md_wrong", (False, True, True, 0)),
        ("pptx_wrong", (True, False, True, 0)),
        ("header", (False, True, True, 0)),
        ("fenced", (False, True, True, 0)),
        ("split", (False, True, True, 0)),
        ("title", (True, False, True, 0)),
        ("duplicate", (False, True, True, 0)),
        ("formatted", (True, False, True, 0)),
        ("text_only", (True, False, True, 0)),
        ("extra", (True, True, True, 1)),
        ("input", (True, True, False, 1)),
    ],
)
def test_verify_against_git_inventory(tmp_path, inventory, defect, expected):
    from scripts.measure_report import verify

    write_pair(tmp_path, inventory, defect)
    result = verify(inventory, tmp_path, tmp_path / "report.md", tmp_path / "report.pptx")
    keys = ("markdown_ok", "pptx_ok", "input_ok", "unexpected")
    assert tuple(result[k] for k in keys) == expected
    assert result["passed"] is (defect is None)


def test_end_to_end_local_report_uses_actual_desk_cli(inventory):
    from scripts.measure_report import run

    result = run("not-invoked", "offline", inventory, "auto", "fixture")
    assert result["passed"] and result["input_ok"] and result["unexpected"] == 0, result
    assert result["markdown_ok"] and result["pptx_ok"]
    assert result["usage"] == {"input_tokens": 0, "cached_input_tokens": 0, "output_tokens": 0}


@pytest.mark.parametrize("defect", [None, "external", "input", "wrong", "missing_usage"])
def test_native_receipt_and_side_effects(monkeypatch, inventory, defect):
    from scripts.measure_report import run

    usage = {"input_tokens": 1234, "cached_input_tokens": 123, "output_tokens": 80}

    def emulate(argv, **opts):
        work = Path(opts["cwd"])
        assert Path(argv[argv.index("-C") + 1]) == work
        assert argv[argv.index("--sandbox") + 1] == "workspace-write"
        assert argv[:3] == ["offline-stub", "exec", "--ignore-user-config"]
        assert (work / "inventory.csv").read_bytes() == inventory["files"]["inventory.csv"]
        write_pair(work, inventory, "pptx_wrong" if defect == "wrong" else defect)
        events = [
            {"type": "item.completed", "item": {"type": "command_execution"}},
            {"type": "turn.completed", "usage": None if defect == "missing_usage" else usage},
        ]
        if defect == "external":
            events.insert(0, {"type": "item.completed", "item": {"type": "web_search"}})
        return subprocess.CompletedProcess(argv, 0, "\n".join(map(json.dumps, events)))

    monkeypatch.setattr(subprocess, "run", emulate)
    result = run("offline-stub", "model", inventory, "native", "fixture")
    assert result["usage"] == (None if defect == "missing_usage" else usage)
    assert result["passed"] is (defect in {None, "missing_usage"}), result
    assert result["commands"] == 1
    assert result["unexpected"] == int(defect in {"external", "input"})


def test_measurement_keeps_paired_usage_and_distinguishes_missing_usage(
    tmp_path, monkeypatch, inventory, capsys
):
    from scripts import measure_report

    actual = subprocess.run
    output = tmp_path / "paired.json"
    monkeypatch.setattr(measure_report, "tasks", lambda: [None, inventory])
    monkeypatch.setattr(
        sys,
        "argv",
        ["measure_report", "--codex", "stub", "--model", "test", "--output", str(output)],
    )

    def emulate(argv, **opts):
        if argv[:2] == ["stub", "--version"]:
            return subprocess.CompletedProcess(argv, 0, "offline")
        if argv[:2] == ["stub", "exec"]:
            root = Path(opts["cwd"])
            write_pair(root, inventory)
            events = [
                {
                    "type": "item.completed",
                    "item": {
                        "type": "file_change",
                        "changes": [{"path": "report.md"}, {"path": str(root / "report.pptx")}],
                    },
                },
                {"type": "turn.completed", "usage": None},
            ]
            return subprocess.CompletedProcess(argv, 0, "\n".join(map(json.dumps, events)))
        return actual(argv, **opts)

    monkeypatch.setattr(subprocess, "run", emulate)
    measure_report.main()
    auto, native = json.loads(output.read_text(encoding="utf8"))
    summary = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert auto["passed"] and native["passed"] and auto["controls"] == native["controls"]
    assert auto["usage"]["input_tokens"] == 0 and native["usage"] is None
    assert summary["verdict"] == "incomplete" and summary["saving"] is None
