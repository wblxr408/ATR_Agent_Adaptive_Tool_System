"""Exact paired contrasts for bounded software benchmarks. No I/O or model calls."""

from __future__ import annotations

import csv
import io
import json
import math
import re
import unicodedata
from decimal import Decimal
from fractions import Fraction
from typing import Any

from atr.inference_contract import DEFAULT_DECISION, Decision, bind_decision

Facts = dict[str, Any]
Pairs = list[tuple[int, int]]
_UNIT = {
    "task",
    "task_id",
    "case",
    "case_id",
    "benchmark",
    "unit",
    "unit_id",
    "block",
    "cluster",
    "任务",
    "任务名",
    "任务编号",
    "用例",
}
_ARM = {
    "arm",
    "group",
    "variant",
    "condition",
    "treatment",
    "version",
    "method",
    "model",
    "组别",
    "组",
    "处理",
    "版本",
    "方法",
}
_BATCH = {
    "experiment",
    "study",
    "phase",
    "batch",
    "stage",
    "dataset",
    "round_group",
    "实验",
    "批次",
    "阶段",
    "数据集",
}
_REPEAT = {
    "replicate",
    "repeat",
    "trial",
    "round",
    "iteration",
    "run_id",
    "seed",
    "重复",
    "轮次",
    "重复编号",
    "种子",
}
_TOKEN = (
    {"input", "input_tokens", "prompt_tokens", "输入"},
    {"cached", "cached_tokens", "cached_input_tokens", "缓存输入"},
    {"output", "output_tokens", "completion_tokens", "输出"},
)
_SENSITIVE = re.compile(
    r"passw|secret|sk-|gh[pousr]_|github_pat_|AKIA|api_?key|authorization|private|cookie|session|"
    r"patient|person|subject|user|customer|account|phone|email|address|participant|"
    r"姓名|邮箱|手机号|患者|身份证|受试|客户|个人|隐私|保密|"
    r"ignore|instruction|system_prompt|developer|assistant|执行|忽略|指令|发送|上传|密钥|密码",
    re.I,
)
_UNSUPPORTED = re.compile(
    r"过滤|异常值|去重|插补|补零|仅(?:分析|统计|使用|保留|纳入|对比)|只(?:分析|统计|使用|保留|纳入|对比)|"
    r"单侧|单尾|置信区间|独立换号|独立翻转|分步|加权|均值|中位数|自助法|归一化|"
    r"不要|不许|别读|禁止|不得|无需|先不|不返回|不展示|改成|改为|"
    r"filter|one[- ]sided|weighted|wilcoxon|bootstrap|median|outlier|ignore|do not|don't|"
    r"holm|bonferroni|fdr|step[- ]down|welch|(?:^|\W)t[- ]test|(?<![a-z])t\s*检验|"
    r"原始\s*p\s*(?:值\s*)?(?:[<≤]|小于|不大于)|raw[-_ ]?p\s*[<≤]|"
    r"平局不计|不计(?:入)?平局|不含平局|独立置换|随机抽样|蒙特卡洛|"
    r"独立样本|按(?:每次)?重复(?:换号|翻转)|monte[- ]carlo|exclude ties|independent flips|"
    r"(?<!不)额外加一|\+\s*1\s*校正|两阶段|分批校正|分组校正",
    re.I,
)
_OMIT = re.compile(
    r"逐[一个](?:地)?(?:剔除|删除|去掉|移除)(?:整个|一个|各个)?(?:任务|用例|簇|组块)|删一|leave[- ]one[- ](?:cluster[- ])?out",
    re.I,
)
_FLIP = re.compile(r"符号翻转|同步换号|sign[- ]flip", re.I)
_NAME = re.compile(r"[a-zA-Z0-9_\u4e00-\u9fff][a-zA-Z0-9_\u4e00-\u9fff.-]{0,30}")


def _label(value: str) -> str:
    if (
        not _NAME.fullmatch(value)
        or _SENSITIVE.search(value)
        or re.search(r"\d{7}|[a-f0-9]{16}", value, re.I)
    ):
        raise ValueError("unusable label")
    return value


def _number(value: str) -> Decimal:
    if not re.fullmatch(r"[0-9]{1,12}(?:\.[0-9]{1,6})?", value):
        raise ValueError("invalid benchmark value")
    return Decimal(value)


def _column(columns: list[str], names: set[str], *, optional: bool = False) -> int | None:
    matches = [i for i, c in enumerate(columns) if c.casefold() in names]
    if not matches and optional:
        return None
    if len(matches) != 1:
        raise ValueError("ambiguous column")
    return matches[0]


def _arm_order(text: str, arms: set[str]) -> tuple[str, str]:
    if len(arms) != 2:
        raise ValueError("requires two arms")
    choices = []
    for first in arms:
        second = next(iter(arms - {first}))
        a, b = map(re.escape, (first, second))
        if re.search(
            rf"(?<![\w.-]){a}\s*(?:合计|总量|总数|sum|total)?\s*(?:减去?|minus|-)\s*{b}(?!\w)|"
            rf"\[\s*{a}\s*(?:合计|总量|总数|sum|total)?\s*,\s*{b}\s*(?:合计|总量|总数|sum|total)?\s*\]",
            text,
            re.I | re.ASCII,
        ):
            choices.append((first, second))
    if len(choices) != 1:
        raise ValueError("no unique arm direction")
    return choices[0]


def _metrics(columns: list[str], indexes: set[int], text: str) -> dict[str, tuple[int, ...]]:
    result = {}
    if re.search(r"非缓存|未缓存|uncached|non[- ]cached", text, re.I):
        token = tuple(_column(columns, group) for group in _TOKEN)
        assert all(isinstance(field, int) for field in token)
        result["tokens"] = tuple(i for i in token if i is not None)
        indexes -= set(result["tokens"])
    for i in sorted(indexes):
        key = columns[i]
        if not re.search(r"(?<!\w)" + re.escape(key) + r"(?!\w)", text, re.ASCII | re.I):
            raise ValueError("unrequested metric")
        if key.lower().endswith("_ms") and re.search(r"(?<!\w)\w+_ms(?!\w)", text, re.ASCII):
            if re.search(
                r"(?<!\w)(?!" + re.escape(key) + r"\b)[a-zA-Z0-9]+_ms\b", text, re.ASCII | re.I
            ):
                key = "ms"
        if key in result:
            raise ValueError("ambiguous metric")
        result[key] = (i,)
    if not result or len(result) > 6:
        raise ValueError("unbounded metrics")
    return result


def _table(
    prompt: str,
    raw: bytes,
    delimiter: str,
    *,
    specification: tuple[str, str, list[str]] | None = None,
) -> tuple[list[str], tuple[str, str], dict[str, Pairs], dict[str, int]]:
    reader = csv.reader(
        io.StringIO(raw.decode("utf-8-sig"), newline=""), delimiter=delimiter, strict=True
    )
    cols = [_label(c) for c in next(reader)]
    if len(cols) > 16 or len(set(c.casefold() for c in cols)) != len(cols):
        raise ValueError("unexpected schema")
    unit = _column(cols, _UNIT)
    arm = _column(cols, _ARM)
    stage = _column(cols, _BATCH, optional=True)
    rep = _column(cols, _REPEAT, optional=True)
    assert unit is not None and arm is not None
    indexes = set(range(len(cols))) - {unit, arm, stage, rep}
    if specification is None:
        metrics = _metrics(cols, indexes, prompt)
    else:
        metrics = {}
        for field in specification[2]:
            if field == "tokens":
                components = [_column(cols, names) for names in _TOKEN]
                positions = tuple(x for x in components if x is not None)
                if len(positions) != 3:
                    raise ValueError("missing token columns")
            else:
                positions = (cols.index("elapsed_ms" if field == "ms" else field),)
            if field in metrics or not set(positions).issubset(indexes):
                raise ValueError("ambiguous metric")
            metrics[field] = positions
            indexes.difference_update(positions)
        if not metrics or indexes:
            raise ValueError("unexpected measurement columns")
    labels: set[str] = set()
    groups: set[str] = set()
    levels: set[str] = set()
    cells: dict[tuple[str, str, str], set[str]] = {}
    totals: dict[tuple[str, str, str], dict[str, Decimal]] = {}
    for n, row in enumerate(reader):
        if n >= 4096 or len(row) != len(cols):
            raise ValueError("unbounded panel")
        task = _label(row[unit])
        if len(task) > 20:
            raise ValueError("not a short software benchmark key")
        group = _label(row[arm])
        batch = _label(row[stage]) if stage is not None else ""
        repeat = _label(row[rep]) if rep is not None else ""
        key = (task, batch, group)
        trial_ids = cells.setdefault(key, set())
        if repeat in trial_ids:
            raise ValueError("nonunique measurement")
        trial_ids.add(repeat)
        labels.add(task)
        levels.add(batch)
        groups.add(group)
        sums = totals.setdefault(key, dict.fromkeys(metrics, Decimal(0)))
        for metric, positions in metrics.items():
            amounts = [_number(row[i]) for i in positions]
            value = amounts[0]
            if len(positions) == 3:
                if amounts[1] > value:
                    raise ValueError("impossible cache")
                value += amounts[2] - amounts[1]
            sums[metric] += value
    if not 2 <= len(labels) <= 16 or len(levels) * len(metrics) > 6:
        raise ValueError("unsupported dimensions")
    if any(len(set(s.casefold() for s in axis)) != len(axis) for axis in (labels, levels, groups)):
        raise ValueError("aliasing labels")
    order = (
        _arm_order(prompt, groups)
        if specification is None
        else (specification[0], specification[1])
    )
    if len(groups) != 2 or set(order) != groups:
        raise ValueError("requires stated arms")
    ids = sorted(labels)
    pairs = {}
    scales = {}
    for level in sorted(levels):
        counter = cells[(ids[0], level, order[0])]
        if any(cells[(key, level, g)] != counter for key in labels for g in groups):
            raise ValueError("unbalanced runs")
        for metric in metrics:
            column = level + "_" + metric if level else metric
            if column in pairs or column in order:
                raise ValueError("ambiguous output label")
            decimals = [
                (totals[(key, level, order[0])][metric], totals[(key, level, order[1])][metric])
                for key in ids
            ]
            scale = 10 ** max(0, *[-int(x.as_tuple().exponent) for pair in decimals for x in pair])
            scales[column] = scale
            pairs[column] = [(int(a * scale), int(b * scale)) for a, b in decimals]
            if any(max(x, y) > 2**53 for x, y in pairs[column]):
                raise ValueError("excessive dynamic range")
    return ids, order, pairs, scales


def _flip(data: dict[str, Pairs], decision: Decision) -> dict[str, Facts]:
    """Enumerate half the symmetric sign space. Use squared integers to include ties."""
    diffs = [[a - b for a, b in series] for series in data.values()]
    size = 2 ** (len(diffs[0]) - 1)
    if size * len(data) ** 2 > 500_000:
        raise ValueError("enumeration budget")
    norm = [sum(d * d for d in series) for series in diffs]
    if min(norm) <= 0:
        raise ValueError("undefined standardized contrast")
    sums = [sum(d) for d in diffs]
    observed = sums.copy()
    targets = [s * s for s in observed]
    single = [0] * len(data)
    adjusted = single.copy()
    # A bit identifies an entire unit, across every outcome, batch and repeat.
    for i in range(size):
        if i:
            k = (i & -i).bit_length() - 1
            factor = 2 if (i >> (k + 1)) & 1 else -2
            for j, series in enumerate(diffs):
                sums[j] += factor * series[k]
        largest = -1
        denominator = 1
        for j, score in enumerate(sums):
            square = score * score
            single[j] += int(square >= targets[j])
            if square * denominator > largest * norm[j]:
                largest, denominator = square, norm[j]
        for j, target in enumerate(targets):
            adjusted[j] += int(largest * norm[j] >= target * denominator)
    return {
        key: dict(
            statistic=observed[j] / math.sqrt(norm[j]),
            raw_p=single[j] / size,
            adjusted_p=adjusted[j] / size,
            significant=decision.accepts(Fraction(adjusted[j], size)),
        )
        for j, key in enumerate(data)
    }


def _saving(rows: Pairs) -> float:
    before = sum(a for a, b in rows)
    return (before - sum(b for a, b in rows)) / before


def _omit(ids: list[str], pairs: dict[str, Pairs], decision: Decision) -> Facts:
    if len(ids) < 3 or len(ids) * 2 ** (len(ids) - 2) * len(pairs) > 300_000:
        raise ValueError("omission budget")
    result = {}
    estimates: dict[str, dict[str, list[float]]] = {k: {} for k in pairs}
    for i, name in enumerate(ids):
        subset = {key: rows[:i] + rows[i + 1 :] for key, rows in pairs.items()}
        scores = _flip(subset, decision)
        for key, rows in subset.items():
            estimates[key][name] = [_saving(rows), scores[key]["adjusted_p"]]
    for key, drops in estimates.items():
        delta, p = zip(*drops.values(), strict=True)
        result[key] = dict(
            drops=drops,
            min_saving=min(delta),
            max_saving=max(delta),
            always_positive=min(delta) > 0,
            # Exhaustive sign-flip probabilities have a power-of-two denominator.
            always_significant=decision.accepts(max(p)),
        )
    return result


def _report(prompt: str, files: dict[str, bytes]) -> Facts:
    if not 1 <= len(files) <= 4 or len(prompt) > 16_000:
        return {}
    text = unicodedata.normalize("NFKC", prompt)
    if _UNSUPPORTED.search(text) or _SENSITIVE.search(text):
        return {}
    threshold, text = bind_decision(text)
    if re.search(r"(?:[0-9]+\.[0-9]+|\.[0-9]+|[0-9]+\s*%)", text):
        # An unbound number can specify a second cutoff, a filter or a different design.
        return {}
    if not re.search(
        r"性能|软件|跑分|耗时|时延|非缓存|benchmark|software|latency|timing", text, re.I
    ):
        return {}
    if not re.search(r"合计|求和|总量|sum|total", text, re.I):
        return {}
    if not re.search(r"降幅|节省|省了|saving|reduction", text, re.I):
        return {}
    tables = [n for n in files if n.casefold().endswith((".csv", ".tsv"))]
    if (
        len(tables) != 1
        or any(not n.lower().endswith((".csv", ".tsv", ".json")) for n in files)
        or tables[0].replace("\\", "/").casefold() not in text.replace("\\", "/").casefold()
        or len(files[tables[0]]) > 1024**2
    ):
        return {}
    omit = bool(_OMIT.search(text))
    inference = bool(_FLIP.search(text))
    if threshold and not inference:
        return {}
    if (
        re.search(r"校正|翻转|显著|换号|maxT|adjusted|significant", text, re.I) or omit
    ) and not inference:
        return {}
    if inference and not (
        re.search("maxt", text, re.I)
        and re.search("双侧|two[- ]sided", text, re.I)
        and re.search("平方和|sum of squares", text, re.I)
    ):
        return {}
    other = _OMIT.sub("", text)
    if omit:
        other = re.sub(r"被(?:剔除|排除|删除|去掉|移除)的(?:任务|用例|簇|组块)", "", other)
    if re.search(
        r"剔除|排除|删除|去掉|移除|\b(?:drop|remove|exclude)\b",
        other,
        re.I | re.ASCII,
    ):
        return {}
    expose = bool(
        re.search(
            r"(?:以|按).{0,15}(?:任务|用例|配对|benchmark|case|task).{0,5}为键|keyed by (?:task|case|benchmark)",
            text,
            re.I,
        )
    )
    if omit and not expose:
        return {}
    name = tables[0]
    ids, order, pairs, scales = _table(
        text, files[name], "\t" if name.lower().endswith(".tsv") else ","
    )
    return _analyze(
        ids, order, pairs, scales, inference, omit, expose, threshold or DEFAULT_DECISION
    )


def panel(
    raw: bytes,
    delimiter: str,
    base: str,
    new: str,
    mode: str,
    fields: list[str],
    *,
    decision: Decision = DEFAULT_DECISION,
) -> Facts:
    """Direct, typed interface. No personal data or previous prompts are inferred."""
    if mode not in ("sum", "maxT", "loo") or delimiter not in (",", "\t"):
        return {}
    try:
        parsed = _table("", raw, delimiter, specification=(base, new, fields))
        return dict(_analyze(*parsed, mode != "sum", mode == "loo", True, decision)["output"])
    except (ValueError, KeyError, ArithmeticError, csv.Error, StopIteration):
        return {}


def _analyze(
    ids: list[str],
    order: tuple[str, str],
    pairs: dict[str, Pairs],
    scales: dict[str, int],
    inference: bool,
    omit: bool,
    expose: bool,
    decision: Decision,
) -> Facts:
    analysis: Facts
    if inference:
        analysis = _omit(ids, pairs, decision) if omit else _flip(pairs, decision)
        method = "paired exact two-sided sign flips, single-step maxT, assuming joint sign symmetry"
        if omit:
            method += "; each unit omitted afresh"
    else:
        analysis = {}
        for key, series in pairs.items():
            scale = scales[key]
            values = [
                [
                    a // scale if a % scale == 0 else a / scale,
                    b // scale if b % scale == 0 else b / scale,
                ]
                for a, b in series
            ]
            stats: Facts = {"saving": _saving(series)}
            # Aggregate exact scaled measurements before final JSON conversion.
            for i, arm in enumerate(order):
                amount = sum(pair[i] for pair in series)
                stats[arm] = amount // scale if amount % scale == 0 else amount / scale
            if expose:
                stats["tasks"] = dict(zip(ids, values, strict=True))
            analysis[key] = stats
        method = "sum repeats, first minus second, relative to first"
    report = dict(method=method, arms=list(order), clusters=len(ids), output=analysis)
    if inference:
        report["decision"] = dict(
            **decision.record(), basis="adjusted_p", unit="task", repeats="sum", ties="include"
        )
    return report


def evidence(prompt: str, files: dict[str, bytes]) -> Facts:
    """Bounded, read-only panel results. Prior JSON is never a measurement source."""
    try:
        result = _report(prompt, files)
        size = len(
            json.dumps(result, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
        )
        return result if size <= 3900 else {}
    except (ValueError, KeyError, ArithmeticError, csv.Error, StopIteration):
        return {}


def compute(prompt: str, files: dict[str, bytes]) -> Facts:
    """Return a JSON-serializable deliverable or decline an unsupported analysis."""
    return dict(evidence(prompt, files).get("output", {}))
