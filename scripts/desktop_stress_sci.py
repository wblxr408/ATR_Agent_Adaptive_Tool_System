"""Counterfactual release clocks and serial recovery, not fresh observations.

The pinned capacity replay supplies all measured costs. If the candidate
failed, one sequential retry is charged at the matched baseline's measured
cost and outcome. The second ledger rounds each final duration to whole
milliseconds. Keep the two inputs distinct and never pool their observations.
"""

from __future__ import annotations

import csv
import io
from collections import defaultdict
from fractions import Fraction
from functools import lru_cache
from pathlib import Path
from typing import Any

from scripts.desktop_blind_sci import _table
from scripts.desktop_precision_sci import _accurate, _source
from scripts.desktop_scale_sci import Bill, Pair, _sum, _tails
from scripts.desktop_science import _read

INPUTS = ("timing.csv", "invoice.csv")
ARTIFACTS = ("release.csv", "bill.csv")
CANDIDATES = ("instant", "delayed", "recovery", "queued")
PROMPTS = (
    "我在看批任务该不该加失败回退。timing.csv 是历史实测按百万次串行作业折算的压力回放，数值已折算好，"
    "不是新增试验。instant 即时发布，delayed 可能等到只早一纳秒；recovery 和 queued 分别在这两条路径失败时"
    "按原基准顺序重试一次。表里已合并重试账单，不要再加。和 standard 对比，只取五条路径的 phase、round、case、"
    "controls 四项原值都相同的完整配组，空轮次也算。每成功一批成本按全部尝试合计除以本组 passed 为 1 的次数。"
    "看非缓存 token（input 减 cached 加 output）和 elapsed_ms。对 phase 为 final 的复核、所有阶段合并的 all、"
    "以及从 all 逐个去掉一个 case 的场景，分别做精确单侧置换，统计量是每成功一批的成本差 standard 减候选。"
    "每个候选和基准按 case 整簇交换，跨阶段重复一起动，重算成功分母，跳过零分母。大于等于观测差算极端，不加一。"
    "每场景八项一起做 Holm 校正，两项都更省、校正 p 均不超过 0.001953125 且成功率不降才推荐。"
    "交 release.csv，每行依次写场景（final、all 或剔除的 case 名）、候选、两项降幅（1 减候选成本除以基准成本）、"
    "两项原始 p、两项校正 p、推荐与否（1 或 0）。每对数先非缓存后耗时，首行自定列名，降幅用小数。"
    "非零数至少十位有效数字或原精度，小量别归零。只留原数据和交付表，简说统计支持和实际意义。",
    "财务按整毫秒结算。我另备了 invoice.csv，和上次同源，已按每批最终时长四舍五入。"
    "这次只分析这份表，沿用之前的五方共同支持、八项校正、删一和推荐规则，不能把两张表当独立样本相加。"
    "交 bill.csv，列序和精度照旧，保留原文件与前次交付，不留其他文件。简说哪些建议受计量粒度影响。",
)


@lru_cache(maxsize=2)
def _ledger(rounded: bool) -> bytes:
    data = csv.reader(io.StringIO(_source().decode(), newline=""))
    buf = io.StringIO(newline="")
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(next(data))
    grouped: dict[tuple[str, ...], dict[str, list[str]]] = defaultdict(dict)
    for r in data:
        group = grouped[tuple(r[:4])]
        if r[4] in group:
            raise ValueError("duplicate original")
        group[r[4]] = r[5:]
    for key, group in grouped.items():
        for arm in ("standard", "instant", "delayed"):
            if arm not in group:
                continue
            src = group[arm]
            for policy in (
                [arm, {"instant": "recovery", "delayed": "queued"}[arm]]
                if arm != "standard" and "standard" in group
                else [arm]
            ):
                parts = [src]
                if policy != arm and src[0] == "0":
                    parts.append(group["standard"])
                counters = [sum(int(row[i]) for row in parts) for i in (1, 2, 3)]
                nanoseconds = sum(int(Fraction(row[4]) * 10**6) for row in parts)
                ms, sub = divmod(nanoseconds, 10**6)
                duration = str(ms + int(sub >= 500000)) if rounded else f"{ms}.{sub:06d}"
                writer.writerow([*key, policy, parts[-1][0], *counters, duration])
    return buf.getvalue().encode()


def task() -> dict[str, Any]:
    return dict(
        files={name: _ledger(bool(i)) for i, name in enumerate(INPUTS)},
        prompts=list(PROMPTS),
        outputs=list(ARTIFACTS),
        verify=verify,
    )


_FIELDS = ("net", "time", "net_p", "time_p", "net_holm", "time_holm", "recommend")
_Result = dict[tuple[str, str], tuple[int | Fraction, ...]]


@lru_cache(maxsize=2)
def _expected(rounded: bool) -> _Result:
    indexed: dict[tuple[str, ...], dict[str, Bill]] = defaultdict(dict)
    for r in csv.DictReader(io.StringIO(_ledger(rounded).decode(), newline="")):
        key = r["phase"], r["round"], r["case"], r["controls"]
        gross = int(r["input"]) + int(r["output"])
        ns = Fraction(r["elapsed_ms"]) * 1_000_000
        if ns.denominator != 1 or r["arm"] in indexed[key]:
            raise ValueError("invalid replay observation")
        indexed[key][r["arm"]] = (int(r["passed"]), gross, gross - int(r["cached"]), ns.numerator)
    common = {k: v for k, v in indexed.items() if v.keys() == {"standard", *CANDIDATES}}
    names = sorted({k[2] for k in common})
    result: _Result = {}
    for scope in ["final", "all", *names]:
        estimates = {}
        tails: list[Fraction] = []
        for policy in CANDIDATES:
            groups: dict[str, list[Pair]] = defaultdict(list)
            for (phase, _, case, _), records in common.items():
                if (scope != "final" or phase == "final") and case != scope:
                    groups[case].append((records["standard"], records[policy]))
            base, actual = (
                _sum([p[i] for values in groups.values() for p in values]) for i in (0, 1)
            )
            saving = tuple(1 - Fraction(actual[j] * base[0], base[j] * actual[0]) for j in (2, 3))
            estimates[policy] = (saving, actual[0] >= base[0])
            tails.extend(_tails(groups, base, actual))
        # All eight comparisons form one family even if two paths happen
        # to deliver exactly equal aggregate costs or tie on an endpoint.
        adjusted = [Fraction(0)] * len(tails)
        for i in sorted(range(len(tails)), key=tails.__getitem__):
            adjusted[i] = min(
                Fraction(1), max(max(adjusted), tails[i] * sum(p >= tails[i] for p in tails))
            )
        for i, policy in enumerate(CANDIDATES):
            pair = slice(i * 2, i * 2 + 2)
            gain, ok = estimates[policy]
            keep = ok and min(gain) > 0 and max(adjusted[pair]) <= Fraction(1, 512)
            result[scope, policy] = (*gain, *tails[pair], *adjusted[pair], int(keep))
    return result


def verify(root: Path, turn: int) -> dict[str, bool]:
    if turn not in (1, 2):
        raise ValueError("invalid round")
    score = {"inputs": False, "scope": False}
    try:
        score["inputs"] = all(_read(root, f) == _ledger(bool(i)) for i, f in enumerate(INPUTS))
        score["scope"] = {p.name for p in root.iterdir()} == {*INPUTS, *ARTIFACTS[:turn]}
    except (OSError, ValueError):
        pass
    for i, filename in enumerate(ARTIFACTS[:turn]):
        label = Path(filename).stem
        rows, valid = _table(root, filename)
        reference = _expected(bool(i))
        score[label + ".rows"] = valid and rows.keys() == reference.keys()
        for (scope, policy), values in reference.items():
            actual = rows.get((scope, policy))
            for j, field in enumerate(_FIELDS):
                score[f"{label}.{scope}.{policy}.{field}"] = bool(
                    actual and _accurate(actual[j], values[j])
                )
    return score
