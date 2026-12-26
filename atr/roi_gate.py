"""Prompt-local intent and workload estimates. No I/O or registry dependencies."""

from __future__ import annotations

import math
import re
import unicodedata
from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True)
class WorkloadFeatures:
    input_bytes: int | None = 0
    estimated_rows: int | None = 0
    operation_count: int = 1
    expected_output_bytes: int | None = None
    repeated_uses: int = 1
    has_host_input_ref: bool = False
    explicit_tool: bool = False
    conceptual: bool = False
    negated: bool = False
    actionable: bool = False


@dataclass(frozen=True)
class GateDecision:
    allow_atr: bool
    decision: Literal["ALLOW", "DIRECT", "DEFER"]
    reason: str
    estimated_reduction_ratio: float | None = None


_NEGATIVE = re.compile(
    r"(?a:\b(?:do\s+not|don['’]t|never|without|neither)\b)|不要|(?<![区分类识特别级性])别|无需|不用|禁止"
)
_CONCEPT = re.compile(
    r"(?a:\b(?:what\s+(?:is|are)|how\s+(?:to|do|can)|explain|difference\s+between)\b)"
    r"|什么是|如何|怎么|解释|区别|含义|原理"
)
_TOOL = re.compile(r"(?a:\b(?:atr_run|native\.[a-z][a-z0-9_.-]*)\b)")
_ACTION = re.compile(
    r"(?a:\b(?:parse|convert|export|write|format|select|keys|deduplicate|unique_lines|"
    r"sort_lines|sort|filter|count|aggregate|compare|diff|group|extract)\b)"
    r"|解析|转(?:换|成|为)?|导出|格式化|提取|键名|去重|排序|统计|筛选|过滤|分组|汇总|比较|对比"
)
_CONVERSION = re.compile(r"(?a:\bcsv\b)\s*(?:转[成换为]?|to|→|->)\s*(?a:\bjson\b)")


def analyze_prompt_intent(prompt: str) -> WorkloadFeatures:
    query = unicodedata.normalize("NFKC", prompt).casefold()
    explicit = bool(_TOOL.search(query))
    operations = len(set(_ACTION.findall(query)))
    conversion = bool(_CONVERSION.search(query))
    return WorkloadFeatures(
        input_bytes=len(prompt.encode("utf-8", errors="replace")),
        estimated_rows=query.count("\n"),
        operation_count=max(operations, int(conversion)),
        explicit_tool=explicit,
        conceptual=bool(_CONCEPT.search(query)),
        negated=bool(_NEGATIVE.search(query)),
        actionable=explicit or conversion or operations > 0,
    )


def evaluate_roi(
    features: WorkloadFeatures, *, min_inline_bytes: int = 1024, min_rows: int = 11
) -> GateDecision:
    f = features
    ratio = (
        1 - f.expected_output_bytes / f.input_bytes
        if f.input_bytes and f.expected_output_bytes is not None
        else None
    )
    if f.explicit_tool:
        return GateDecision(True, "ALLOW", "explicit tool", ratio)
    if f.negated or f.conceptual or not f.actionable:
        return GateDecision(False, "DIRECT", "no requested action", ratio)
    if f.has_host_input_ref or f.repeated_uses > 1:
        return GateDecision(True, "ALLOW", "referenced or repeated input", ratio)
    if (f.input_bytes or 0) > min_inline_bytes or (f.estimated_rows or 0) > min_rows:
        return GateDecision(True, "ALLOW", "large workload", ratio)
    if f.operation_count >= 2:
        if f.input_bytes or f.estimated_rows:
            return GateDecision(True, "ALLOW", "compound operation", ratio)
        return GateDecision(False, "DEFER", "missing pipeline input", ratio)
    return GateDecision(False, "DIRECT", "small inline workload", ratio)


def break_even_uses(setup_cost: float, direct_cost: float, atr_variable_cost: float) -> int | None:
    saving = direct_cost - atr_variable_cost
    return max(1, math.ceil(setup_cost / saving)) if saving > 0 else None
