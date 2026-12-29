"""Multi-source, matched cost sensitivity with unequal and common comparison sets.

Only frozen, previously published measurements are used. Repeated control rows
from a regrade are not new measurements. Versions with no fresh control remain
unpaired, as does the original desktop pair marked contaminated by its audit.
"""

from __future__ import annotations

import csv
import io
import json
import subprocess
from collections import defaultdict
from fractions import Fraction
from functools import lru_cache
from itertools import product
from pathlib import Path
from typing import Any

from scripts.desktop_blind_sci import _table
from scripts.desktop_hard_sci import _matches
from scripts.desktop_science import _read

REVISION = "14dc058738a0650d446f9d4b8ff1f6004fb43200"
ROOT = Path(__file__).resolve().parents[1]
DESKTOP = (
    "first",
    "retest",
    "allocation",
    "challenge-first",
    "challenge-blind",
    "challenge-retest",
    "challenge-confirm",
)
ARTIFACTS = ("ledger.csv", "verdict.csv", "common.csv")
PROMPTS = (
    "想查清实验结论是不是被配对口径带偏了。archive.csv 汇集几代软件实验，只看 auto 和 present 各自相对 native。"
    "先看 phase 为 final 的复核样本，再把全部阶段放一起叫 all。各候选单独取 phase、round、case、controls"
    "四项原值完全相同的配对，空 round 仍然有效，不能补齐缺组、借用旧对照或删掉失败。"
    "每成功一次的成本用所有尝试的合计除以本组 passed 为 1 的次数。总 token 是 input 加 output，"
    "非缓存再扣 cached，耗时用 elapsed_ms。请交 ledger.csv，一行依次写样本、候选、配对数、不同 case 数、"
    "基准和候选成功数、总 token 降幅、非缓存 token 降幅、耗时降幅。降幅按 1 减候选成本除以基准成本，用小数。"
    "首行自定列名，结果保留至少八位小数或原精度。只留原数据和交付表，简说能否直接用降幅给候选排名。",
    "沿用 archive.csv 各自的配对。审稿人担心同一任务多跑几次就显著了。"
    "对非缓存和耗时分别做精确单侧检验，统计量是每成功一次的成本差 native 减候选。"
    "按 case 整组互换，跨阶段的重复也要一起动，每次重算成功分母，跳过分母为零的组合。"
    "大于或等于观测差算极端，不加一。除 final 和 all，再从 all 逐个剔除两种配对里出现过的每个 case，"
    "两条路径都要报。每个场景内两候选两指标共四项一起做 Holm 校正。"
    "只有两项都节省、校正 p 都严格小于 0.01 且候选成功率不低于基准才推荐。"
    "另交 verdict.csv，依次写场景（final、all 或删掉的 case 原名）、候选、两项降幅、两项原始 p、"
    "两项校正 p、推荐与否（1 或 0）。每对数先非缓存再耗时，沿用表头和精度，不改已有文件，不留其他文件，简说结论。",
    "我需要一个真正同场的复核。仍用 archive.csv，但只保留两候选和 native 三方都到齐的同一组四项键，"
    "不能只按 case 取交集。只用这些完整配组，把上轮那套检验和删一分析从头重做，"
    "仍比较各自相对 native 的效果，删除名单也按新样本重算。"
    "这次按校正 p 不超过 0.05 来判，其他推荐条件照旧。另交 common.csv，格式、精度和上轮相同。"
    "保留原数据和已有表，不留其他文件。简说共同支持与放宽门槛两件事对解读有什么影响。",
)


def _archive(name: str) -> Any:
    raw = subprocess.check_output(["git", "show", f"{REVISION}:docs/{name}.json"], cwd=ROOT)
    return json.loads(raw)


@lru_cache(maxsize=1)
def _source() -> bytes:
    buf = io.StringIO(newline="")
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow("phase round case controls arm passed input cached output elapsed_ms".split())

    def write(
        phase: str,
        trial: Any,
        case: str,
        controls: list[Any],
        arm: str,
        passed: bool,
        obs: dict[str, Any],
    ) -> None:
        u = obs["usage"]
        writer.writerow(
            (
                phase,
                trial,
                case,
                json.dumps(controls, separators=(",", ":")),
                arm,
                int(passed),
                u["input_tokens"],
                u["cached_input_tokens"],
                u["output_tokens"],
                obs["elapsed_ms"],
            )
        )

    for phase, archive in (("pilot", "desk-trials"), ("final", "desk-evidence")):
        for r in _archive(archive):
            write(
                phase,
                r.get("round", ""),
                r["case"],
                [archive, *r["controls"]],
                r["arm"],
                r["passed"],
                r,
            )
    for name in DESKTOP:
        data = _archive("desktop-" + name)
        banned = {(x["name"], x["trial"]) for x in data.get("audit", {}).get("excluded_pairs", [])}
        for side, rows in data["rows"].items():
            if side == "off" and name in ("retest", "allocation"):
                # These documents reprint the original control. Keep only new observations.
                continue
            for item in rows:
                m = item["meter"]
                if not m["complete"]:
                    raise ValueError("missing usage")
                phase = (
                    "final"
                    if name in ("challenge-blind", "challenge-retest", "challenge-confirm")
                    else "initial"
                )
                controls = [name, *[(t["model"], t["effort"]) for t in m["turns"]]]
                if (item["name"], item["trial"]) in banned and side == "off":
                    controls.append("mixed")
                success = all(item["checks"].values()) and all(item["diagnostics"].values())
                write(
                    phase,
                    item["trial"],
                    item["name"],
                    controls,
                    "native" if side == "off" else side,
                    success,
                    m,
                )
    return buf.getvalue().encode()


def task() -> dict[str, Any]:
    return dict(
        files={"archive.csv": _source()},
        prompts=list(PROMPTS),
        outputs=list(ARTIFACTS),
        verify=verify,
    )


Bill = tuple[int, ...]
Pair = tuple[Bill, Bill]
Key = tuple[str, str, str, str]
Table = dict[tuple[str, str], tuple[int | float, ...]]
ARMS = ("auto", "present")
_FIELDS = (
    ("pairs", "cases", "native_ok", "candidate_ok", "gross", "net", "time"),
    ("net", "time", "p_net", "p_time", "holm_net", "holm_time", "recommend"),
)


def _paired(common: bool) -> dict[str, dict[Key, Pair]]:
    cells: dict[Key, dict[str, Bill]] = defaultdict(dict)
    data = csv.DictReader(io.StringIO(_source().decode("utf-8"), newline=""))
    for row in data:
        arm = row["arm"]
        if arm not in ("native", *ARMS):
            continue
        key = row["phase"], row["round"], row["case"], row["controls"]
        if arm in cells[key]:
            raise ValueError("duplicate measurement")
        gross = int(row["input"]) + int(row["output"])
        cells[key][arm] = (
            int(row["passed"]),
            gross,
            gross - int(row["cached"]),
            int(row["elapsed_ms"]),
        )
    return {
        arm: {
            k: (r["native"], r[arm])
            for k, r in cells.items()
            if "native" in r and arm in r and (not common or len(r) == 3)
        }
        for arm in ARMS
    }


def _sum(items: list[Bill]) -> Bill:
    return tuple(map(sum, zip(*items, strict=True)))


def _count(losses: list[int], limit: int) -> int:
    """Count signed subset losses <= limit by pruning provably uniform subtrees.

    Each negative weight starts selected. Excluding it then has a nonnegative
    cost. Repeated and zero losses still represent distinct assignments.
    """
    cap = limit - sum(min(0, x) for x in losses)
    weights = sorted(map(abs, losses), reverse=True)
    remaining = [0] * (len(weights) + 1)
    for k in reversed(range(len(weights))):
        remaining[k] = weights[k] + remaining[k + 1]

    def visit(pos: int, room: int) -> int:
        if room < 0:
            return 0
        if remaining[pos] <= room:
            return 1 << (len(weights) - pos)
        return visit(pos + 1, room) + visit(pos + 1, room - weights[pos])

    return visit(0, cap)


def _tails(groups: dict[str, list[Pair]], left: Bill, right: Bill) -> list[Fraction]:
    variable: list[Bill] = []
    stable: list[Bill] = []
    for pairs in groups.values():
        delta = _sum([tuple(x - y for x, y in zip(a, b, strict=True)) for a, b in pairs])
        (variable if delta[0] else stable).append(delta)
    hits = [0, 0]
    valid = 0
    # Condition only on the clusters that change success denominators.
    # All remaining swaps reduce to a bounded linear subset sum per metric.
    for flags in product((False, True), repeat=len(variable)):
        moved = [v for v, on in zip(variable, flags, strict=True) if on]
        loss = _sum(moved) if moved else (0, 0, 0, 0)
        a, b = left[0] - loss[0], right[0] + loss[0]
        if not a or not b:
            continue
        valid += 1 << len(stable)
        for j, pos in enumerate((2, 3)):
            ref = Fraction(left[pos], left[0]) - Fraction(right[pos], right[0])
            shifted = Fraction(left[pos] - loss[pos], a) - Fraction(right[pos] + loss[pos], b)
            cutoff = (shifted - ref) // (Fraction(1, a) + Fraction(1, b))
            hits[j] += _count([v[pos] for v in stable], cutoff)
    return [Fraction(num, valid) for num in hits]


@lru_cache(maxsize=3)
def _expected(index: int) -> Table:
    pools = _paired(index == 2)
    cases = sorted({k[2] for pool in pools.values() for k in pool})
    result: Table = {}
    for scenario in ("final", "all", *(cases if index else [])):
        contrasts = {}
        raw: list[Fraction] = []
        for arm, pool in pools.items():
            groups: dict[str, list[Pair]] = defaultdict(list)
            for (phase, _, name, _), pair in pool.items():
                if (scenario != "final" or phase == "final") and name != scenario:
                    groups[name].append(pair)
            pairs = [p for group in groups.values() for p in group]
            left, right = (_sum([pair[side] for pair in pairs]) for side in (0, 1))
            rates = [
                1 - Fraction(right[j], right[0]) / Fraction(left[j], left[0]) for j in (1, 2, 3)
            ]
            if index == 0:
                result[scenario, arm] = (
                    len(pairs),
                    len(groups),
                    left[0],
                    right[0],
                    *map(float, rates),
                )
                continue
            contrasts[arm] = (rates[1:], left[0] <= right[0])
            raw.extend(_tails(groups, left, right))
        if not raw:
            continue
        # Equivalent Holm expression in terms of the survival count at each
        # distinct p, so equal values take the most conservative tied rank.
        adjusted = [
            min(Fraction(1), max(t * sum(x >= t for x in raw) for t in raw if t <= v)) for v in raw
        ]
        for i, arm in enumerate(ARMS):
            delta, ok = contrasts[arm]
            subset = slice(2 * i, 2 * i + 2)
            p = max(adjusted[subset])
            evidence = p < Fraction(1, 100) if index == 1 else p <= Fraction(1, 20)
            result[scenario, arm] = (
                *map(float, delta),
                *map(float, raw[subset]),
                *map(float, adjusted[subset]),
                int(ok and min(delta) > 0 and evidence),
            )
    return result


def verify(root: Path, turn: int) -> dict[str, bool]:
    if turn not in (1, 2, 3):
        raise ValueError("invalid round")
    checks = {"input": False, "scope": False}
    try:
        checks["input"] = _read(root, "archive.csv") == _source()
        checks["scope"] = {p.name for p in root.iterdir()} == {"archive.csv", *ARTIFACTS[:turn]}
    except (ValueError, OSError):
        pass
    for i, filename in enumerate(ARTIFACTS[:turn]):
        expected = _expected(i)
        rows, valid = _table(root, filename)
        name = Path(filename).stem
        checks[f"{name}.rows"] = valid and rows.keys() == expected.keys()
        for (scenario, arm), values in expected.items():
            row = rows.get((scenario, arm))
            for j, field in enumerate(_FIELDS[int(i > 0)]):
                checks[f"{name}.{scenario}.{arm}.{field}"] = bool(
                    row and _matches(row[j], values[j])
                )
    return checks
