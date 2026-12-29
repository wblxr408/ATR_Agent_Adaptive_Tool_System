"""Independent bounded review of delivered panel results against source rows.

Do not import the panel calculator here. The verifier uses a rectangular keyed
ledger of rational observations and enumerates the full Cartesian sign space.
It has no file access and returns no measurements, labels or input fragments.
"""

from __future__ import annotations

import csv
import io
import math
import re
from fractions import Fraction
from itertools import product
from typing import Any

from atr.inference_contract import Decision

_Panel = dict[str, dict[str, list[Fraction]]]
_UNIT = "task task_id case case_id benchmark unit unit_id block cluster 任务 任务名 任务编号 用例"
_ARM = "arm group variant condition treatment version method model 组别 组 处理 版本 方法"
_STAGE = "experiment study phase batch stage dataset round_group 实验 批次 阶段 数据集"
_REPEAT = "replicate repeat trial round iteration run_id seed 重复 轮次 重复编号 种子"


def _number(value: str) -> Fraction:
    if not re.fullmatch(r"[0-9]{1,12}(?:\.[0-9]{1,6})?", value):
        raise ValueError
    return Fraction(value)


def _read(raw: bytes, delimiter: str, arms: list[str], fields: list[str]) -> _Panel:
    if (
        len(raw) > 1024**2
        or delimiter not in (",", "\t")
        or len(arms) != 2
        or len(set(arms)) != 2
        or set(arms) & {"saving", "tasks"}
        or not 1 <= len(fields) <= 6
        or len(fields) != len(set(fields))
    ):
        raise ValueError
    rows = csv.DictReader(
        io.StringIO(raw.decode("utf-8-sig"), newline=""), delimiter=delimiter, strict=True
    )
    columns = rows.fieldnames or []
    remaining = {name.casefold(): name for name in columns}
    if not columns or len(columns) > 16 or len(columns) != len(remaining):
        raise ValueError

    def take(options: str, optional: bool = False) -> str:
        matched = remaining.keys() & set(options.split())
        if not matched and optional:
            return ""
        if len(matched) != 1:
            raise ValueError
        return remaining.pop(matched.pop())

    task = take(_UNIT)
    arm = take(_ARM)
    stage = take(_STAGE, True)
    repeat = take(_REPEAT, True)
    measures = {}
    for field in fields:
        if field == "tokens":
            measures[field] = [
                take("input input_tokens prompt_tokens 输入"),
                take("cached cached_tokens cached_input_tokens 缓存输入"),
                take("output output_tokens completion_tokens 输出"),
            ]
        else:
            column = "elapsed_ms" if field == "ms" else field
            if column not in columns:
                raise ValueError
            measures[field] = [remaining.pop(column.casefold())]
    if remaining:
        raise ValueError
    units: set[str] = set()
    trials: dict[str, set[str]] = {}
    ledger: dict[tuple[str, str, str, str], dict[str, Fraction]] = {}
    for i, row in enumerate(rows):
        if i >= 4096 or set(row) != set(columns) or not all(row.values()):
            raise ValueError
        batch = row[stage] if stage else ""
        trial = row[repeat] if repeat else ""
        key = batch, row[task], trial, row[arm]
        if key in ledger or row[arm] not in arms or any(len(part) > 32 for part in key):
            raise ValueError
        units.add(row[task])
        trials.setdefault(batch, set()).add(trial)
        observations = {}
        for name, cols in measures.items():
            amount = _number(row[cols[0]])
            if name == "tokens":
                cached = _number(row[cols[1]])
                if cached > amount:
                    raise ValueError
                amount = amount - cached + _number(row[cols[2]])
            observations[name] = amount
        ledger[key] = observations
    if not 2 <= len(units) <= 16 or len(fields) * len(trials) > 6:
        raise ValueError
    if len(ledger) != sum(map(len, trials.values())) * len(units) * len(arms):
        raise ValueError
    result: _Panel = {}
    for batch, repetitions in trials.items():
        for name in fields:
            label = f"{batch}_{name}" if batch else name
            if label in result:
                raise ValueError
            result[label] = {
                unit: [
                    sum((ledger[batch, unit, r, a][name] for r in repetitions), Fraction())
                    for a in arms
                ]
                for unit in sorted(units)
            }
    return result


def _summaries(data: _Panel, arms: list[str], detailed: bool) -> dict[str, Any]:
    summaries = {}
    for name, tasks in data.items():
        left, right = (sum(column) for column in zip(*tasks.values(), strict=True))
        if not left:
            raise ValueError
        summaries[name] = {
            arms[0]: left,
            arms[1]: right,
            "saving": 1 - right / left,
            **({"tasks": tasks} if detailed else {}),
        }
    return summaries


def _test(data: _Panel, decision: Decision) -> dict[str, Any]:
    n = len(next(iter(data.values())))
    if n > 12:
        raise ValueError
    vectors: list[list[int]] = []
    for tasks in data.values():
        delta = [a - b for a, b in tasks.values()]
        scale = math.lcm(*(v.denominator for v in delta))
        vectors.append([int(v * scale) for v in delta])
    norms = [sum(x**2 for x in vector) for vector in vectors]
    if 0 in norms:
        raise ValueError
    cutoffs = [Fraction(sum(v) ** 2, norm) for v, norm in zip(vectors, norms, strict=True)]
    raw = [0] * len(data)
    family = [0] * len(data)
    # Rebuild every signed projection from scratch. No symmetry reduction,
    # Gray-code walk, mutable running sums or rounded tie comparisons.
    for signs in product((-1, 1), repeat=n):
        scores = [
            Fraction(sum(sign * value for sign, value in zip(signs, v, strict=True)) ** 2, norm)
            for v, norm in zip(vectors, norms, strict=True)
        ]
        peak = max(scores)
        for j, threshold in enumerate(cutoffs):
            raw[j] += scores[j] >= threshold
            family[j] += peak >= threshold
    expected = {}
    alpha = Fraction(decision.alpha)
    for j, name in enumerate(data):
        adjusted = Fraction(family[j], 2**n)
        expected[name] = {
            "statistic": sum(vectors[j]) / math.sqrt(norms[j]),
            "raw_p": Fraction(raw[j], 2**n),
            "adjusted_p": adjusted,
            "significant": adjusted < alpha if decision.strict else adjusted <= alpha,
        }
    return expected


def _agrees(actual: Any, expected: Any) -> bool:
    if isinstance(expected, dict):
        return (
            isinstance(actual, dict)
            and actual.keys() == expected.keys()
            and all(_agrees(actual[k], v) for k, v in expected.items())
        )
    if isinstance(expected, list):
        return (
            isinstance(actual, list)
            and len(actual) == len(expected)
            and all(_agrees(x, y) for x, y in zip(actual, expected, strict=True))
        )
    if isinstance(expected, bool):
        return actual is expected
    if type(actual) not in (float, int) or not math.isfinite(actual):
        return False
    if isinstance(expected, Fraction):
        return actual == (expected.numerator if expected.denominator == 1 else float(expected))
    # Only the signed square-root statistic is exposed to platform rounding.
    return abs(actual - expected) <= 3 * math.ulp(expected)


def validate(
    raw: bytes,
    delimiter: str,
    arms: list[str],
    fields: list[str],
    mode: str,
    output: dict[str, Any],
    decision: Decision,
) -> bool | None:
    """True for an exact delivery, False for a discrepancy, None when unscored."""
    if mode not in ("sum", "maxT") or not isinstance(decision, Decision):
        return None
    try:
        data = _read(raw, delimiter, arms, fields)
        if mode == "sum":
            detailed = isinstance(output, dict) and any(
                isinstance(record, dict) and "tasks" in record for record in output.values()
            )
            expected = _summaries(data, arms, detailed)
        else:
            expected = _test(data, decision)
    except (csv.Error, ValueError, TypeError, KeyError, AttributeError, ArithmeticError):
        return None
    try:
        return _agrees(output, expected)
    except (TypeError, ValueError, ArithmeticError):
        return False
