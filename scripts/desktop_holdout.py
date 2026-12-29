"""Blind two-turn reanalysis of held-out and exploratory software measurements."""

from __future__ import annotations

import csv
import io
import json
import math
import subprocess
from functools import lru_cache
from pathlib import Path
from typing import Any

from scripts.desktop_science import _read

REVISION = "453678eb08d98c12dba5f50ab4f6292b6cf6654f"
ROOT = Path(__file__).resolve().parents[1]
ARTIFACTS = ("costs.csv", "decision.csv")
ARCHIVES = (("pilot", "desk-trials"), ("final", "desk-evidence"))
PROMPTS = (
    "我在复核 history.csv 里的软件实验。auto 和 present 各自跟 native 比，到底省不省？"
    "先看 phase 为 final 的正式复测，再把试跑也算进去作敏感性分析，叫 all。"
    "各自只取 phase、round、case 和 controls 完全相同的配对，空轮次照常匹配。"
    "按每次成功交付计费，全部尝试的开销除以本组 passed 为 1 的次数，失败和零消耗都保留。"
    "给我 costs.csv，每行依次写样本名、候选路径、配对数、不同 case 数、native 成功数、候选成功数，"
    "再写总 token、非缓存 token、耗时这三项的降幅。总量算 input 加 output，非缓存再扣 cached。"
    "降幅用 1 减候选成本除以 native 成本，写小数，至少六位精度。首行列名自定，"
    "保留原数据和交付文件就行，简说结论。",
    "再帮我判断哪些路径值得推荐。只检验非缓存 token 和耗时，统计量用上轮的每次成功成本差，"
    "native 减候选。做精确单侧置换检验，每个对比按 case 整组交换两臂，跨轮次和批次一起换，"
    "连成功数一起重算，穷举所有组合，右尾含相等，不加一。"
    "除了 final 和 all，再从 all 逐个删掉两种对比中出现过的每个 case，两种路径一起重算。"
    "每个场景内把两条路径的两个指标共四项一起做 Holm 校正。只有两项都更省、校正后 p 都不超过 0.05，"
    "且候选成功率不低于 native，才推荐。另给 decision.csv，每行依次写场景（final、all 或删掉的 case 原名）、"
    "候选路径、两项降幅、两项原始 p、两项校正 p、推荐与否（1 或 0）。"
    "每对数先非缓存再耗时，沿用前面的精度和表头约定。保留上轮文件，别留临时文件，简说结论是否稳健。",
)


@lru_cache(maxsize=1)
def _history() -> bytes:
    buf = io.StringIO(newline="")
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(
        (
            "phase",
            "round",
            "case",
            "controls",
            "arm",
            "passed",
            "input",
            "cached",
            "output",
            "elapsed_ms",
        )
    )
    for phase, name in ARCHIVES:
        data = subprocess.check_output(["git", "show", f"{REVISION}:docs/{name}.json"], cwd=ROOT)
        for row in json.loads(data):
            usage = row["usage"]
            writer.writerow(
                (
                    phase,
                    row.get("round", ""),
                    row["case"],
                    json.dumps(row["controls"]),
                    row["arm"],
                    int(row["passed"]),
                    usage["input_tokens"],
                    usage["cached_input_tokens"],
                    usage["output_tokens"],
                    row["elapsed_ms"],
                )
            )
    return buf.getvalue().encode()


# Frozen independently of the runtime. SQL paired the archives on phase,
# round, controls and case. The first table gives n, cases, success counts,
# total token costs, noncached costs and milliseconds (native first).
_PANELS = {
    ("final", "auto"): (12, 12, 12, 12, 1177281, 25127, 284113, 25127, 389500, 12608),
    ("final", "present"): (12, 12, 12, 12, 1177281, 300465, 284113, 300465, 389500, 158955),
    ("all", "auto"): (24, 13, 21, 23, 2823716, 178337, 606219, 76650, 962376, 83111),
    ("all", "present"): (15, 12, 15, 15, 1528168, 478685, 360962, 365771, 481141, 223705),
}
# For each scenario, the auto and present comparisons have separate supports.
# Columns give cases, inclusive one-sided tail counts, then successes, noncached
# tokens and milliseconds. Tails came from full Cartesian enumeration with
# integer cross-products. Tests independently use rational Gray-code walks.
_TRIALS = {
    "final": (
        (12, 1, 1, 12, 12, 284113, 25127, 389500, 12608),
        (12, 2922, 2, 12, 12, 284113, 300465, 389500, 158955),
    ),
    "all": (
        (13, 1, 2, 21, 23, 606219, 76650, 962376, 83111),
        (12, 2325, 2, 15, 15, 360962, 365771, 481141, 223705),
    ),
    "aggregate": (
        (12, 1, 2, 19, 21, 553074, 76650, 885188, 82939),
        (11, 1181, 2, 14, 14, 335020, 340542, 447485, 211548),
    ),
    "cell": (
        (12, 1, 2, 19, 22, 554186, 76650, 908251, 82751),
        (11, 1183, 2, 14, 14, 335011, 340583, 455547, 209502),
    ),
    "count": (
        (12, 1, 2, 19, 21, 551959, 76650, 895236, 82922),
        (11, 1265, 2, 14, 14, 333723, 341819, 446079, 211690),
    ),
    "definition": (
        (12, 1, 2, 19, 21, 555631, 76650, 916548, 83048),
        (11, 1165, 2, 14, 14, 335663, 340534, 459625, 209705),
    ),
    "filtered_leaders": (
        (12, 1, 2, 20, 22, 580236, 76650, 922689, 82986),
        (11, 1183, 2, 14, 14, 334979, 340549, 441454, 209830),
    ),
    "large_count": (
        (12, 1, 2, 20, 22, 589282, 76650, 933548, 83033),
        (11, 917, 2, 14, 14, 344025, 340552, 452313, 209033),
    ),
    "leaders": (
        (12, 1, 2, 19, 21, 552592, 76650, 875266, 82970),
        (11, 1281, 2, 13, 13, 307335, 316571, 394031, 196455),
    ),
    "maximum": (
        (12, 1, 2, 19, 21, 575485, 76650, 890610, 83002),
        (11, 385, 2, 13, 13, 330228, 316543, 409375, 199033),
    ),
    "patch": (
        (12, 1, 2, 19, 21, 553377, 50256, 890907, 48549),
        (11, 1409, 2, 13, 13, 308120, 322873, 409672, 171392),
    ),
    "receipts": (
        (12, 1, 2, 19, 21, 555613, 76650, 908704, 83079),
        (11, 1165, 2, 14, 14, 335665, 340515, 458469, 211705),
    ),
    "report": (
        (12, 1, 2, 21, 20, 516995, 76650, 659610, 80752),
        (12, 2325, 2, 15, 15, 360962, 365771, 481141, 223705),
    ),
    "short": (
        (12, 1, 1, 19, 21, 555959, 26394, 930251, 38236),
        (11, 1163, 1, 14, 14, 335831, 340642, 468032, 208986),
    ),
    "small_max": (
        (12, 1, 2, 20, 22, 580239, 76650, 931704, 83065),
        (11, 1189, 2, 14, 14, 334982, 341758, 450469, 211876),
    ),
}
_HEADINGS = (
    ("pairs", "cases", "native_ok", "candidate_ok", "total", "noncached", "time"),
    ("noncached", "time", "p_noncached", "p_time", "holm_noncached", "holm_time", "adopt"),
)


def _expected(index: int) -> dict[tuple[str, str], tuple[float, ...]]:
    answers: dict[tuple[str, str], tuple[float, ...]] = {}
    if index == 0:
        for key, panel in _PANELS.items():
            _, _, n, c, *data = panel
            rates = [1 - data[i + 1] * n / (data[i] * c) for i in (0, 2, 4)]
            answers[key] = (*panel[:4], *rates)
        return answers
    for scenario, rows in _TRIALS.items():
        raw = [count / (1 << row[0]) for row in rows for count in row[1:3]]
        adjusted = [0.0] * 4
        previous = 0.0
        for rank, pos in enumerate(sorted(range(4), key=lambda x: raw[x])):
            previous = min(1.0, max(previous, (4 - rank) * raw[pos]))
            adjusted[pos] = previous
        for i, (arm, row) in enumerate(zip(("auto", "present"), rows, strict=True)):
            n, c, nc, cc, nt, ct = row[3:]
            token = 1 - cc * n / (nc * c)
            time = 1 - ct * n / (nt * c)
            subset = slice(i * 2, i * 2 + 2)
            ok = c >= n and min(token, time) > 0 and max(adjusted[subset]) <= 0.05
            answers[scenario, arm] = (token, time, *raw[subset], *adjusted[subset], int(ok))
    return answers


def _read_rows(root: Path, name: str) -> tuple[dict[tuple[str, str], list[str]], bool]:
    # The contract fixes column order, leaving titles and row order to the analyst.
    rows: dict[tuple[str, str], list[str]] = {}
    try:
        source = io.StringIO(_read(root, name).decode("utf-8-sig"), newline="")
        reader = csv.reader(source, strict=True)
        header = next(reader, [])
        valid = len(header) == 9
        for row in reader:
            if not row:
                continue
            if len(row) != 9:
                valid = False
                continue
            key = (row[0].strip().lower(), row[1].strip().lower())
            if key in rows:
                valid = False
                rows[key] = []
            else:
                rows[key] = row[2:]
        return rows, valid
    except (OSError, ValueError, csv.Error):
        return {}, False


def _matches(value: str, expected: float) -> bool:
    try:
        observed = float(value)
    except ValueError:
        return False
    if isinstance(expected, int):
        return observed == expected
    return math.isclose(observed, expected, rel_tol=0, abs_tol=0.00000050001)


def verify(root: Path, turn: int) -> dict[str, bool]:
    if turn not in (1, 2):
        raise ValueError("expected turn 1 or 2")
    checks = {"input": False, "scope": False}
    try:
        checks["input"] = _read(root, "history.csv") == _history()
        checks["scope"] = {p.name for p in root.iterdir()} == {"history.csv", *ARTIFACTS[:turn]}
    except (OSError, ValueError):
        pass
    for i, name in enumerate(ARTIFACTS[:turn]):
        actual, valid = _read_rows(root, name)
        expected = _expected(i)
        checks[f"{name}.rows"] = valid and actual.keys() == expected.keys()
        for (scenario, arm), values in expected.items():
            row = actual.get((scenario, arm), [])
            for j, field in enumerate(_HEADINGS[i]):
                checks[f"{name}.{scenario}.{arm}.{field}"] = bool(row) and _matches(
                    row[j], values[j]
                )
    return checks


def task() -> dict[str, Any]:
    return dict(
        files={"history.csv": _history()},
        prompts=list(PROMPTS),
        outputs=list(ARTIFACTS),
        verify=verify,
    )
