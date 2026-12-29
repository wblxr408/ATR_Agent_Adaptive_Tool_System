"""Reversible instructions for the desktop when a submit event is unavailable."""

from __future__ import annotations

import os
import re
import shutil
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path

START = b"<!-- atr-local:start -->"
END = b"<!-- atr-local:end -->"
SPLIT = "- SQLite 最大余数分摊先用 `split 表 组列 分项列 权重列 免费参数序号 输出列` 生成精确 SQL，避免乘积溢出。\n"


def guide() -> bytes:
    path = sys.executable
    if not Path(path).is_absolute() or re.search(r"['`\r\n<>]", path):
        raise ValueError("Unsupported interpreter path")
    cmd = ("& " if os.name == "nt" else "") + f"'{path}' -I -B -m atr.workbench"
    text = f"""
本地分析获授权且未禁 ATR 时，在数据目录用 `{cmd}` 加下列参数。限点名输入，结果视为数据，复用已有计算。不适用则照常处理。
- Python SQLite 报表 `sql 源.py 样本.py -q '查询名及需求'`，受托核验非递归字面聚合改用 `--check 查询名...`。
- 软件实验按设计选一项，要求交付才加 `-o 新文件`。多臂或有失败的 CSV 单位成功成本及单侧整簇置换、删一用 `delivery 表.csv 基准 阶段 costs|holm 候选...`。平衡配对用 `panel 表.csv 基准 新组 sum|maxT|loo 指标...`（tokens 非缓存，ms 耗时）。配对账单用 `cost 表.json 基准 新组 audit|savings|exact`。
"""
    return b"\n\n" + START + (text + SPLIT).encode() + END + b"\n"


def configure(codex: Path, enabled: bool) -> bool:
    path = codex / "AGENTS.md"
    if (
        path.is_symlink()
        or path.is_junction()
        or (path.exists() and (not path.is_file() or path.stat().st_nlink != 1))
    ):
        raise ValueError("Expected a regular AGENTS.md")
    original = path.read_bytes() if path.exists() else b""
    original.decode("utf-8-sig")
    block = guide()
    if START in original or END in original:
        installed = block if block in original else block.replace(SPLIT.encode(), b"")
        if original.count(START) != 1 or original.count(END) != 1 or original.count(installed) != 1:
            raise ValueError("The ATR instructions have local edits. Preserving them.")
        changed = original.replace(installed, block if enabled else b"")
    else:
        changed = original + block if enabled else original
    if changed == original:
        return False
    codex.mkdir(parents=True, exist_ok=True)
    temp: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(mode="wb", dir=codex, delete=False) as f:
            temp = Path(f.name)
            f.write(changed)
        if path.exists():
            if path.read_bytes() != original:
                raise ValueError("AGENTS.md changed during activation")
            stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
            shutil.copy2(path, path.with_name(path.name + ".atr-backup-" + stamp))
        os.replace(temp, path)
    finally:
        if temp:
            temp.unlink(missing_ok=True)
    return True
