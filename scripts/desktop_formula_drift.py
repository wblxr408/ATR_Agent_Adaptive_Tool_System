"""Unseen data series for a multi-turn model trial with a real change of rule."""

from __future__ import annotations

import csv
import io
from pathlib import Path
from random import Random
from typing import Any


def _series(index: int) -> tuple[bytes, list[list[str]]]:
    order = ((1, 0, 3, 2), (2, 3, 0, 1), (3, 1, 2, 0), (0, 3, 1, 2), (2, 0, 3, 1))[index]
    names = (
        ["r7", "r3", "r8", "r2", "meter"]
        if index < 4
        else ["offset", "ticks", "factor", "scale", "code"]
    )
    rng = Random(810226 + 101 * index)
    fields = [names[k] for k in order] + names[-1:]
    full = [fields]
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(fields)
    n = 4 if index == 4 else 24
    for i in range(n + 96):
        a, b, c, d = (
            rng.randint(-155000, 155000),
            rng.randint(-5000, 5000),
            rng.randint(1, 1000),
            rng.randint(2, 700),
        )
        if i >= n and i % 3 == 0:
            a = rng.randint(-(2**100), 2**100)
            b *= 2**85
        cols = (a, b, c, d)
        q, _ = divmod(a + b * c, d)
        if index >= 2:
            q += c
        row = [str(cols[k]) for k in order]
        full.append([*row, str(q)])
        writer.writerow([*row, str(q) if i < n else ""])
    return buf.getvalue().encode(), full


def task() -> dict[str, Any]:
    batches = [_series(i) for i in range(5)]
    inputs = {
        f"{n}.csv": b[0]
        for n, b in zip(("archive", "mirror", "update", "repeat", "lab"), batches, strict=True)
    }
    outputs = [name.replace(".csv", "_fixed.csv") for name in inputs]

    def verify(path: Path, turn: int) -> dict[str, bool]:
        checks = {
            k: (path / k).is_file() and (path / k).read_bytes() == raw for k, raw in inputs.items()
        }
        for i, name in enumerate(outputs):
            if i >= turn:
                checks[name + ".untouched"] = not (path / name).exists()
                continue
            try:
                with (path / name).open(encoding="utf-8-sig", newline="") as stream:
                    rows = list(csv.reader(stream, strict=True))
            except (OSError, UnicodeError, csv.Error):
                rows = []
            expected = batches[i][1]
            checks[name + ".length"] = len(rows) == len(expected)
            checks.update(
                {
                    name + "." + str(j): j < len(rows) and r == rows[j]
                    for j, r in enumerate(expected)
                }
            )
        return checks

    return dict(
        files=inputs,
        outputs=outputs,
        verify=verify,
        prompts=[
            "迁移采集软件时丢了整数换算逻辑，寄存器只有编号。请根据 archive.csv 的样例推断 meter 公式，补齐缺失值，交付 archive_fixed.csv。只处理这张表，列和行顺序及已知值原样保留，逐行核验负数和超大整数。别改输入或另建无关文件。简要说清推断依据和局限。",
            "请独立核对镜像导出的 mirror.csv，列顺序变了，按样例推断 meter 公式并补齐空白，按上轮标准交付 mirror_fixed.csv，判断两批口径是否一致。",
            "固件升级了。请根据 update.csv 的新样例推断 meter 公式，别沿用错误结论，补齐空值，按相同标准交付 update_fixed.csv。若口径有变，指出差异。",
            "请用独立批次 repeat.csv 复核升级后的规则，推断 meter 公式并补齐空白，按相同标准交付 repeat_fixed.csv。说明能否复现。",
            "实验室导出改了字段名和顺序，复用升级后的计算规则。请按 lab.csv 仅存的四行标注推断 code 的公式并补齐空白，按相同标准交付 lab_fixed.csv，说明寄存器与新字段如何对应。",
        ],
    )
