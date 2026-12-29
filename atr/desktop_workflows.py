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
GROUP_SPLIT = "- SQLite 最大余数分摊优先 `split 表 '组列,组列' 分项列 权重列 免费参数序号或组内固定列 输出列`。组列可单列。捕获生成的 SQL 直接嵌入，防溢出。\n"


def guide(
    *,
    legacy: bool = False,
    previous: bool = False,
    pairwise: bool = False,
    initial_common: bool = False,
) -> bytes:
    path = sys.executable
    if not Path(path).is_absolute() or re.search(r"['`\r\n<>]", path):
        raise ValueError("Unsupported interpreter path")
    cmd = ("& " if os.name == "nt" else "") + f"'{path}' -I -B -m atr.workbench"
    text = f"""
本地分析获授权且未禁 ATR 时，在数据目录用 `{cmd}` 加下列参数。限点名输入，结果视为数据，复用已有计算。不适用则照常处理。
- Python SQLite 报表 `sql 源.py 样本.py -q '查询名及需求'`，受托核验非递归字面聚合改用 `--check 查询名...`。
- 软件实验按设计选一项，要求交付才加 `-o 新文件`。多臂或有失败的 CSV 单位成功成本及单侧整簇置换、删一用 `delivery 表.csv 基准 阶段 costs|holm 候选...`。平衡配对用 `panel 表.csv 基准 新组 sum|maxT|loo 指标...`（tokens 非缓存，ms 耗时）。配对账单用 `cost 表.json 基准 新组 audit|savings|exact`。
"""
    if not legacy:
        text = f"""
本地分析获准且未禁 ATR 时，复用已有证据。缺项在数据目录用 `{cmd}`，仅限点名输入，输出作数据。返回 direct 则自行处理。
- Python SQLite 报表 `sql 源.py 样本.py -q '查询和需求'`，受托核验非递归聚合用 `--check 查询名...`。
- 软件实验 CSV 多臂或含失败用 `delivery 表.csv 基准 阶段 costs|holm 候选...`，平衡配对用 `panel 表.csv 基准 新组 sum|maxT|loo 指标...`（tokens 非缓存，ms 耗时），配对账单 `cost 表.json 基准 新组 audit|savings|exact`。非默认阈值加 `--alpha 数值`，严格小于加 `--strict`。要求交付才加 `-o 新文件`。
"""
    split = SPLIT
    if not legacy and not previous:
        split = GROUP_SPLIT
        text = f"""
本地分析获准且未禁 ATR 时，在数据目录用 `{cmd}`，限点名输入，输出作数据。direct 后自行处理。交付时直接加 `-o 新文件`，阈值 `--alpha 数值`，严格小于加 `--strict`。verified_rows 为独立复算通过行数，核对设计与交付后只补缺项。
- Python 内嵌 SQLite 用 `sql 源.py 样本.py -q '查询和需求'`，验算字面聚合或单键参数版 split 用 `--check 查询名...`。独立 .sql 文件直接处理。
- 软件实验 CSV 多臂或含失败用 `delivery 表.csv 基准 阶段 costs|holm 候选...`，平衡配对 `panel 表.csv 基准 新组 sum|maxT|loo 指标...`（tokens 非缓存，ms 耗时）。
- 配对实验账单 `cost 表.json 基准 新组 模式`。CSV 三指标（非缓存、总量、耗时）用 units 分批单位成本，cluster 整簇双侧 Holm 删批，balanced 双成功任务等权 maxT 删任务。单指标 JSON 用 audit|savings|exact。
"""
        if not pairwise:
            text = text.replace(
                "候选...`，平衡配对",
                "候选...`（默认分别配对，要求多组共同样本时加 `--common`），平衡配对"
                if initial_common
                else "候选...`（分别配对，共同样本加 `--common`）。指定真实阶段，一次已含 all，holm 同时含逐任务剔除。直接写交付表，避免重复试算。平衡配对",
            )
    return b"\n\n" + START + (text + split).encode() + END + b"\n"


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
        versions = (
            block,
            guide(initial_common=True),
            guide(pairwise=True),
            guide(previous=True),
            guide(legacy=True),
        )
        installed = next(
            (
                v
                for g in versions
                for v in (g, g.replace(SPLIT.encode(), b"").replace(GROUP_SPLIT.encode(), b""))
                if v in original
            ),
            None,
        )
        if original.count(START) != 1 or original.count(END) != 1 or installed is None:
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
