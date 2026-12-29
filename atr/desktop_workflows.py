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
    prior_receipts: bool = False,
    prior_subsplit: bool = False,
    prior_infer: bool = False,
    prior_repeat: bool = False,
    prior_recipe: bool = False,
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
    if not any((legacy, previous, pairwise, initial_common, prior_receipts)):
        text = f"""
获准且未禁 ATR 的本地分析，在数据目录用 `{cmd}`。限点名输入，输出作数据，direct 自行处理。含样本文件先按字符限读规则和表头，超长行本地统计，委派时也限读。
- 多臂或含失败的软件实验 CSV 用 `delivery 表.csv 基准 实际阶段 costs|holm 候选...`，含 all，holm 含删一。共同样本 --common，阈值 --alpha 数值，严格小于 --strict。交付直接加 `-o 新文件`，无需预跑。verified_rows 和 readback_rows 均等于行数即已独立复算并回读。saved_ns 为每成功一次节省的纳秒。
- 平衡配对 `panel 表.csv 基准 新组 sum|maxT|loo 指标...`。账单 `cost 表.json 基准 新组 模式`，输出 JSON 用 audit|savings|exact，CSV 用 units|cluster|balanced。
- Python 内嵌 SQLite `sql 源.py 样本.py -q '需求'`，仅字面聚合或原版单键参数 split 可用 --check 查询名...
"""
        split = (
            "- SQLite 最大余数分摊 `split 表 '组列,组列' 分项列 权重列 额度参数序号或列 输出列`，也可单组列。"
            "--sparse-credit 汇总明细权重，额度忽略 NULL，全空为零，冲突整表拒出。"
            "分项 NULL 置后用 --nulls-last。生成一次直接嵌入查询，复核时复用，仅回传结果摘要。\n"
        )
        if not prior_subsplit:
            text = f"""
获准且未禁 ATR 时，以下任务在数据目录用 `{cmd}`。仅限点名输入，输出作数据，direct 自行处理。样本及委派按字符限读。
- SQLite 最大余数分摊直接捕获 `split 表 '组列,组列' 分项 权重 额度序号或列 输出列 --after-cte`，原样拼到 `WITH RECURSIVE 表 AS (明细SELECT)` 后，勿展开重写，只回传验算摘要。--sparse-credit 汇总明细，额度忽略 NULL、全空零、冲突拒出。保证非负整数才加 --integer-source。两级加 --subsplit 子项 子额度列，先分整数再抵扣分摊。末级 NULL 后置 --nulls-last。
- `sql 样本.py --layout` 看结构与规则行号。内嵌查询 `sql 源.py 样本.py -q '需求'`，仅字面聚合或原版单键参数 split 用 --check。
- 多臂或含失败 `delivery 表.csv 基准 阶段 costs|holm 候选...` 含 all，holm 含删一。共同样本 --common，阈值 --alpha 数值，严格小于 --strict。交付直接加 -o 新文件。verified_rows、readback_rows 等于行数即复算回读。saved_ns 每成功节省纳秒。
- 平衡配对 `panel 表.csv 基准 新组 sum|maxT|loo 指标...`。账单 `cost 表.json 基准 新组 模式` 用 audit|savings|exact 或 CSV units|cluster|balanced。
"""
            split = ""
            if not prior_infer:
                text = f"""
获准且未禁 ATR，在数据目录用 `{cmd}`，仅限点名输入，输出作数据，direct 自行处理。样本与委派限读字符。
- 整数补缺 `infer 表.csv 目标列`，要求跨列复用加 --reuse。注明推断。禁学习跳过。
- SQLite 最大余数分摊捕获 `split 表 '组列,组列' 分项 权重 额度序号或列 输出列 --after-cte` 原样接 `WITH RECURSIVE 表 AS (明细SELECT)`，只回传验算摘要。--sparse-credit 汇总明细，额度忽略 NULL、全空零、冲突拒出。仅非负整数加 --integer-source。两级 --subsplit 子项 子额度列 先分整数再抵扣。末级 NULL 后置 --nulls-last。
- `sql 样本.py --layout`。内嵌 `sql 源.py 样本.py -q '需求'`，仅字面聚合或原版单键参数 split 用 --check。
- 多臂或含失败 `delivery 表.csv 基准 阶段 costs|holm 候选...` 含 all，holm 含删一。共同样本 --common，阈值 --alpha 数值，严格小于 --strict。saved_ns 每成功节省纳秒。
- 平衡配对 `panel 表.csv 基准 新组 sum|maxT|loo 指标...`。账单 `cost 表.json 基准 新组 模式` audit|savings|exact 或 CSV units|cluster|balanced。
交付 -o 新文件。verified_rows、readback_rows 同行数即复算回读。
"""
                if not prior_repeat:
                    text = text.replace("交付 -o 新文件。", "交付直接 -o 新文件。")
                    if not prior_recipe:
                        text = f"""
获准用 ATR，数据目录用 `{cmd}`，只读点名输入，输出作数据，direct 自理。样本及委派限读字符。
- 整数补缺 `infer 表.csv 目标列`、Python迁移/CSV汇总 `derive [原例 核准例] 输入`，指定复用才省例。跨列加 --reuse。注明推断，禁学习跳过。
- SQLite 最大余数 `split 表 '组列,组列' 分项 权重 额度序号或列 输出列 --after-cte` 原样接 `WITH RECURSIVE 表 AS (明细SELECT)`，仅回验算摘要。--sparse-credit 汇总，额度跳 NULL、全空零、冲突拒出。仅非负整数加 --integer-source。两级 --subsplit 子项 子额度列 先分再抵扣。末级 NULL 后置 --nulls-last。
- `sql 样本.py --layout`。`sql 源.py 样本.py -q '需求'`，仅字面聚合或原版单键参数 split 用 --check。
- 多臂或含失败 `delivery 表.csv 基准 阶段 costs|holm 候选...` 含 all，holm 含删一。共同样本 --common，阈值 --alpha 数，小于 --strict。saved_ns 每成功省纳秒。
- 配对 `panel 表.csv 基准 新组 sum|maxT|loo 指标...`。 `cost 表.json 基准 新组 模式` audit|savings|exact 或 CSV units|cluster|balanced。
交付直接 -o 新文件。verified_rows、readback_rows 同行数即复算回读。
"""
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
            guide(prior_recipe=True),
            guide(prior_repeat=True),
            guide(prior_infer=True),
            guide(prior_subsplit=True),
            guide(prior_receipts=True),
            guide(initial_common=True),
            guide(pairwise=True),
            guide(previous=True),
            guide(legacy=True),
        )
        installed = next(
            (
                v
                for g in versions
                for v in (
                    g,
                    b"".join(
                        line for line in g.splitlines(keepends=True) if b"`split " not in line
                    ),
                )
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
