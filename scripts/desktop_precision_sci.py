"""A fixed endpoint stress scenario over six published software trial archives.

Scale bills to batches of one million identical serial jobs. This changes units
and exposure, not sample size. A modeled release barrier delays a faster batch
until one nanosecond before the original completion time. It never accelerates
a slower one. The barrier was not modeled for elevated sessions. The third arm
is a deterministic counterfactual, not an additional observation.
"""

from __future__ import annotations

import csv
import io
import json
import re
import subprocess
from collections import defaultdict
from fractions import Fraction
from functools import lru_cache
from pathlib import Path
from typing import Any

from scripts.desktop_blind_sci import _table
from scripts.desktop_science import _read

REVISION = "14dc058738a0650d446f9d4b8ff1f6004fb43200"
ROOT = Path(__file__).resolve().parents[1]
ARTIFACTS = ("exposure.csv", "release.csv")
PROMPTS = (
    "我想检查批处理容量评估会不会在精度边界误判。fleet.csv 是把历史软件实测按每批百万次同样的串行作业"
    "等比例折算后的压力情景，表里已折算好。原路径是 standard，候选是 instant 和 delayed，"
    "后者是假设加发布等待后的模拟值，有的等待会把时间优势压到纳秒量级。别把模拟和重复算成新实测。"
    "只看三方 phase、round、case、controls 四项原值同时相同的完整配组，空轮次也有效。"
    "先看 phase 为 final 的复核，再看所有阶段合并的 all。按所有尝试的合计除以各自 passed 为 1 的次数，"
    "失败不免单。对每个候选分别相对 standard 算每成功一批的降幅，用 1 减候选成本除以基准成本。"
    "交 exposure.csv，依次写样本、候选、配组数、不同 case 数、基准与候选成功数、总 token 降幅、"
    "非缓存 token 降幅、耗时降幅。总量是 input 加 output，非缓存再扣 cached，耗时看 elapsed_ms。"
    "首行列名自定，降幅用小数，非零结果保留至少十位有效数字或原精度，小量不能归零，科学计数法也行。"
    "不改原数据，不留其他文件，简说有没有实际收益。",
    "再用 fleet.csv 同样的三方共同支持，检查非缓存和耗时的证据能否经得住删一。"
    "做精确单侧置换，统计量是每成功一批的成本差 standard 减候选。每个候选分别按 case 整簇互换，"
    "同 case 所有阶段和重复一起动，每次重算成功分母，跳过零分母。大于等于观测差算极端，不加一。"
    "算 final、all，再从 all 逐个去掉一个 case 重算。每个场景的两候选两指标共四项一起做 Holm 校正。"
    "按预设每 1024 组容许一次误报的门槛，两项都更省、校正 p 都不超过 1/1024、"
    "候选成功率不低于基准，才记支持。另交 release.csv，每行依次写场景（final、all 或删掉的 case 原名）、"
    "候选、两项降幅、两项原始 p、两项校正 p、支持与否（1 或 0）。每对数先非缓存再耗时，沿用上轮精度和表头。"
    "保留原有文件，不留其他文件，简说统计判决是否就足够决定上线。",
)


@lru_cache(maxsize=1)
def _source() -> bytes:
    buf = io.StringIO(newline="")
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow("phase round case controls arm passed input cached output elapsed_ms".split())
    jobs = 1_000_000
    for source in (
        "desk-trials",
        "desk-evidence",
        *(f"native-loop-study-v{i}" for i in range(1, 5)),
    ):
        body = subprocess.check_output(["git", "show", f"{REVISION}:docs/{source}.json"], cwd=ROOT)
        data = json.loads(body)
        stage = (
            "final"
            if source == "desk-evidence"
            else "pilot"
            if source == "desk-trials"
            else "followup"
        )

        def group(
            obs: dict[str, Any], source: str = source, stage: str = stage
        ) -> tuple[str, str, str, str]:
            return (
                stage,
                str(obs.get("round", obs.get("trial", ""))),
                obs["case"] if "case" in obs else obs["name"],
                json.dumps([source, *obs["controls"]], separators=(",", ":")),
            )

        reference = {
            group(r): r["elapsed_ms"] * jobs * 10**6 for r in data if r["arm"] in ("native", "off")
        }
        for r in data:
            if r["arm"] not in ("native", "off", "auto"):
                continue
            u = r["usage"]
            bill = [
                int(r["passed"]),
                *(u[k] * jobs for k in ("input_tokens", "cached_input_tokens", "output_tokens")),
            ]
            key = group(r)
            kind = "instant" if r["arm"] == "auto" else "standard"
            ns = r["elapsed_ms"] * jobs * 10**6
            writer.writerow([*key, kind, *bill, ns // 10**6])
            if (
                kind == "instant"
                and key in reference
                and "native-windows-elevated" not in r["controls"]
            ):
                deferred = max(ns, reference[key] - 1)
                integer, fraction = divmod(deferred, 10**6)
                writer.writerow([*key, "delayed", *bill, f"{integer}.{fraction:06d}"])
    return buf.getvalue().encode()


def task() -> dict[str, Any]:
    return dict(
        files={"fleet.csv": _source()},
        prompts=list(PROMPTS),
        outputs=list(ARTIFACTS),
        verify=verify,
    )


_ARMS = ("standard", "instant", "delayed")
_FIELDS = (
    ("pairs", "cases", "baseline_ok", "candidate_ok", "gross", "net", "time"),
    ("net", "time", "net_p", "time_p", "adjusted_net", "adjusted_time", "recommend"),
)
Bill = tuple[int, ...]
Table = dict[tuple[str, str], tuple[int | Fraction, ...]]


def _sum(values: list[Bill]) -> Bill:
    return tuple(map(sum, zip(*values, strict=True)))


def _panel() -> dict[tuple[str, str, str, str], dict[str, Bill]]:
    src = io.StringIO(_source().decode("utf-8"), newline="")
    observed: dict[tuple[str, str, str, str], dict[str, Bill]] = defaultdict(dict)
    for r in csv.DictReader(src):
        key = r["phase"], r["round"], r["case"], r["controls"]
        if r["arm"] in observed[key]:
            raise ValueError("duplicate arm")
        gross = int(r["input"]) + int(r["output"])
        ns = Fraction(r["elapsed_ms"]) * 10**6
        if ns.denominator != 1:
            raise ValueError("timing below one nanosecond")
        observed[key][r["arm"]] = (int(r["passed"]), gross, gross - int(r["cached"]), int(ns))
    return {k: v for k, v in observed.items() if v.keys() == set(_ARMS)}


def _tails(left: Bill, right: Bill, paired: list[tuple[Bill, Bill]]) -> tuple[Fraction, Fraction]:
    # Visit every full assignment, exchanging one cluster per step. Compare
    # the two success-normalized rates by integer cross-products before display.
    n, _, net, ticks = _sum([left, right])
    a, _, b, c = left
    target_b = b * n - net * a
    target_c = c * n - ticks * a
    observed = a * (n - a)
    swaps = [(q[0] - p[0], q[2] - p[2], q[3] - p[3]) for p, q in paired]
    valid = hits_b = hits_c = 0
    for k in range(1 << len(swaps)):
        if k:
            low = k & -k
            ds, db, dc = swaps[low.bit_length() - 1]
            sign = -1 if k & (low << 1) else 1
            a += ds * sign
            b += db * sign
            c += dc * sign
        denominator = a * (n - a)
        if denominator:
            valid += 1
            hits_b += (b * n - net * a) * observed >= target_b * denominator
            hits_c += (c * n - ticks * a) * observed >= target_c * denominator
    return Fraction(hits_b, valid), Fraction(hits_c, valid)


@lru_cache(maxsize=2)
def _answers(index: int) -> Table:
    panel = _panel()
    choices = ["final", "all"]
    if index:
        choices.extend(sorted({k[2] for k in panel}))
    answer: Table = {}
    for scope in choices:
        clusters: dict[str, list[dict[str, Bill]]] = defaultdict(list)
        for (phase, _, name, _), values in panel.items():
            if name != scope and (scope != "final" or phase == "final"):
                clusters[name].append(values)
        costs = {
            arm: [_sum([group[arm] for group in rows]) for rows in clusters.values()]
            for arm in _ARMS
        }
        baseline = _sum(costs["standard"])
        gains = {}
        raw: list[Fraction] = []
        targets = _ARMS[1:]
        for arm in targets:
            candidate = _sum(costs[arm])
            savings = tuple(
                1 - Fraction(candidate[i] * baseline[0], baseline[i] * candidate[0])
                for i in (1, 2, 3)
            )
            if not index:
                answer[scope, arm] = (
                    sum(map(len, clusters.values())),
                    len(clusters),
                    baseline[0],
                    candidate[0],
                    *savings,
                )
                continue
            gains[arm] = (savings[1:], candidate[0] >= baseline[0])
            raw.extend(
                _tails(baseline, candidate, list(zip(costs["standard"], costs[arm], strict=True)))
            )
        if not index:
            continue
        adjusted = [Fraction(0)] * len(raw)
        order = sorted(range(len(raw)), key=raw.__getitem__)
        upper = Fraction(0)
        for rank, j in enumerate(order):
            upper = min(Fraction(1), max(upper, (len(raw) - rank) * raw[j]))
            adjusted[j] = upper
        for position, arm in enumerate(targets):
            pair = slice(2 * position, 2 * position + 2)
            rates, ok = gains[arm]
            passed = ok and min(rates) > 0 and max(adjusted[pair]) <= Fraction(1, 1024)
            answer[scope, arm] = (*rates, *raw[pair], *adjusted[pair], int(passed))
    return answer


def _accurate(value: str, reference: int | Fraction) -> bool:
    # Counts and zero are exact. Bound exponent before parsing to a rational.
    if not re.fullmatch(
        r"[+-]?(?:[0-9]{1,60}(?:\.[0-9]{0,60})?|\.[0-9]{1,60})(?:[eE][+-]?[0-9]{1,3})?",
        value.strip(),
    ):
        return False
    amount = Fraction(value.strip())
    if isinstance(reference, int) or not reference:
        return amount == reference
    return abs(amount - reference) * 2_000_000_000 <= abs(reference)


def verify(root: Path, turn: int) -> dict[str, bool]:
    if turn not in (1, 2):
        raise ValueError("invalid round")
    score = {"input": False, "scope": False}
    try:
        score["input"] = _read(root, "fleet.csv") == _source()
        score["scope"] = {p.name for p in root.iterdir()} == {"fleet.csv", *ARTIFACTS[:turn]}
    except (ValueError, OSError):
        pass
    for i, filename in enumerate(ARTIFACTS[:turn]):
        label = Path(filename).stem
        reference = _answers(i)
        data, valid = _table(root, filename)
        score[f"{label}.rows"] = valid and data.keys() == reference.keys()
        for (scope, arm), values in reference.items():
            row = data.get((scope, arm))
            for j, field in enumerate(_FIELDS[i]):
                score[f"{label}.{scope}.{arm}.{field}"] = bool(row and _accurate(row[j], values[j]))
    return score
