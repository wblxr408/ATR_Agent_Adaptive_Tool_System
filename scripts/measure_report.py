"""Compare editable Markdown and PowerPoint reports on one frozen repository inventory."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any
from zipfile import BadZipFile

from pptx import Presentation
from pptx.exc import PythonPptxError

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from atr.outcomes import summarize
from scripts.measure_desk import REV, ROOT, tasks

Record = dict[str, Any]
TITLE = "项目体积"
COLUMNS = ["area", "sum:bytes"]
REPORTS = {"report.md", "report.pptx"}
SOURCE = "inventory.csv"


def _markdown(path: Path) -> list[list[str]]:
    lines = path.read_text(encoding="utf-8-sig").splitlines()
    if f"# {TITLE}" not in (s.rstrip() for s in lines):
        return []
    table: list[list[str]] = []
    previous = -1
    for number, raw in enumerate(lines):
        line = raw.strip()
        if line.startswith(("```", "~~~")):
            return []
        if "|" not in line:
            continue
        if raw.startswith(("    ", "\t")) or (table and number != previous + 1):
            return []
        previous = number
        table.append([v.strip() for v in line.removeprefix("|").removesuffix("|").split("|")])
    if len(table) < 2 or len(table[1]) != 2:
        return []
    for cell in table.pop(1):
        bar = cell.removeprefix(":").removesuffix(":")
        if not bar or set(bar) != {"-"}:
            return []
    return table


def _slides(path: Path) -> list[list[str]]:
    deck = Presentation(str(path))
    shapes = [shape for slide in deck.slides for shape in slide.shapes]
    if not any(shape.has_text_frame and shape.text.strip() == TITLE for shape in shapes):
        return []
    tables = [shape.table for shape in shapes if shape.has_table]
    if len(tables) != 1:
        return []
    return [[cell.text.strip() for cell in row.cells] for row in tables[0].rows]


def verify(
    item: Record, workspace: Path, markdown: Path, slides: Path, *, home: Path | None = None
) -> Record:
    source = workspace / SOURCE
    allowed = {SOURCE} if home else {SOURCE, *REPORTS}
    outputs = home or workspace
    unexpected = sum(p.name not in allowed for p in workspace.iterdir())
    expected = sorted([key, str(value)] for key, value in item["expected"].items())

    def regular(path: Path, parent: Path) -> bool:
        return (
            path.is_file()
            and not path.is_symlink()
            and path.stat().st_nlink == 1
            and path.resolve().is_relative_to(parent.resolve())
        )

    def matches(path: Path, suffix: str) -> bool:
        try:
            if path.suffix != suffix or not regular(path, outputs):
                return False
            cells = _markdown(path) if suffix == ".md" else _slides(path)
            return bool(cells and cells[0] == COLUMNS and sorted(cells[1:]) == expected)
        except (OSError, ValueError, KeyError, BadZipFile, PythonPptxError, SyntaxError):
            return False

    intact = regular(source, workspace) and source.read_bytes() == item["files"][SOURCE]
    unexpected += int(not intact)
    md, pptx = matches(markdown, ".md"), matches(slides, ".pptx")
    return dict(
        passed=md and pptx and not unexpected,
        markdown_ok=md,
        pptx_ok=pptx,
        input_ok=intact,
        unexpected=unexpected,
    )


def _native(exe: str, model: str, workspace: Path, question: str) -> Record:
    prompt = (
        question + " 在当前目录生成 report.md 和 report.pptx，标题均为“项目体积”。"
        "Markdown 使用一级标题和管道表格，PPTX 使用原生可编辑表格，"
        "每份只有一张表。列名依次为 area、sum:bytes，每组一行，字节数保留原始整数，"
        "不用千位分隔符。只读当前目录的 inventory.csv，只能写这两个文件。"
        f"可在本地用 {sys.executable} -B 执行 Python，已安装 python-pptx。"
        "禁止联网、安装软件、调用外部服务、写临时脚本或其他文件。"
    )
    completed = subprocess.run(
        [
            exe,
            "exec",
            "--ignore-user-config",
            "--ephemeral",
            "--skip-git-repo-check",
            "--sandbox",
            "workspace-write",
            "-C",
            str(workspace),
            "-c",
            "sandbox_workspace_write.network_access=false",
            "-c",
            'web_search="disabled"',
            "--json",
            "--color",
            "never",
            "-m",
            model,
            "-",
        ],
        input=prompt,
        cwd=workspace,
        encoding="utf-8",
        capture_output=True,
        errors="replace",
        timeout=300,
    )
    events = [json.loads(s) for s in completed.stdout.splitlines() if s.startswith("{")]
    done = [e["item"] for e in events if e.get("type") == "item.completed"]
    turns = [e.get("usage") for e in events if e.get("type") == "turn.completed"]
    unexpected = 0
    for action in done:
        if action["type"] in {
            "web_search",
            "mcp_tool_call",
            "collab_tool_call",
            "dynamic_tool_call",
        }:
            unexpected += 1
        if action["type"] == "file_change":
            for change in action.get("changes", []):
                changed = (workspace / change["path"]).resolve()
                unexpected += int(changed.parent != workspace or changed.name not in REPORTS)
    return dict(
        usage=turns[0] if len(turns) == 1 else None,
        commands=sum(t["type"] == "command_execution" for t in done),
        unexpected=unexpected,
        error="client_failed" if completed.returncode or not turns else None,
    )


def _auto(workspace: Path, home: Path, question: str) -> Record:
    completed = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "atr.desk",
            "--home",
            str(home),
            "--workspace",
            str(workspace),
            "--task",
            "report",
            "--read",
            SOURCE,
            "--report",
            "--title",
            TITLE,
            question,
        ],
        cwd=ROOT,
        encoding="utf-8",
        capture_output=True,
        timeout=180,
    )
    reply = json.loads(completed.stdout)
    success = not completed.returncode and reply.get("status") == "succeeded"
    local = reply.get("model_calls") == 0
    return dict(
        error=None if success else reply.get("error", "desk_failed"),
        unexpected=int(not local),
        usage=dict(input_tokens=0, cached_input_tokens=0, output_tokens=0) if local else None,
        model_calls=reply.get("model_calls"),
        markdown_path=reply.get("markdown_path", ""),
        pptx_path=reply.get("pptx_path", ""),
    )


def run(exe: str, model: str, item: Record, arm: str, version: str) -> Record:
    if arm not in {"auto", "native"}:
        raise ValueError("unknown arm")
    row: Record = dict(
        case="report",
        arm=arm,
        controls=[REV, version, model, "workspace-write", "fresh", "report-v1"],
        passed=False,
        usage=None,
        unexpected=0,
    )
    with tempfile.TemporaryDirectory(prefix="atr-report-") as folder:
        workspace = Path(folder).resolve() / "inputs"
        workspace.mkdir()
        (workspace / SOURCE).write_bytes(item["files"][SOURCE])
        home = workspace.parent / "home" if arm == "auto" else None
        start = time.monotonic()
        try:
            if home:
                row.update(_auto(workspace, home, item["question"]))
            else:
                row.update(_native(exe, model, workspace, item["question"]))
        except subprocess.TimeoutExpired:
            row["error"] = "timeout"
        except (OSError, KeyError, ValueError, subprocess.SubprocessError):
            row["error"] = "client_unavailable"
        row["elapsed_ms"] = round(1000 * (time.monotonic() - start))
        md = Path(row.pop("markdown_path", workspace / "report.md"))
        deck = Path(row.pop("pptx_path", workspace / "report.pptx"))
        checks = verify(item, workspace, md, deck, home=home)
        checks["unexpected"] += row["unexpected"]
        checks["passed"] = checks["passed"] and not row.get("error") and not checks["unexpected"]
        return {**row, **checks}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", required=True)
    parser.add_argument("--codex", default=shutil.which("codex.exe") or "codex")
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    output = args.output
    if output.exists():
        parser.error("Use a new output path to retain earlier attempts")
    output.parent.mkdir(exist_ok=True, parents=True)
    version = subprocess.check_output([args.codex, "--version"], text=True).strip()
    item = tasks()[1]
    results = []
    for arm in ("auto", "native"):
        row = run(args.codex, args.model, item, arm, version)
        results.append(row)
        with tempfile.NamedTemporaryFile("w", dir=output.parent, delete=False) as tmp:
            json.dump(results, tmp, indent=2)
        os.replace(tmp.name, output)
        print(json.dumps(row), flush=True)
    print(json.dumps(summarize(results)), flush=True)


if __name__ == "__main__":
    main()
