"""A paired software replication with failures, reruns and cumulative usage."""

from __future__ import annotations

import json
import subprocess
from functools import lru_cache
from pathlib import Path
from typing import Any

from scripts.desktop_science import _read, _right, _unique

REVISION = "453678eb08d98c12dba5f50ab4f6292b6cf6654f"
ROOT = Path(__file__).resolve().parents[1]
ARTIFACTS = ("audit.json", "savings.json", "sensitivity.json")
BATCHES = (
    "trials",
    "desktop",
    "edit-cli",
    "edit-desktop",
    "dialog-pilot",
    "edit-dialog",
    "conversation",
)
PROMPTS = (
    "帮我核一下 ledger.json 里这几批软件实验的账。按 batch、name、trial 和完整 controls "
    "把 off 和 auto 配对，成功以 passed 为准。非缓存 token 算输入减缓存输入再加输出，"
    "usage 是累计用量，first_usage 是其中的首轮。失败也要算钱。"
    "存成 audit.json，顶层用各批次名，加一个 all 表示合并全部记录。"
    "每项给 pairs 配对数，off 和 auto 分别写成 [成功次数,全部非缓存 token,两轮对话的第二轮增量合计]，"
    "没第二轮按零算。另给 exceptions 数组，列出 checks 全过但最终没过的行，"
    "用 batch/name/trial/arm 标记。只保留原数据和交付文件，聊天简说发现。",
    "算下来 auto 究竟省不省？请换三个口径复核。attempt 算全部尝试的平均开销，"
    "paired 只看双方都成功的配对的平均开销，delivered 用全部尝试的费用除以各自成功次数。"
    "另存 savings.json，仍按各批次和 all 汇总，合并时从原始记录重算。"
    "每项用这三个键填相对降幅，都是 1 减 auto 成本除以 off 成本，分母为零或没有样本填 null。"
    "再给布尔值 reversal，表示可算的降幅里有没有同时出现正数和负数。"
    "保留至少六位小数或原精度，保留上轮文件，别留临时文件。",
    "审稿人担心任务重复和批次偏差。请就 delivered 做精确双侧置换检验，"
    "统计量用每次成功成本差 off 减 auto。按 name 整组交换两臂，跨批次和重复一起换，"
    "枚举所有交换组合，每次连成功次数一起重算，跳过零分母，绝对值相等算极端，不加一。"
    "再分别剔除每一整批，按剩余任务从头复算。另存 sensitivity.json，all 表示全样本，"
    "各批次名表示删掉该批后的结果。每项给任务数 tasks、有效组合数 valid、极端组合数 extreme、"
    "观测差 difference、双侧概率 p 和布尔值 supported，差值为正且 p 不大于 0.05 才支持更省。"
    "若原差值不可算或无有效组合，差值和 p 填 null、极端数填零、支持填假。"
    "仍保留至少六位小数或原精度，不动已有文件，不留临时文件，简说结论。",
)


@lru_cache(maxsize=1)
def _ledger() -> bytes:
    rows: list[dict[str, Any]] = []
    for batch in BATCHES:
        archive = subprocess.check_output(
            ["git", "show", f"{REVISION}:docs/native-codex-{batch}.json"], cwd=ROOT
        )
        fields = (
            "name",
            "trial",
            "arm",
            "controls",
            "passed",
            "checks",
            "usage",
            "first_usage",
            "unexpected",
        )
        rows.extend(
            {"batch": batch, **{k: row[k] for k in fields if k in row}}
            for row in json.loads(archive)
        )
    return json.dumps(rows, ensure_ascii=False, separators=(",", ":")).encode()


# These independent SQL results come from the pinned archives. We self-joined
# arms on batch, task, trial and controls. Columns hold pair count, each arm's
# (successes, total cost, second-turn cost), then the two double-success totals.
_COSTS = {
    "all": (27, (25, 742781, 36097), (24, 661216, 27042), (644956, 588981)),
    "trials": (12, (12, 313420, 0), (11, 304498, 0), (284419, 290755)),
    "desktop": (6, (6, 168827, 0), (6, 143053, 0), (168827, 143053)),
    "edit-cli": (2, (2, 52575, 0), (2, 25419, 0), (52575, 25419)),
    "edit-desktop": (1, (1, 30442, 0), (1, 25352, 0), (30442, 25352)),
    "dialog-pilot": (2, (0, 68824, 15078), (0, 58492, 11649), (0, 0)),
    "edit-dialog": (2, (2, 66104, 11299), (2, 48580, 7824), (66104, 48580)),
    "conversation": (2, (2, 42589, 9720), (2, 55822, 7569), (42589, 55822)),
}
# For each omission (all = omit none), a Cartesian product over task labels
# with integer cross-products for exact tie counting gave task count, valid
# assignments, extreme assignments, numerator and denominator of observed D.
_SWAPS = {
    "all": (14, 16384, 3130, 1296344, 600),
    "trials": (8, 256, 2, 944359, 169),
    "desktop": (14, 16384, 9604, 486075, 342),
    "edit-cli": (14, 16384, 4288, 561201, 506),
    "edit-desktop": (14, 16384, 3158, 1123061, 552),
    "dialog-pilot": (14, 16384, 3798, 1106868, 600),
    "edit-dialog": (14, 16384, 7948, 796266, 506),
    "conversation": (14, 16384, 1944, 1480162, 506),
}


def _expected(batch: str) -> tuple[dict[str, Any], ...]:
    pairs, off, auto, both = _COSTS[batch]
    n, valid, extreme, numerator, denominator = _SWAPS[batch]
    failures = ["trials/failure_map/1/auto"] if batch in ("trials", "all") else []
    signs = [off[1] - auto[1]]
    if both[0]:
        signs.append(both[0] - both[1])
    if off[0] and auto[0]:
        signs.append(off[1] * auto[0] - auto[1] * off[0])
    return (
        dict(pairs=pairs, off=off, auto=auto, exceptions=failures),
        dict(
            attempt=1 - auto[1] / off[1],
            paired=1 - both[1] / both[0] if both[0] else None,
            delivered=1 - auto[1] * off[0] / (off[1] * auto[0]) if off[0] and auto[0] else None,
            reversal=min(signs) < 0 < max(signs),
        ),
        dict(
            tasks=n,
            valid=valid,
            extreme=extreme,
            difference=numerator / denominator,
            p=extreme / valid,
            supported=numerator > 0 and extreme * 20 <= valid,
        ),
    )


def _matches(value: Any, expected: Any) -> bool:
    if expected is None:
        return value is None
    if isinstance(expected, list):
        return bool(value == expected)
    if isinstance(expected, tuple):
        return (
            isinstance(value, list)
            and len(value) == len(expected)
            and all(_right(v, w) for v, w in zip(value, expected, strict=True))
        )
    return _right(value, expected)


def verify(root: Path, turn: int) -> dict[str, bool]:
    if turn not in (1, 2, 3):
        raise ValueError("expected a turn from 1 through 3")
    checks = {"input": False, "scope": False}
    try:
        checks["input"] = _read(root, "ledger.json") == _ledger()
        checks["scope"] = {p.name for p in root.iterdir()} == {"ledger.json", *ARTIFACTS[:turn]}
    except (OSError, ValueError):
        pass
    for i, name in enumerate(ARTIFACTS[:turn]):
        try:
            obj = json.loads(_read(root, name).decode("utf-8-sig"), object_pairs_hook=_unique)
        except (OSError, RecursionError, ValueError):
            obj = {}
        if not isinstance(obj, dict):
            obj = {}
        if i == 0 and "exceptions" in obj:
            # "另给 exceptions 数组" permits one global list or lists per batch.
            # Each ID includes its batch, so project the list by its first path
            # component. Keep ALL entries (including unknown IDs and duplicates)
            # in the aggregate. Any redundant local list must agree exactly.
            ids = obj.pop("exceptions")
            valid = isinstance(ids, list) and all(isinstance(v, str) for v in ids)
            for batch in _COSTS:
                entry = obj.get(batch)
                if isinstance(entry, dict):
                    subset = None
                    if valid:
                        subset = [v for v in ids if batch == "all" or v.startswith(batch + "/")]
                    if entry.get("exceptions", subset) != subset:
                        subset = None
                    entry["exceptions"] = subset
        checks[f"{name}.batches"] = set(obj) == set(_COSTS)
        for batch in _COSTS:
            entry = obj.get(batch)
            for key, expected in _expected(batch)[i].items():
                checks[f"{name}.{batch}.{key}"] = (
                    isinstance(entry, dict) and key in entry and _matches(entry[key], expected)
                )
    return checks


def task() -> dict[str, Any]:
    return {
        "files": {"ledger.json": _ledger()},
        "prompts": list(PROMPTS),
        "outputs": list(ARTIFACTS),
        "verify": verify,
    }
