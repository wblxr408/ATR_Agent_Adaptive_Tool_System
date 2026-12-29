"""Fixed routing policies replayed over archived observations.

The two selective policies use exactly one archived measurement per job.
Equal measurements are legitimate ties, not independent repetitions.
No duration or usage is simulated. Limited assistance denotes the recorded
presentation-only batch path or the actual withheld-feature desktop arm.
"""

from __future__ import annotations

import csv
import io
import json
import subprocess
from collections import defaultdict
from fractions import Fraction
from functools import lru_cache
from pathlib import Path
from typing import Any

from scripts.desktop_blind_sci import _table
from scripts.desktop_precision_sci import _accurate
from scripts.desktop_scale_sci import Bill, Pair, _sum, _tails
from scripts.desktop_science import _read

ROOT = Path(__file__).resolve().parents[1]
REVISION = "eb1e3d867e98fc15aba73477b226cece79d85f9b"
ARTIFACTS = ("selection.csv", "coverage.csv")
PROMPTS = (
    "帮我决定软件流水线该怎么分流。routes.csv 用历史实测回放四种策略，full 全开，batch 只对批处理开，"
    "dialog 只对桌面对话开，limited 是有记录的有限辅助（批处理只展示或桌面少一个功能）。"
    "未启用的任务沿用原始基准，出现相同成本很正常。这是策略回放，不是新增独立试验。"
    "每种策略单独和 plain 按 phase、round、case、controls 原值完全配对，空轮次也有效，别借用缺失对照。"
    "成本用全部尝试的合计除以各自 passed 为 1 的次数，失败也花钱。看非缓存 token（input 减 cached 加 output）和 elapsed_ms。"
    "先看 phase 为 final 的样本、再看所有阶段合并的 all，再从 all 逐个删掉四种配对出现过的每个 case，每次四种都重算。"
    "做精确单侧置换，统计量用单位成功成本差 plain 减候选。按 case 整簇交换两组，跨阶段重复一起动，"
    "每次重算成功分母，跳过零分母。大于等于观测差算极端，不加一。每场景八项一起 Holm 校正。"
    "两指标都更省、校正 p 都严格小于 0.015625 且成功率不降才推荐。"
    "交 selection.csv，依次写场景（final、all 或删掉的 case 名）、候选、两项降幅（1 减候选成本除以基准成本）、"
    "两项原始 p、两项校正 p、推荐与否（1 或 0）。每对数先非缓存再耗时。首行自定列名，"
    "降幅用小数，非零数至少十位有效数字或原精度。只留原数据和交付表，简说哪些结论稳健。",
    "有限辅助只覆盖了一部分，不能按上一张表直接排名。回到 routes.csv，严格限于五条路径的四项键全都相同的共同支持，"
    "不能只按 case 名交集。用这批数据重做前面的全部检验、八项校正和推荐，"
    "删一名单也要换成共同样本中实际保留的 case。另交 coverage.csv，口径、阈值、列序和精度不变。"
    "保留原文件和上轮交付，不留其他文件。说说覆盖改变后哪些建议还成立，并说明回放的局限。",
)


def _archive(name: str) -> Any:
    return json.loads(
        subprocess.check_output(["git", "show", f"{REVISION}:docs/{name}.json"], cwd=ROOT)
    )


@lru_cache(maxsize=1)
def _source() -> bytes:
    buf = io.StringIO(newline="")
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow("phase round case controls arm passed input cached output elapsed_ms".split())

    def emit(key: tuple[Any, ...], kind: str, arm: str, passed: bool, m: dict[str, Any]) -> None:
        u = m["usage"]
        labels = [arm]
        if arm == "full":
            labels.append(kind)
        elif arm == "plain":
            labels.append("batch" if kind == "dialog" else "dialog")
        for label in labels:
            writer.writerow(
                [
                    *key,
                    label,
                    int(passed),
                    u["input_tokens"],
                    u["cached_input_tokens"],
                    u["output_tokens"],
                    m["elapsed_ms"],
                ]
            )

    for phase, name in (("pilot", "desk-trials"), ("final", "desk-evidence")):
        for r in _archive(name):
            arm = {"native": "plain", "auto": "full", "present": "limited"}.get(r["arm"])
            if arm:
                key = (phase, r.get("round", ""), r["case"], json.dumps([name, *r["controls"]]))
                emit(key, "batch", arm, r["passed"], r)
    for label in (
        "first",
        "workflows-main",
        "workflows-precision",
        "workflows-repeat",
        "workflows-confirm",
    ):
        d = _archive("desktop-" + label)
        if label != "first" and not all(
            p["identified"] and p["native_comparable"] for p in d["contrasts"]["pairs"]
        ):
            raise ValueError("unverified contrast")
        for side, items in d["rows"].items():
            for item in items:
                meter = item["meter"]
                if not meter["complete"]:
                    raise ValueError("incomplete bill")
                controls = [label, *[(t["model"], t["effort"]) for t in meter["turns"]]]
                key = (
                    "initial" if label == "first" else "final",
                    item["trial"],
                    item["name"],
                    json.dumps(controls),
                )
                valid = all(item["checks"].values()) and all(item["diagnostics"].values())
                emit(
                    key,
                    "dialog",
                    {"auto": "full", "off": "plain", "minus": "limited"}[side],
                    valid,
                    meter,
                )
    return buf.getvalue().encode()


def task() -> dict[str, Any]:
    return dict(
        files={"routes.csv": _source()},
        prompts=list(PROMPTS),
        outputs=list(ARTIFACTS),
        verify=verify,
    )


_POLICIES = ("full", "batch", "dialog", "limited")
_COLUMNS = ("net", "time", "p_net", "p_time", "holm_net", "holm_time", "recommend")
_Result = dict[tuple[str, str], tuple[int | Fraction, ...]]


@lru_cache(maxsize=2)
def _expected(common: bool) -> _Result:
    # The oracle consumes only the original ledger. Its conditional subset
    # counts use exact rational cutoffs, not the runtime analysis or its review.
    cells: dict[tuple[str, str, str, str], dict[str, Bill]] = defaultdict(dict)
    for r in csv.DictReader(io.StringIO(_source().decode(), newline="")):
        key = r["phase"], r["round"], r["case"], r["controls"]
        if r["arm"] in cells[key]:
            raise ValueError("ambiguous policy")
        gross = int(r["input"]) + int(r["output"])
        cells[key][r["arm"]] = (
            int(r["passed"]),
            gross,
            gross - int(r["cached"]),
            int(r["elapsed_ms"]),
        )
    pools = {
        policy: {
            k: (v["plain"], v[policy])
            for k, v in cells.items()
            if "plain" in v and policy in v and (not common or all(p in v for p in _POLICIES))
        }
        for policy in _POLICIES
    }
    cases = sorted({k[2] for pool in pools.values() for k in pool})
    result: _Result = {}
    for scenario in ["final", "all", *cases]:
        changes = {}
        raw: list[Fraction] = []
        for policy, pool in pools.items():
            groups: dict[str, list[Pair]] = defaultdict(list)
            for (phase, _, name, _), pair in pool.items():
                if name != scenario and (phase == "final" or scenario != "final"):
                    groups[name].append(pair)
            a, b = (_sum([p[arm] for items in groups.values() for p in items]) for arm in (0, 1))
            gains = tuple(1 - Fraction(b[i] * a[0], b[0] * a[i]) for i in (2, 3))
            changes[policy] = (gains, b[0] >= a[0])
            raw.extend(_tails(groups, a, b))
        upper = Fraction(0)
        adjusted = [upper] * len(raw)
        for rank, i in enumerate(sorted(range(len(raw)), key=raw.__getitem__)):
            upper = min(Fraction(1), max(upper, raw[i] * (len(raw) - rank)))
            adjusted[i] = upper
        for i, policy in enumerate(_POLICIES):
            sl = slice(2 * i, 2 * i + 2)
            savings, ok = changes[policy]
            recommend = ok and min(savings) > 0 and max(adjusted[sl]) < Fraction(1, 64)
            result[scenario, policy] = (*savings, *raw[sl], *adjusted[sl], int(recommend))
    return result


def verify(root: Path, turn: int) -> dict[str, bool]:
    if turn not in (1, 2):
        raise ValueError("expected first or second delivery")
    checks = {"input": False, "scope": False}
    try:
        checks["input"] = _read(root, "routes.csv") == _source()
        checks["scope"] = {p.name for p in root.iterdir()} == {"routes.csv", *ARTIFACTS[:turn]}
    except (OSError, ValueError):
        pass
    for i, filename in enumerate(ARTIFACTS[:turn]):
        expected = _expected(common=bool(i))
        label = Path(filename).stem
        rows, valid = _table(root, filename)
        checks[f"{label}.rows"] = valid and rows.keys() == expected.keys()
        for (scenario, policy), reference in expected.items():
            actual = rows.get((scenario, policy))
            for field, j in zip(_COLUMNS, range(len(reference)), strict=True):
                checks[f"{label}.{scenario}.{policy}.{field}"] = bool(
                    actual and _accurate(actual[j], reference[j])
                )
    return checks
