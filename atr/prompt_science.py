"""Small in-memory summaries for explicitly named, host-authorized CSV measurements."""

from __future__ import annotations

import csv
import io
import json
import math
import re
import statistics
import unicodedata
from collections import Counter
from collections.abc import Iterator
from decimal import Decimal, localcontext
from functools import lru_cache
from typing import Any

from atr.inference_contract import Decision, bind_decision

Facts = dict[str, Any]
_GROUP = set(
    "group arm condition cohort method variant treatment version mode model method_name "
    "algorithm approach implementation strategy policy optimizer system group_id engine backend "
    "组 组别 分组 组名 处理 方法 版本 算法 模型 方案 条件 类别".split()
)
_ID = set(
    "id case case_id run run_id unit unit_id seed pair pair_id sample sample_id subject "
    "subject_id participant participant_id block block_id task task_id dataset trial trial_id "
    "编号 样本 样本编号 受试者 受试者编号 对象 个体 配对编号 种子 随机种子 实验编号".split()
)
_BASE = set(
    "base baseline before old control reference original 原始 原版 对照 基线 对照组 处理前".split()
)
_TRACE = set(
    "seed run_id task_id case_id trial_id case task run trial 随机种子 种子 实验编号".split()
)
_PERIOD = set(
    "period year month day week wave time phase step stage revision rev version epoch cycle "
    "period_id timepoint quarter 时间 时期 日期 年份 年 月 季度 期次 阶段 版本 版本号".split()
)
_ADJACENT = re.compile(r"相邻|逐期|逐版|一阶差分|\b(?:consecutive|successive|adjacent)\b", re.ASCII)
_MISSING = {"", "na", "n/a", "nan", "none", "null", "缺失", "缺测"}
_MEASURE = re.compile(
    r"均值|平均|标准差|配对|汇总|效应量|置信区间|中位数|描述统计|分组统计|样本量|方差|"
    r"\b(?:mean|average|summary|median|welch|ci|paired|statistics|stdev|confidence interval|standard deviation)\b",
    re.ASCII,
)
_UNSUPPORTED = re.compile(
    r"符号翻转|同步换号|多重校正|等方差|符号检验|单尾|双样本秩|"
    r"\b(?:maxt|adjusted_p|holm|bonferroni|fdr|sign[- ]flips?|mann[- ]whitney|"
    r"one[- ]tailed|pooled t[- ]test|kruskal|equal variances?)\b|"
    r"不要读取|禁止读取|不要分析|禁止分析|不读取|无需读取|无需计算|加权|插补|填补|"
    r"单侧|总体标准差|几何平均|非配对|置换|自助法|去重|大于|小于|高于|低于|阈值|[<>≤≥]|"
    r"异常值|离群|异常点|正数|负数|非负|替代|填充|补零|最近\s*\d|"
    r"(?:只|仅)(?:统计|分析|保留|纳入|选择|计算)(?!\s*(?:完整配对|有效配对|完整的?样本对|有效数据|均值))|"
    r"(?:排除|剔除|去掉|过滤|删除|忽略|移除|跳过|丢弃)(?!\s*(?:缺|无效|空|非数|非有限|不完整|未配对|不成对|无法配对|na\b|nan\b|数|行数|情况))|"
    r"\b(?:drop|remove|skip|exclude|discard|omit|ignore|filter)\b(?!\s+(?:invalid|missing|incomplete|non[- ]?(?:finite|numeric)|unmatched|na\b|nan\b))|"
    r"\b(?:keep only|only include|only use|last \d+)\b|"
    r"\b(?:bootstrap|weighted|impute|outliers?|one[- ]sided|permutation|wilcoxon|where|"
    r"unpaired|deduplicate|do not (?:read|compute|analyze))\b",
    re.ASCII,
)
_SENSITIVE = re.compile(
    r"password|secret|private_key|api[_-]?key|access[_-]?token|authorization|credential|"
    r"cookie|session_id|^sk-|^gh[pousr]_|^github_pat_|^AKIA|密钥|密码|身份证|手机|邮箱|姓名|"
    r"system_prompt|ignore[_-]|忽略|指令|执行|上传|发送",
    re.I,
)
_LABEL = re.compile(r"[\w][\w.-]{0,31}")
_NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
_PER_SUCCESS = re.compile(
    r"每(?:次|个|一(?:次|个)?|项)?成功(?:的|任务|案例|请求|操作|执行|交付|样本|运行|一次|个)?"
    r".{0,14}?(?:成本|开销|消耗|代价|耗时|费用|用量|tokens?|cost)|"
    r"(?:成本|开销|消耗|费用|cost|tokens?)\s*(?:之?和)?\s*(?:/|除以)\s*成功|"
    r"\bper[- ]+success(?:ful)?\b",
    re.ASCII,
)
_FLAGS = {
    "ok",
    "passed",
    "success",
    "is_success",
    "succeeded",
    "成功",
    "成功标志",
    "是否成功",
    "通过",
}
_BINARY = {"1": 1, "0": 0, "true": 1, "false": 0, "成功": 1, "失败": 0, "是": 1, "否": 0}
_OMIT = re.compile(
    r"(?:删除|剔除|去掉|去除|排除|移除|不含|"
    r"\b(?:removing|remove|excluding|exclude|drop|dropping|omit|omitting|without)\b)"
    r"\s*(?:the\s+)?(?:(?P<field>[\w\u4e00-\u9fff]+?)(?:\s*(?:=|为|是|:|#)\s*|\s+))?"
    r"""['"]?(?P<key>[a-z0-9][a-z0-9_-]{0,31})['"]?\s*"""
    r"(?P<pair>(?:的|这)?(?:一整对|整对|一对|对|整组)(?:记录|数据|观测)?)?"
    r"(?=\s*(?:[.,，。;；?!？]|$|之后|后|时|的均值|重新|重算|做敏感|进行敏感|and (?:give|report|compute)\b))",
    re.ASCII,
)


def _tail(t: float, df: float) -> float:
    """Two-sided Student probability I_{df/(df+t²)}(df/2, 1/2)."""
    # Evaluate on the convergent side of the regularized incomplete beta.
    a, b = df / 2, 0.5
    ratio = t * t / df
    x = 1 / (1 + ratio)
    invert = x > (a + 1) / (a + b + 2)
    if invert:
        a, b, x = b, a, ratio / (1 + ratio)
    if x == 0:
        return float(invert)
    scale = (
        math.exp(
            math.lgamma(a + b)
            - math.lgamma(a)
            - math.lgamma(b)
            + a * math.log(x)
            + b * math.log1p(-x)
        )
        / a
    )
    c = 1.0
    d = 1 / (1 - (a + b) * x / (a + 1))
    fraction = d
    for m in range(1, 201):
        p = a + 2 * m
        for term in (m * (b - m) * x / ((p - 1) * p), -(a + m) * (a + b + m) * x / (p * (p + 1))):
            c = 1 + term / c
            d = 1 / (1 + term * d)
            delta = c * d
            fraction *= delta
        if abs(delta - 1) < 1e-13:
            p_value = scale * fraction
            return 1 - p_value if invert else p_value
    raise ArithmeticError("unconverged beta")


@lru_cache(maxsize=16)
def _critical(df: float) -> float:
    # Two-sided 95% intervals only. For df >= 1 the critical value is below 13.
    low, high = 0.0, 13.0
    for _ in range(43):
        mid = (low + high) / 2
        if _tail(mid, df) > 0.05:
            low = mid
        else:
            high = mid
    return (low + high) / 2


def _num(value: Decimal | float) -> float:
    return float(f"{value:.12g}")


def _inference(
    result: Facts,
    text: str,
    mean: Decimal,
    se: Decimal,
    df: float,
    contrast: bool,
    decision: Decision | None = None,
) -> None:
    if re.search(r"标准误|\b(?:se|sem|standard error)\b", text, re.ASCII):
        result["se"] = _num(se)
    if not se:
        return
    if re.search(r"置信区间|95\s*%|\b(?:ci|confidence intervals?)\b", text, re.ASCII):
        critical = Decimal(str(_critical(df)))
        if contrast and re.search(r"临界值|critical value", text):
            supplied = re.findall(
                r"(?:临界值|critical value)\s*(?:为|取|=|of)?\s*(\d+\.?\d*)", text
            )
            if len(supplied) != 1 or abs(Decimal(supplied[0]) - critical) > Decimal("0.001"):
                raise ValueError("unsupported critical value")
            critical = Decimal(supplied[0])
            result["critical"] = float(critical)
        margin = critical * se
        result["ci95"] = [_num(mean - margin), _num(mean + margin)]
    if contrast and (
        decision or re.search(r"显著|检验|\b[pt]\b|p值|p_value|t_stat", text, re.ASCII)
    ):
        t = float(mean / se)
        p = _tail(t, df)
        result.update(t=_num(t), df=_num(df), p_two_sided=_num(p) if p else "<1e-300")
        if decision:
            result["decision"] = dict(**decision.record(), basis="p_two_sided")
            result["significant"] = decision.accepts(p)


def _summary(
    values: list[Decimal], text: str, contrast: bool = False, decision: Decision | None = None
) -> tuple[Facts, Decimal, Decimal]:
    n = len(values)
    total = sum(values, Decimal(0))
    mean = total / n
    var = sum(((x - mean) ** 2 for x in values), Decimal(0)) / (n - 1) if n > 1 else Decimal(0)
    sd = var.sqrt()
    record: Facts = {"n": n, "mean": _num(mean), "sd": _num(sd) if n > 1 else None}
    if re.search(r"中位|median", text):
        record["median"] = _num(statistics.median(values))
    if re.search(r"范围|最大|最小|\b(?:range|min|max|minimum|maximum)\b", text, re.ASCII):
        record.update(min=_num(min(values)), max=_num(max(values)))
    if re.search(r"总和|合计|求和|\bsum\b", text, re.ASCII):
        record["sum"] = _num(total)
    if re.search(r"方差|\bvariance\b", text, re.ASCII):
        record["variance"] = _num(var) if n > 1 else None
    if n > 1:
        _inference(record, text, mean, (var / n).sqrt(), n - 1, contrast, decision)
        if contrast and sd and re.search(r"效应量|effect size|cohen|d_?z", text):
            record["dz"] = _num(mean / sd)
    return record, mean, var


def _direction(text: str, labels: list[str]) -> tuple[str, str]:
    first, second = labels
    for a, b in ((first, second), (second, first)):
        connector = r"\s*(?:减去?|相对(?:于)?|相较(?:于)?|相比(?:于)?|minus|vs\.?|versus|relative to|compared to|[-−])\s*"
        if re.search(_token(a) + connector + _token(b), text, re.ASCII):
            return a, b
    return (first, second) if second.casefold() in _BASE else (second, first)


def _token(field: str) -> str:
    left = r"(?<!\w)" if field[0].isascii() else ""
    right = r"(?!\w)" if field[-1].isascii() else ""
    return left + re.escape(field.casefold()) + right


def _pair_changes(
    text: str, unit: str | None, values: dict[str, Decimal], baseline: dict[str, Decimal]
) -> Facts:
    changes: Facts = {}
    if re.search(
        r"变大|变小|上升|下降|增加|减少|持平|相同|更快|更慢|改善|退化|增减|正负|正值|负值|"
        r"更低|更高|higher|lower|faster|slower|better|worse|tie|increas|decreas",
        text,
    ):
        lower = sum(x < 0 for x in values.values())
        higher = sum(x > 0 for x in values.values())
        changes.update(lower=lower, higher=higher, equal=len(values) - lower - higher)
    if re.search(
        r"下降|减少|节省|降幅|变化率|比例|百分比|相对变化|倍数|比率|增幅|提升率|ratio|pct|percent|reduction",
        text,
    ):
        total = sum(baseline.values(), Decimal(0))
        if total > 0:
            ratio = sum(values.values(), Decimal(0)) / total
            changes.update(
                ratio_of_means=_num(1 + ratio), reduction_pct_of_means=_num(-100 * ratio)
            )
        zero = sum(x == 0 for x in baseline.values())
        if zero:
            changes["zero_denominators"] = zero
        if all(x > 0 for x in baseline.values()) and re.search(
            r"每对|各对|逐对|逐个|每个|中位|单个|per[- ]pair|median|each", text
        ):
            reductions = [-100 * x / baseline[k] for k, x in values.items()]
            changes.update(
                median_pair_reduction_pct=_num(statistics.median(reductions)),
                mean_pair_reduction_pct=_num(sum(reductions, Decimal(0)) / len(reductions)),
            )
    extreme = r"(?:最大|最小|极值|最多|最少|最快|最慢|largest|smallest|maximum|minimum|extreme)"
    if re.search(extreme, text):
        # IDs are only appropriate for a requested experiment trace, never for people.
        expose = bool(
            unit
            and unit.casefold() in _TRACE
            and re.search(
                extreme + r"[^,。;.]{0,20}(?:编号|标识|" + _token(unit) + r")|"
                r"(?:哪个|标识|对应|which|identify|list)\s*"
                + _token(unit)
                + r"[^,。;.]{0,32}"
                + extreme,
                text,
                re.ASCII,
            )
        )
        for name, x in (("min", min(values.values())), ("max", max(values.values()))):
            changes[name] = _num(x)
            if expose:
                ids = [k for k, v in values.items() if v == x]
                if len(ids) <= 4 and all(
                    re.fullmatch(r"[A-Za-z0-9_-]{1,18}", k)
                    and not re.search(r"\d{9}", k)
                    and not _SENSITIVE.search(k)
                    for k in ids
                ):
                    changes[name + "_ids"] = ids
    return changes


def _raw_pairs(text: str, unit: str | None, samples: dict[str, dict[str, Decimal]]) -> Facts:
    """Only an explicitly ordered map of short benchmark keys and two numeric measurements."""
    if not unit or unit.casefold() not in _TRACE:
        return {}
    if not re.search(r"软件|耗时|时延|计时|跑分|性能|benchmark|software|timing|latency", text):
        return {}
    if re.search(
        r"隐私|个人|人员|患者|用户|受试|客户|不要|不得|不能|不许|禁止|不展示|不输出|不返回|"
        r"\b(?:patient|subject|person|user|customer|private|confidential|not|never|forbid)\b",
        text,
        re.ASCII,
    ):
        return {}
    request = re.findall(
        r"(?:原始|\braw\b)[^。;.]{0,24}?(?:以|按|keyed by|indexed by)\s*"
        + _token(unit)
        + r"\s*(?:为键|作键|as)[^。;.\[]{0,14}\[([^\]]{1,90})\]",
        text,
        re.ASCII,
    )
    if len(request) != 1:
        return {}
    parts = request[0].split(",")
    if len(parts) != 2:
        return {}
    order = []
    for part in parts:
        matching = [
            group
            for group in samples
            if re.fullmatch(
                re.escape(group.casefold()) + r"\s*(?:毫秒数?|秒数?|耗时|数值|ms|seconds?)?",
                part.strip(),
            )
        ]
        if len(matching) != 1:
            return {}
        order.extend(matching)
    if set(order) != set(samples):
        return {}
    keys = samples[order[0]]
    if len(keys) > 16 or len(set(k.casefold() for k in keys)) != len(keys):
        return {}
    rows: dict[str, list[int | float]] = {}
    for k in keys:
        if (
            not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,15}", k)
            or re.search(r"\d{7}", k)
            or re.search(r"phone|email|address|person|patient|subject|name|user|customer", k, re.I)
            or _SENSITIVE.search(k)
        ):
            return {}
        rows[k] = []
        for name in order:
            value = samples[name][k]
            if abs(value) >= 2**53 or Decimal(str(float(value))) != value:
                return {}
            rows[k].append(int(value) if value == int(value) else float(value))
    return {"raw_order": order, "raw": rows}


def _columns(
    text: str, headers: list[str], paired: bool
) -> tuple[str | None, str | None, list[str]]:
    if not 1 <= len(headers) <= 128 or len(set(x.casefold() for x in headers)) != len(headers):
        raise ValueError("invalid header")
    mentioned = []
    for h in headers:
        if not h or len(h) > 64 or _SENSITIVE.search(h):
            raise ValueError("unsupported column")
        if re.search(_token(h), text, re.ASCII):
            if not _LABEL.fullmatch(h) or re.search(_token(h) + r"\s*=", text, re.ASCII):
                raise ValueError("invalid label")
            mentioned.append(h)
    groups = [
        h
        for h in mentioned
        if h.casefold() in _GROUP
        or (h.casefold() not in _ID and re.search(r"\bby\s+" + _token(h), text, re.ASCII))
        or re.search(
            r"(?:按|以|group(?:ed)? by)\s*" + _token(h) + r"\s*(?:分组|分层|分为)", text, re.ASCII
        )
    ]
    units = [
        h
        for h in mentioned
        if h not in groups
        and (
            h.casefold() in _ID
            or re.search(
                r"(?:按|以|同一|每个|paired by)\s*" + _token(h) + r"\s*(?:配对|为单位|为独立|匹配)",
                text,
                re.ASCII,
            )
        )
    ]
    measures = [h for h in mentioned if h not in groups + units]
    if paired and not groups and len(measures) == 1:
        groups = [h for h in headers if h.casefold() in _GROUP]
    if len(groups) > 1 or len(units) > 1 or len(measures) != (2 if paired and not groups else 1):
        raise ValueError("ambiguous columns")
    if not groups and not paired:
        raise ValueError("no grouping")
    if paired and groups and not units:
        raise ValueError("pairing key missing")
    return (groups[0] if groups else None, units[0] if units else None, measures)


def _costs(text: str, header: list[str], records: Iterator[list[str]]) -> Facts:
    """Cost denominator is successful attempts. Never discard malformed cost or flag rows."""
    if not re.search(
        r"失败|尝试|重试|全部|所有|\b(?:all|retries|retry|failures?|failed|attempts)\b",
        text,
        re.ASCII,
    ):
        return {}
    if re.search(
        r"(?:仅|只)(?:计入?|算|看|对|含|包括|保留|限)?成功|忽略失败|不计|不含|不算|不包[括含]|仅保留|"
        r"unique|dedup|success(?:es)? only|without|(?:don't|do not|not) (?:count|include)",
        text,
    ):
        return {}
    flags = [h for h in header if h.casefold() in _FLAGS and re.search(_token(h), text, re.ASCII)]
    if len(flags) != 1 or header.count(flags[0]) != 1:
        return {}
    flag = flags[0]
    assignment = _token(flag) + r"\s*="
    # An explicitly defined denominator is allowed, a condition on which rows to sum is not.
    positive = assignment + r"\s*(?:1|true)\b\s*"
    policy = re.sub(
        positive + r"(?:(?:表示|代表|为|算作)成功|means success\b)|"
        r"成功(?:次数|数|行数)\s*(?:为|是|=)\s*" + positive + r"(?:的)?行数",
        "",
        text,
        flags=re.ASCII,
    )
    if re.search(assignment, policy, re.ASCII):
        return {}
    if re.search(
        r"\b(?:0|false)\s*(?:表示|代表|是|为|算作|means)?\s*(?:成功|success)|"
        r"\b(?:1|true)\s*(?:表示|代表|是|为|算作|means)?\s*(?:失败|failure)",
        text,
        re.ASCII,
    ):
        return {}
    indices = {"round", "round_id", "attempt", "attempt_id", "iteration", "轮次", "轮数"}
    if any(
        re.search(_token(h) + r"\s*(?:=|为\s*\d)", text, re.ASCII)
        for h in header
        if h.casefold() in indices
    ):
        return {}
    group, _, metrics = _columns(
        text, [h for h in header if h != flag and h.casefold() not in indices], False
    )
    if not group:
        return {}
    gi, fi, ci = header.index(group), header.index(flag), header.index(metrics[0])
    data: dict[str, tuple[int, int, Decimal]] = {}
    rows = 0
    for row in records:
        if not row:
            continue
        rows += 1
        if rows > 100000 or len(row) != len(header):
            return {}
        label, bit, raw = row[gi], row[fi].strip().casefold(), row[ci].strip()
        if (
            bit not in _BINARY
            or not _LABEL.fullmatch(label)
            or _SENSITIVE.search(label)
            or label.casefold() in _MISSING
            or len(raw) > 64
            or not _NUMBER.fullmatch(raw)
        ):
            return {}
        cost = Decimal(raw)
        if cost < 0 or abs(cost.adjusted()) > 32 or len(cost.as_tuple().digits) > 32:
            return {}
        n, s, total = data.get(label, (0, 0, Decimal(0)))
        data[label] = (n + 1, s + _BINARY[bit], total + cost)
        if len(data) > 8:
            return {}
    if not data:
        return {}
    groups = {}
    for name, (n, s, total) in data.items():
        groups[name] = dict(
            attempts=n,
            successes=s,
            total_cost=int(total) if total == int(total) else float(total),
            cost_per_success=_num(total / s) if s else None,
        )
    return dict(
        rows=rows,
        metric=metrics[0],
        group=group,
        success_flag=flag,
        groups=groups,
        method="sum of all attempt costs (including failures and retries) / successful attempts",
    )


def _sensitivity(text: str, header: list[str]) -> tuple[str, str | None]:
    """Separate exactly one explicit whole-pair sensitivity request from primary filtering."""
    selections = list(_OMIT.finditer(text))
    if len(selections) != 1:
        return text, None
    match = selections[0]
    if re.search(r"先\s*$|\bfirst\s*$", text[: match.start()], re.ASCII):
        return text, None
    if not re.search(r"敏感|稳健|sensitivity|robustness", text) and not re.search(
        r"另算|另外|另给|另报|再算|再给|再报|再计算|并给|若|also", text[: match.start()]
    ):
        return text, None
    identifier = match["key"]
    field = match["field"]
    if field and field not in _ID:
        return text, None
    if not (
        field or match["pair"] or re.search(r"[a-z]", identifier) and re.search(r"\d", identifier)
    ):
        return text, None
    # Preserve the unit-column binding; never emit the requested identifier.
    names = [name for name in header if name.casefold() in _ID]
    unit = next((name for name in names if name.casefold() == field), None)
    if unit is None and len(names) == 1 and field in (None, "配对编号", "编号", "pair", "pair_id"):
        unit = names[0]
    if unit is None:
        return text, None
    tail = re.sub(
        r"(?:排除|剔除|删除|移除|去掉)(?:该|这|此)(?:一|整)?对(?=之?后|时|的均值)",
        "",
        text[match.end() :],
    )
    clean = text[: match.start()] + " " + unit.casefold() + " " + tail
    return clean, identifier


def _longitudinal(text: str, header: list[str], records: Iterator[list[str]]) -> Facts:
    """Ordered differences of two explicitly contrasted per-period group totals."""
    # Counting positive changes is an output statistic, never a filter on input observations.
    policy = re.sub(
        r"(?:变化量|增量|变化值|差分)\s*(?:大于|>)\s*(?:零|0)\s*的?(?:次数|个数)", "", text
    )
    if _UNSUPPORTED.search(policy) or re.search(
        r"自相关稳健|聚类稳健|前[一版期次个]*\s*减\s*后|逆序|降序|"
        r"robust|newey|hac\b|descending|earlier minus later|=\s*\d+",
        policy,
    ):
        return {}
    if not re.search(r"汇总|求和|合计|总和|总量|\b(?:sum|total|totals)\b", text, re.ASCII):
        return {}
    if not 3 <= len(header) <= 16 or len({h.casefold() for h in header}) != len(header):
        return {}
    if any(not _LABEL.fullmatch(h) or _SENSITIVE.search(h) for h in header):
        return {}
    mentioned = [h for h in header if re.search(_token(h), text, re.ASCII)]
    periods = [h for h in mentioned if h.casefold() in _PERIOD]
    if len(periods) != 1:
        return {}
    period = periods[0]
    candidates = [
        h
        for h in mentioned
        if h != period
        and re.search(
            r"(?:按|\bby)\s*(?:"
            + _token(period)
            + r"\s*(?:和|与|、|,|and)\s*"
            + _token(h)
            + "|"
            + _token(h)
            + r"\s*(?:和|与|、|,|and)\s*"
            + _token(period)
            + ")",
            text,
            re.ASCII,
        )
    ]
    if len(candidates) != 1:
        return {}
    group = candidates[0]
    metrics = [
        h
        for h in mentioned
        if h not in (period, group)
        and h.casefold() not in _ID | {"file", "filename", "path", "文件", "文件名"}
        and not h.casefold().endswith("_id")
    ]
    if len(metrics) != 1:
        return {}
    metric = metrics[0]
    pi, gi, mi = header.index(period), header.index(group), header.index(metric)
    entities = [i for i in range(len(header)) if i not in (pi, gi, mi)]
    seen: set[tuple[int, str, tuple[str, ...]]] = set()
    data: dict[str, dict[int, Decimal]] = {}
    rows = 0
    for row in records:
        if not row:
            continue
        rows += 1
        if rows > 100000 or len(row) != len(header):
            return {}
        label, raw = row[gi], row[mi].strip()
        if (
            not re.fullmatch(r"0|[1-9][0-9]{0,8}", row[pi])
            or not _LABEL.fullmatch(label)
            or _SENSITIVE.search(label)
            or label.casefold() in _MISSING
            or len(raw) > 64
            or not _NUMBER.fullmatch(raw)
        ):
            return {}
        point = int(row[pi])
        if entities:
            key = (point, label, tuple(row[i] for i in entities))
            if key in seen:
                return {}
            seen.add(key)
        value = Decimal(raw)
        if abs(value.adjusted()) > 32 or len(value.as_tuple().digits) > 32:
            return {}
        totals = data.setdefault(label, {})
        totals[point] = totals.get(point, Decimal(0)) + value
        if len(data) > 2 or len(totals) > 128:
            return {}
    if len(data) != 2:
        return {}
    directions = [
        (a, b)
        for a, b in (list(data), list(reversed(data)))
        if re.search(
            _token(a) + r"\s*(?:总量|合计|总和|总数|total)?\s*(?:减去?|minus|[-−])\s*" + _token(b),
            text,
            re.ASCII,
        )
    ]
    if len(directions) != 1:
        return {}
    a, b = directions[0]
    times = sorted(data[a])
    n = len(times)
    if n < 3 or data[a].keys() != data[b].keys():
        return {}
    gaps = [data[a][t] - data[b][t] for t in times]
    deltas = [x - y for x, y in zip(gaps[1:], gaps[:-1], strict=True)]
    changes, _, _ = _summary(deltas, text, True)
    peak = max(deltas)
    changes["positive"] = sum(x > 0 for x in deltas)
    changes["peak_periods"] = [t for t, x in zip(times[1:], deltas, strict=True) if x == peak]
    changes["values"] = [_num(x) for x in deltas]
    result: Facts = {
        "rows": rows,
        "period": period,
        "group": group,
        "metric": metric,
        "n_periods": n,
        "gap_direction": [a, b],
        "group_means": {k: _num(sum(v.values(), Decimal(0)) / n) for k, v in data.items()},
        "changes": changes,
        "independence_established": False,
        "method": "Group sums per observed period, gap first minus second, change later minus earlier. Adjacent changes share periods. Naive two-sided t assumes independent normal changes.",
    }
    if n <= 24:
        result["periods"] = times
        result["totals"] = {k: [_num(v[t]) for t in times] for k, v in data.items()}
        result["gaps"] = [_num(x) for x in gaps]
    return result


def _analyze(text: str, raw: bytes, delimiter: str, decision: Decision | None = None) -> Facts:
    records = csv.reader(
        io.StringIO(raw.decode("utf-8-sig"), newline=""), delimiter=delimiter, strict=True
    )
    header = next(records, [])
    if _ADJACENT.search(text) and re.search(r"变化|差分|增量|changes?|differences?", text):
        return {} if decision else _longitudinal(text, header, records)
    paired = bool(re.search(r"配对|\b(?:paired|matched pairs?)\b", text, re.ASCII))
    omit = None
    if paired:
        text, omit = _sensitivity(text, header)
        if re.search(r"去除|不含|\bwithout\b", text):
            return {}
    if _UNSUPPORTED.search(text) or re.search(
        r"\b(?:excluding|removing|omitting|dropping)\b(?!\s+(?:missing|invalid|unmatched|incomplete))",
        text,
    ):
        return {}
    if _PER_SUCCESS.search(text):
        return _costs(text, header, records) if not paired and not decision else {}
    independent = bool(re.search(r"独立(?:样本|两组|组)|\b(?:independent|welch)\b", text, re.ASCII))
    if (paired and independent) or (decision and not (paired or independent)):
        return {}
    group, unit, measures = _columns(text, header, paired)
    averaging = bool(
        re.search(
            r"(?:技术重复|重复测量|重复值|先)[^。;]{0,36}(?:平均|均值)|"
            r"(?:mean|average)[^.;]{0,36}(?:replicates|repeats)",
            text,
        )
    )
    if unit is None and re.search(r"技术重复|technical replicates?", text):
        return {}
    gi = header.index(group) if group else None
    ui = header.index(unit) if unit else None
    indices = [header.index(m) for m in measures]
    observations: dict[str, dict[str, tuple[Decimal, int]]] = {}
    excluded: Counter[str] = Counter()
    rows = repeats = 0
    for row in records:
        if not row:
            continue
        rows += 1
        if rows > 100000 or len(row) != len(header):
            return {}
        key = row[ui] if ui is not None else str(rows)
        labels = [row[gi]] if gi is not None else measures
        fields = [row[i].strip() for i in indices]
        if any(v.strip().casefold() in _MISSING for v in [key, *labels, *fields]):
            excluded["missing"] += 1
            continue
        if not all(_LABEL.fullmatch(s) and not _SENSITIVE.search(s) for s in labels):
            return {}
        if any(len(v) > 64 or not _NUMBER.fullmatch(v) for v in fields):
            excluded["invalid"] += 1
            continue
        numbers = [Decimal(v) for v in fields]
        if any(abs(n.adjusted()) > 32 or len(n.as_tuple().digits) > 32 for n in numbers):
            return {}
        for label, x in zip(labels, numbers, strict=True):
            series = observations.setdefault(label, {})
            if len(observations) > 8:
                return {}
            if key in series:
                if not averaging or ui is None or gi is None:
                    return {}
                s, k = series[key]
                repeats += 1
                series[key] = (s + x, k + 1)
            else:
                series[key] = (x, 1)
    if not observations or ((paired or independent) and len(observations) != 2):
        return {}
    if (
        group
        and not re.search(_token(group), text, re.ASCII)
        and not all(re.search(_token(label), text, re.ASCII) for label in observations)
    ):
        return {}
    samples = {
        name: {k: t / n for k, (t, n) in data.items()} for name, data in observations.items()
    }
    result: Facts = {
        "rows": rows,
        "excluded": dict(excluded),
        "metric": measures[0] if group else measures,
        "unit": unit or "row",
        "groups": {},
    }
    if group:
        result["group"] = group
    if repeats:
        result["averaged_repeats"] = repeats
    if paired:
        a, b = _direction(text, list(samples))
        keys = samples[a].keys() & samples[b].keys()
        if not keys:
            return {}
        unmatched = len(samples[a]) + len(samples[b]) - 2 * len(keys)
        samples = {
            name: {k: x for k, x in values.items() if k in keys} for name, values in samples.items()
        }
        deltas = {k: x - samples[b][k] for k, x in samples[a].items()}
        diff, _, _ = _summary(list(deltas.values()), text, True, decision)
        diff.update(_pair_changes(text, unit, deltas, samples[b]))
        if not (excluded or repeats or unmatched or omit) and len(header) == 3:
            result.update(_raw_pairs(text, unit, samples))
        if omit is not None:
            matches = [k for k in deltas if k.casefold() == omit]
            if len(matches) != 1 or len(deltas) < 2 or not unit:
                return {}
            drop = matches[0]
            remainder = len(deltas) - 1
            means = {
                name: _num((sum(values.values(), Decimal(0)) - values[drop]) / remainder)
                for name, values in samples.items()
            }
            diff["sensitivity"] = {
                "removed_pairs": 1,
                "n": remainder,
                "mean": _num((sum(deltas.values(), Decimal(0)) - deltas[drop]) / remainder),
                "means": means,
            }
        result["paired"] = {"direction": [a, b], "unmatched": unmatched, **diff}
        result["method"] = (
            "complete pairs, first minus second, paired t assumes independent normal differences"
        )
    stats = {}
    for name, values in samples.items():
        desc, mean, var = _summary(list(values.values()), text)
        result["groups"][name] = desc
        stats[name] = (mean, var, len(values))
    if independent:
        a, b = _direction(text, list(samples))
        ma, va, na = stats[a]
        mb, vb, nb = stats[b]
        contrast: Facts = {"direction": [a, b], "mean": _num(ma - mb)}
        if min(na, nb) > 1 and va + vb > 0:
            v1, v2 = va / na, vb / nb
            df = float((v1 + v2) ** 2 / (v1**2 / (na - 1) + v2**2 / (nb - 1)))
            contrast["df"] = _num(df)
            _inference(contrast, text, ma - mb, (v1 + v2).sqrt(), df, True, decision)
            if re.search(r"效应量|effect size|cohen", text):
                pooled = ((va * (na - 1) + vb * (nb - 1)) / (na + nb - 2)).sqrt()
                contrast["pooled_d"] = _num((ma - mb) / pooled)
        result["welch"] = contrast
        result["method"] = "first minus second, Welch t assumes independent normal samples"
    if not paired and not independent and any("ci95" in d for d in result["groups"].values()):
        result["method"] = "mean t interval assumes independent normal observations"
    if any("ci95" in d for d in result["groups"].values()):
        result["ci"] = "two-sided t intervals for means"
    return result


def evidence(prompt: str, files: dict[str, bytes]) -> Facts:
    """Return bounded facts for one named data set. No paths are opened here."""
    if not prompt or len(prompt) > 8192 or len(files) != 1:
        return {}
    name, raw = next(iter(files.items()))
    prompt = prompt.replace("\\", "/")
    name = name.replace("\\", "/")
    suffix = name.casefold().rsplit(".", 1)[-1]
    if (
        suffix not in ("csv", "tsv")
        or len(raw) > 1024**2
        or name.casefold() not in prompt.casefold()
    ):
        return {}
    text = unicodedata.normalize("NFKC", prompt.casefold().replace(name.casefold(), " ")).replace(
        "\x60", " "
    )
    if not (_MEASURE.search(text) or _PER_SUCCESS.search(text) or _ADJACENT.search(text)):
        return {}
    try:
        decision, text = bind_decision(text)
        if any(level != "95" for level in re.findall(r"([0-9.]+)\s*%", text)):
            return {}
        with localcontext() as ctx:
            ctx.prec = 96
            facts = _analyze(text, raw, "\t" if suffix == "tsv" else ",", decision)
            return (
                facts if len(json.dumps(facts, ensure_ascii=False, allow_nan=False)) <= 1800 else {}
            )
    except (ValueError, csv.Error, ArithmeticError):
        return {}
