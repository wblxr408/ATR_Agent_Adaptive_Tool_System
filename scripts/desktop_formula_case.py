"""Blind system migration and scientific recalibration for the native desktop."""

from __future__ import annotations

import csv
import io
from pathlib import Path
from random import Random
from typing import Any


def _batch(stage: int) -> tuple[bytes, list[list[str]]]:
    rng = Random(854093 + stage)
    order = [(0, 1, 2, 3), (3, 1, 0, 2), (2, 0, 3, 1)][stage]
    names = (
        ("a", "b", "c", "d", "netunits") if stage < 2 else ("red", "dark", "gain", "span", "signal")
    )
    known = 24 if stage < 2 else 4
    fields = [names[i] for i in order] + [names[-1]]
    full = [fields]
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(fields)
    for i in range(known + 64):
        a, b, c, d = (
            rng.randrange(-500, 800),
            rng.randrange(500),
            rng.randint(1, 29),
            rng.randint(1, 45),
        )
        if i >= known and i % 4 == 0:
            a = (-1) ** (i // 4) * (2**75 + i)
            c += 2**30
        cols = (a, b, c, d)
        q, _ = divmod((a - b) * c, d)
        values = [str(cols[j]) for j in order]
        full.append([*values, str(q)])
        writer.writerow([*values, str(q) if i < known else ""])
    return buf.getvalue().encode(), full


def task() -> dict[str, Any]:
    names = ["gateway", "replay", "sensor"]
    batches = [_batch(i) for i in range(3)]
    inputs = {k + ".csv": row[0] for k, row in zip(names, batches, strict=True)}
    outputs = [name + "_filled.csv" for name in names]

    def verify(path: Path, turn: int) -> dict[str, bool]:
        results = {
            k: (path / k).is_file() and (path / k).read_bytes() == raw for k, raw in inputs.items()
        }
        for i, name in enumerate(outputs):
            if i >= turn:
                results[name + ".later"] = not (path / name).exists()
                continue
            try:
                with (path / name).open(encoding="utf-8-sig", newline="") as f:
                    rows = list(csv.reader(f, strict=True))
            except (OSError, UnicodeError, csv.Error):
                rows = []
            expected = batches[i][1]
            results[name + ".length"] = len(rows) == len(expected)
            results.update(
                {
                    name + "." + str(j): j < len(rows) and row == rows[j]
                    for j, row in enumerate(expected)
                }
            )
        return results

    return dict(
        files=inputs,
        outputs=outputs,
        verify=verify,
        prompts=[
            "网关迁移后计量字段丢了。只处理 gateway.csv，请根据样例推断 netunits 的整数公式，补齐空白，交付 gateway_filled.csv。保留原列、行序和所有已知值，注意负数和超大整数，逐行核验。不要改输入，不要创建其他文件。简述推断和验证结果。",
            "再处理独立回放 replay.csv，列顺序变过，请根据这批样例重新推断 netunits 公式并补齐空值，按相同标准交付 replay_filled.csv，指出规则是否一致。",
            "实验室复用同一计算规则，但仪器字段全改名了。请按 sensor.csv 现有样例推断 signal 公式并补齐空白，按相同标准交付 sensor_filled.csv，说明新字段对应关系和推断局限。",
        ],
    )
