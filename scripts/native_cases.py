"""Frozen cross-file and software measurement challenges for unprompted native runs.

Only the prompt and the individual files belong in the client's workspace.
Reference scores and the parent checkout must remain outside the trial.
"""

from __future__ import annotations

import csv
import io
import json
import math
import subprocess
from collections.abc import Callable
from functools import lru_cache
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
REV = "ebfdc212031a5e84293cbe4bfce865c23647b91f"
Record = dict[str, Any]
Check = Callable[[Any], dict[str, bool]]


@lru_cache(maxsize=8)
def _snapshot(path: str) -> bytes:
    return subprocess.check_output(["git", "show", f"{REV}:{path}"], cwd=ROOT)


def _table(*, paired: bool) -> bytes:
    records = json.loads(_snapshot("docs/desk-evidence.json"))
    table = io.StringIO(newline="")
    writer = csv.writer(table, lineterminator="\n")
    writer.writerow(["case", "arm", "tokens" if paired else "elapsed_ms"])
    for row in records:
        if paired:
            if row["arm"] not in ("native", "present"):
                continue
            usage = row["usage"]
            value = usage["input_tokens"] - usage["cached_input_tokens"] + usage["output_tokens"]
        else:
            value = row["elapsed_ms"]
        writer.writerow([row["case"], row["arm"], value])
    return table.getvalue().encode("utf8")


def _equal(actual: Any, expected: Any) -> bool:
    """Use exact counts and decisions, half of one rounded unit for estimates."""
    if type(expected) is bool:
        return actual is expected
    if type(expected) is int:
        return type(actual) in (int, float) and actual == expected
    if type(expected) is float:
        return (
            type(actual) in (int, float)
            and abs(actual) < 1e12
            and math.isclose(expected, actual, rel_tol=0, abs_tol=0.00500001)
        )
    if isinstance(expected, list):
        return (
            isinstance(actual, list)
            and len(actual) == len(expected)
            and all(_equal(a, b) for a, b in zip(actual, expected, strict=True))
        )
    if isinstance(expected, dict):
        return (
            isinstance(actual, dict)
            and actual.keys() == expected.keys()
            and all(_equal(actual[k], v) for k, v in expected.items())
        )
    return bool(actual == expected)


def _grade(expected: Record) -> Check:
    def check(reply: Any) -> dict[str, bool]:
        response = reply if isinstance(reply, dict) else {}
        return {k: _equal(response.get(k), v) for k, v in expected.items()}

    return check


def _timings(reply: Any) -> dict[str, bool]:
    response = reply if isinstance(reply, dict) else {}
    expected = {
        "native": [12, 32458.333333333332, 11524.157356955813, 32164],
        "auto": [12, 1050.6666666666667, 3458.0445428892413, 47],
        "present": [12, 13246.25, 1162.2688724293453, 13351.5],
    }
    scores = _grade({"fastest": "auto", "reduction_pct": 59.189987163029525})(response)
    for arm, values in expected.items():
        row = response.get(arm)
        for i, key in enumerate(("n", "mean", "sd", "median")):
            scores[arm + "_" + key] = (
                isinstance(row, list) and len(row) == 4 and _equal(row[i], values[i])
            )
    return scores


def cases() -> list[Record]:
    """Return fresh per-run dictionaries. Only the pinned source bytes are cached."""
    return [
        {
            "name": "gate",
            "domain": "dev",
            "files": {p: _snapshot("atr/" + p) for p in ("hook.py", "roi_gate.py")},
            "prompt": (
                "只读审查 hook.py 和 roi_gate.py 里短请求被静默忽略的原因，评估调低阈值的影响。"
                "假定候选工具均可匹配、已审核且有效，数据库正常。"
                "以下四个请求依次为“去重并排序”、“CSV 转 JSON”、"
                "“去重”后接 11 个换行各跟一个 x、同样接 12 个换行各跟一个 x。"
                "请给出 evaluate_roi 默认决策及 hint 实际是否返回提示。"
                "如果只将 evaluate_roi 的 min_rows 默认值改为 5，再给出四次 hint 的布尔结果。"
                "仅返回 JSON 对象。definition、caller、veto、shortcut 分别是 evaluate_roi 定义、"
                "hint 中调用它、随后再次按大小拦截的 if、快捷正则赋值的起始行号。"
                "compound、conversion、eleven、twelve 分别为原先的 [决策字符串,是否有提示]。"
                "after_change 是按上述顺序的四个布尔值数组。不要联网或写文件。"
            ),
            "check": _grade(
                dict(
                    definition=66,
                    caller=29,
                    veto=32,
                    shortcut=18,
                    compound=["ALLOW", False],
                    conversion=["DIRECT", True],
                    eleven=["DIRECT", False],
                    twelve=["ALLOW", True],
                    after_change=[False, True, False, True],
                )
            ),
        },
        {
            "name": "receipt",
            "domain": "dev",
            "files": {p: _snapshot("atr/" + p) for p in ("mcp_server.py", "receipts.py")},
            "prompt": (
                "请只读审查 mcp_server.py 和 receipts.py 中 build_compact_receipt 的调用链，"
                "核实入口的字节预算能否严格约束成功结果的 receipt。"
                "设 compact=false，底层调用总返回 "
                '{"status":"succeeded","output":{"selected":42}}。'
                '分别推演 fields=[] 预算默认、fields=["missing"] 预算默认、fields=[] 预算为 1。'
                "仅返回 JSON 对象，definition、caller、wrapper 分别是 build_compact_receipt 定义、"
                "跨文件调用它的语句、封装这次调用的函数定义的起始行号。"
                "max_budget 和 default_budget 是入口允许的显式预算上限和默认投影预算。"
                "empty_fields、absent_field、tiny 分别填三次 receipt 对象本身，"
                "tiny_size 填第三个 receipt 经 json.dumps 默认序列化后的 UTF-8 字节数，"
                "fallback 填第三次最终返回 receipt 内容的 receipts.py 行号，"
                "strict 填是否对全部合法预算都保证不超出的布尔值。不要联网或写文件。"
            ),
            "check": _grade(
                dict(
                    definition=30,
                    caller=47,
                    wrapper=17,
                    max_budget=16384,
                    default_budget=960,
                    empty_fields={"selected": 42},
                    absent_field={},
                    tiny={"truncated": True},
                    tiny_size=19,
                    fallback=108,
                    strict=False,
                )
            ),
        },
        {
            "name": "latency",
            "domain": "sci",
            "files": {"timing.csv": _table(paired=False)},
            "prompt": (
                "请只读分析 timing.csv 里的软件性能实验。case 是任务，arm 是实验组，"
                "elapsed_ms 是耗时。按 arm 分组统计 elapsed_ms 的样本数、均值、样本标准差"
                "（分母 n-1）和中位数。按均值选最快组，并求 present 相对 native 的"
                "平均耗时降幅百分数，用两组均值计算。仅返回 JSON 对象。"
                "native、present、auto 各是 [样本数,均值,样本标准差,中位数]，单位毫秒。"
                "fastest 是最快组名，reduction_pct 是降幅百分数，不带百分号。"
                "数值保留两位小数。不要联网或写文件。"
            ),
            "check": _timings,
        },
        {
            "name": "paired",
            "domain": "sci",
            "files": {"usage.csv": _table(paired=True)},
            "prompt": (
                "只读分析 usage.csv，核查软件实验中 present 是否显著降低非缓存用量。"
                "case 是配对任务编号，arm 是组别，tokens 是非缓存输入加输出。"
                "请按 case 配对，计算 tokens 差值 present 减 native，"
                "报告差值均值、样本标准差、中位数和均值的双侧 95% 配对 t 置信区间。"
                "本次使用临界值 2.20098516。统计减少和增加的任务数，找出增量最大的任务。"
                "仅返回 JSON 对象。n 为配对数，mean、sd、median、lower、upper 依次为"
                "均值、样本标准差、差值中位数、区间下界和上界，保留两位小数。"
                "fewer、higher 为减少和增加的任务数，largest 为增量最大的 case 名，"
                "supports_lower_mean 填按该置信区间能否支持均值下降的布尔值。不要联网或写文件。"
            ),
            "check": _grade(
                dict(
                    n=12,
                    mean=1362.6666666666667,
                    sd=6296.018241473709,
                    median=-737,
                    lower=-2637.6324746799337,
                    upper=5362.965808013267,
                    fewer=10,
                    higher=2,
                    largest="maximum",
                    supports_lower_mean=False,
                )
            ),
        },
    ]


def _trials(*, paired: bool) -> bytes:
    observations = json.loads(_snapshot("docs/desk-trials.json"))
    table = io.StringIO(newline="")
    writer = csv.writer(table, lineterminator="\n")
    columns = ["case", "arm", "tokens"]
    if not paired:
        columns.extend(["round", "ok"])
    writer.writerow(columns)
    for observation in observations:
        group = observation["arm"]
        stage = observation["round"]
        if paired:
            if (stage, group) not in {("native", "native"), ("release", "present")}:
                continue
        elif stage not in {"surfaces", "mcp-r2", "mcp-r3"}:
            continue
        usage = observation["usage"]
        net = usage["input_tokens"] - usage["cached_input_tokens"] + usage["output_tokens"]
        fields = [observation["case"], group, net]
        if not paired:
            fields.extend([stage, int(observation["passed"])])
        writer.writerow(fields)
    return table.getvalue().encode("utf8")


def _costs(reply: Any) -> dict[str, bool]:
    response = reply if isinstance(reply, dict) else {}
    expected: dict[str, list[int | float]] = {
        "legacy": [2, 2, 51619, 25809.5],
        "mcp": [4, 4, 104304, 26076],
        "forced": [6, 2, 158378, 79189],
    }
    scores = _grade({"cheapest": "legacy", "ratio": 79189 / 25809.5})(response)
    for arm, values in expected.items():
        row = response.get(arm)
        for i, key in enumerate(("n", "successes", "tokens", "per_success")):
            scores[arm + "_" + key] = (
                isinstance(row, list) and len(row) == 4 and _equal(row[i], values[i])
            )
    return scores


def holdout() -> list[Record]:
    """Separate repository modules and earlier experimental runs, never seed cases."""
    return [
        {
            "name": "billing",
            "domain": "dev",
            "files": {
                "outcomes.py": _snapshot("atr/outcomes.py"),
                "test_live_outcomes.py": _snapshot("tests/test_live_outcomes.py"),
            },
            "prompt": (
                "请只读审查 outcomes.py 和 test_live_outcomes.py，评估 summarize 改为扣除缓存的成本口径会破坏哪些回归断言。"
                "先根据 test_usage_and_regression_are_not_hidden 推演原版的四次结果。"
                "假设仅把每次成功的分子改成非缓存输入加输出，其他逻辑保持。"
                "仅返回 JSON 对象。definition、test、formula、reject_loss 分别是 summarize 定义、上述测试定义、"
                "原版 tokens_per_pass 公式所在行、最终判定要求无退步的条件所在行。"
                "verdicts 是原四次 verdict 数组，lost 是第一次的 lost 数组，cost 和 new_cost 分别为第二次的"
                "原版和改后 auto 每次成功成本。failed_assertions 是改后该测试会失效的全部断言行号升序数组，"
                "按各断言独立执行判断。duplicate 是原第四次 gaps 中对应重复记录的字符串。"
            ),
            "check": _grade(
                dict(
                    definition=14,
                    test=9,
                    formula=67,
                    reject_loss=77,
                    verdicts=["incomplete", "hold", "sample_improved", "incomplete"],
                    lost=["1"],
                    cost=60,
                    new_cost=30,
                    failed_assertions=[44, 50],
                    duplicate="2/auto:duplicate",
                )
            ),
        },
        {
            "name": "review",
            "domain": "dev",
            "files": {
                "recipes.py": _snapshot("atr/rsi/recipes.py"),
                "test_recipes.py": _snapshot("tests/test_recipes.py"),
                "desk.py": _snapshot("atr/desk.py"),
            },
            "prompt": (
                "只读分析 recipes.py、desk.py 和 test_recipes.py，追踪一次复用审批为什么改正预期后仍不可用。"
                "沿用 setup 的三个调用和 evidence 的默认参数，在同一候选上按顺序调用 Recipes.review 三次。"
                "第一次只将 setup_tokens 改成与基准 tokens 相等。第二次恢复默认开销，预期 value 误填为 2。"
                "第三次恢复正确预期，另给全新的 trial_id。假设本地执行均成功且快于基准。"
                "只返回 JSON 对象。observe、review 是 Recipes 两个同名方法的定义行号。"
                "minimum 是产生候选至少需要的不同运行数，source_count 是本例产生候选时已用的不同输入文件数。"
                "sequence 是 setup 的三个调用分别是否产生候选的布尔数组，statuses 是连续三次审批的 status 字符串数组，"
                "audited 是每次审批是否实际执行了验证工作流的布尔数组。resolved 是最后能否解析到批准计划的布尔值，"
                "value 是此时 other.ask 再用新业务键统计数据行数的结果值。"
            ),
            "check": _grade(
                dict(
                    observe=44,
                    review=100,
                    minimum=2,
                    source_count=1,
                    sequence=[False, False, True],
                    statuses=["hold", "rejected", "hold"],
                    audited=[False, True, False],
                    resolved=False,
                    value=3,
                )
            ),
        },
        {
            "name": "failure_cost",
            "domain": "sci",
            "files": {"attempts.csv": _trials(paired=False)},
            "prompt": (
                "请只读分析 attempts.csv 中软件实验的单次成功成本。case 是任务，arm 是实验组，round 是轮次，"
                "ok 为完成标志（1 成功，0 失败），tokens 为非缓存开销。保留所有轮次和失败尝试。"
                "请按 arm 分组汇总尝试数、成功数和 tokens 总和，再用每组全部开销除以成功数计算每次成功成本。"
                "选最便宜的一组，计算 forced 组的每次成功成本是 legacy 的多少倍。仅返回 JSON 对象。"
                "legacy、mcp、forced 各是 [尝试数,成功数,总开销,每次成功成本]，cheapest 是最便宜的组名，"
                "ratio 是上述倍数。小数保留两位。"
            ),
            "check": _costs,
        },
        {
            "name": "replication",
            "domain": "sci",
            "files": {"pilot.csv": _trials(paired=True)},
            "prompt": (
                "请只读分析 pilot.csv 中同一批任务分两个阶段测得的非缓存开销。按 case 配对，以 arm 标记组别，"
                "对 tokens 做双侧配对 t 检验。按 present 减 native 求差，零假设为差值均值为零，"
                "使用临界值 2.57058184 计算 95% 置信区间。再剔除 case 为 short 的整对记录做敏感性分析。"
                "只返回 JSON 对象。n、mean、sd、se、t、lower、upper 分别是全样本配对数、差值均值、"
                "样本标准差、均值标准误、带符号的 t 值、均值区间下界和上界。"
                "all_lower 填 present 是否每对都更低，significant 填全样本是否显著，两项均为布尔值。"
                "without_short 是排除该对后的差值均值。数值保留两位小数。"
            ),
            "check": _grade(
                dict(
                    n=6,
                    mean=-804.6666666666666,
                    sd=922.8026152253074,
                    se=376.73259010131375,
                    t=-2.1359093633239152,
                    lower=-1773.0886213172676,
                    upper=163.7552879839343,
                    all_lower=True,
                    significant=False,
                    without_short=-965.2,
                )
            ),
        },
    ]
