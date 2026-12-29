"""Cluster-aware software experiment for a three-turn desktop study."""

from __future__ import annotations

import csv
import io
import json
import math
import os
import stat
import subprocess
from functools import lru_cache
from pathlib import Path
from typing import Any

REVISION = "453678eb08d98c12dba5f50ab4f6292b6cf6654f"
ROOT = Path(__file__).resolve().parents[1]
ARTIFACTS = ("totals.json", "inference.json", "stability.json")

PROMPTS = (
    "帮我复核 runs.csv 里两批软件实验。A 和 B 都在同一批任务上比较 off 和 auto，trial 是重复。"
    "先看省了多少非缓存 token 和耗时。每次用量按 input 减 cached 再加 output，耗时取 elapsed_ms。"
    "同任务的重复先求和，整体降幅用两臂总数算，正值表示 auto 更省，降幅用小数。"
    "把明细存成 totals.json。顶层用 A_tokens、A_ms、B_tokens、B_ms 四个键，"
    "每项有 tasks、off、auto、saving。tasks 以任务名为键，值是 [off 合计,auto 合计]，"
    "另外三项填全体的两个总数和降幅。数字至少保留六位小数或原精度。只留下交付文件，聊天简说结论。",
    "现在判断这些改善是否显著。对每个任务取 off 合计减 auto 合计，记作 d。"
    "按任务做精确双侧符号翻转检验，统计量取 d 的和除以 d 的平方和的平方根。"
    "同一任务在四个对比中同步换号，枚举全部组合，平局计入尾部，不额外加一。"
    "把四个对比作为一族，用单步 maxT 校正。把结果另存 inference.json，沿用四个顶层键，"
    "每项写 statistic、raw_p、adjusted_p 和 significant。统计量带符号，显著按校正后 p 不大于 0.05 判，"
    "用布尔值，数值至少保留六位小数。保留先前交付，别留临时文件。",
    "审稿人担心少数任务主导结论。请逐一剔除整个任务，每次从完整样本出发，两批实验一起删，"
    "重算总量降幅和上轮的精确校正检验，连分母和翻转空间都要更新。"
    "另存 stability.json，沿用四个顶层键。每项的 drops 以被剔除的任务名为键，值为 [降幅,校正后 p]，"
    "再给 min_saving、max_saving、always_positive、always_significant，后两项用布尔值表示每次删一后"
    "是否都严格节省、是否都校正显著。仍用小数、至少六位精度。保留前面的文件，不留临时文件，简说结论。",
)


@lru_cache(maxsize=1)
def _runs() -> bytes:
    csv_file = io.StringIO(newline="")
    writer = csv.writer(csv_file, lineterminator="\n")
    writer.writerow(
        ("task", "experiment", "trial", "arm", "input", "cached", "output", "elapsed_ms")
    )
    for label, study in (("A", "hook"), ("B", "evidence")):
        rows = json.loads(
            subprocess.check_output(
                ["git", "show", f"{REVISION}:docs/native-codex-{study}.json"], cwd=ROOT
            )
        )
        for r in rows:
            u = r["usage"]
            writer.writerow(
                (
                    r["name"],
                    label,
                    r["trial"],
                    r["arm"],
                    u["input_tokens"],
                    u["cached_input_tokens"],
                    u["output_tokens"],
                    r["elapsed_ms"],
                )
            )
    return csv_file.getvalue().encode("utf8")


# Frozen independently from the runtime. SQL grouped the two arms on (experiment,
# task). For exact two-sided tails we enumerated the complete sign space and
# cross-multiplied squared integer sums to count ties without floating point.
# The regression reconstructs all outputs with a separate Gray-code algorithm.
_IDS = (
    "billing",
    "cost_patch",
    "failure_cost",
    "failure_map",
    "gate",
    "latency",
    "paired",
    "receipt",
    "release_study",
    "replication",
    "review",
    "timing_report",
)
_PAIRS = {
    "A_tokens": [
        (49441, 54385),
        (43177, 54316),
        (37230, 46327),
        (27852, 30511),
        (42362, 44956),
        (48911, 36206),
        (42877, 46944),
        (54578, 47188),
        (39504, 26592),
        (54515, 46997),
        (62811, 52697),
        (40730, 32422),
    ],
    "A_ms": [
        (85297, 78280),
        (122515, 111234),
        (74968, 39343),
        (119672, 55750),
        (115610, 115360),
        (134235, 78501),
        (127266, 101657),
        (132485, 145516),
        (73671, 45296),
        (110469, 39796),
        (106249, 90406),
        (88031, 96625),
    ],
    "B_tokens": [
        (40489, 38551),
        (52923, 37501),
        (48010, 40117),
        (38750, 21648),
        (52320, 50319),
        (38471, 28577),
        (30410, 40755),
        (29481, 52885),
        (51966, 30824),
        (30037, 19732),
        (25785, 52184),
        (42809, 35754),
    ],
    "B_ms": [
        (72421, 53359),
        (94516, 93203),
        (65594, 33047),
        (100641, 61766),
        (65125, 58469),
        (78687, 45187),
        (65421, 40860),
        (76469, 58486),
        (91046, 35344),
        (68953, 37422),
        (72297, 54078),
        (100813, 77125),
    ],
}
_FULL = {
    "A_tokens": (0.8277847106804729, 1730, 3490),
    "A_ms": (2.34438670893181, 42, 200),
    "B_tokens": (0.6330109286161961, 2216, 3832),
    "B_ms": (3.033518306859985, 2, 4),
}
_DROPS = {
    "A_tokens": (1530, 1112, 1272, 1678, 1632, 2038, 1554, 1912, 2004, 1966, 1970, 1968),
    "A_ms": (108, 138, 180, 192, 94, 202, 166, 58, 182, 178, 146, 72),
    "B_tokens": (1912, 2022, 1970, 2040, 1944, 2034, 1708, 1206, 2046, 2030, 1048, 1994),
    "B_ms": (6, 2, 4, 6, 4, 4, 6, 4, 4, 4, 4, 4),
}


def _expected(key: str) -> list[dict[str, Any]]:
    rows = _PAIRS[key]
    left = sum(a for a, b in rows)
    right = sum(b for a, b in rows)
    total = dict(
        tasks=dict(zip(_IDS, rows, strict=True)), off=left, auto=right, saving=(left - right) / left
    )
    t, r, p = _FULL[key]
    inference = dict(statistic=t, raw_p=r / 4096, adjusted_p=p / 4096, significant=p / 4096 <= 0.05)
    drop = {
        task: (1 - (right - b) / (left - a), n / 2048)
        for task, (a, b), n in zip(_IDS, rows, _DROPS[key], strict=True)
    }
    rates, pvalues = zip(*drop.values(), strict=True)
    stable = dict(
        drops=drop,
        min_saving=min(rates),
        max_saving=max(rates),
        always_positive=min(rates) > 0,
        always_significant=max(pvalues) <= 0.05,
    )
    return [total, inference, stable]


def _right(value: Any, expected: Any) -> bool:
    if type(expected) is bool:
        return value is expected
    if isinstance(expected, dict):
        return (
            isinstance(value, dict)
            and set(value) == set(expected)
            and all(_right(value[k], v) for k, v in expected.items())
        )
    if isinstance(expected, tuple):
        return (
            isinstance(value, list)
            and len(value) == 2
            and all(_right(a, b) for a, b in zip(value, expected, strict=True))
        )
    if type(value) not in (int, float) or not abs(value) < 1e10:
        return False
    if type(expected) is int:
        return bool(value == expected)
    return math.isclose(value, expected, rel_tol=0, abs_tol=0.00000050001)


def _read(root: Path, name: str) -> bytes:
    path = root / name
    if root.is_symlink() or root.is_junction() or path.is_symlink() or path.is_junction():
        raise ValueError("link")
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 131072:
        raise ValueError("not a regular scoped artifact")
    with path.open("rb") as stream:
        if not os.path.samestat(info, os.fstat(stream.fileno())):
            raise ValueError("file changed")
        data = stream.read(131073)
    if len(data) != info.st_size:
        raise ValueError("file changed")
    return data


def _unique(entries: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(entries)
    if len(entries) != len(result):
        raise ValueError("duplicate key")
    return result


def verify(root: Path, turn: int) -> dict[str, bool]:
    if turn not in (1, 2, 3):
        raise ValueError("expected a turn from 1 through 3")
    checks = {"input": False, "scope": False}
    try:
        checks["input"] = _read(root, "runs.csv") == _runs()
        checks["scope"] = {p.name for p in root.iterdir()} == {"runs.csv", *ARTIFACTS[:turn]}
    except (OSError, ValueError):
        pass
    for i, name in enumerate(ARTIFACTS[:turn]):
        try:
            artifact = json.loads(_read(root, name).decode("utf-8-sig"), object_pairs_hook=_unique)
        except (ValueError, RecursionError, OSError):
            artifact = {}
        if not isinstance(artifact, dict):
            artifact = {}
        checks[f"{name}.contrasts"] = set(artifact) == set(_PAIRS)
        for key in _PAIRS:
            obj = artifact.get(key)
            for field, expected in _expected(key)[i].items():
                checks[f"{name}.{key}.{field}"] = isinstance(obj, dict) and _right(
                    obj.get(field), expected
                )
    return checks


def task() -> dict[str, Any]:
    return {
        "files": {"runs.csv": _runs()},
        "prompts": list(PROMPTS),
        "outputs": list(ARTIFACTS),
        "verify": verify,
    }
