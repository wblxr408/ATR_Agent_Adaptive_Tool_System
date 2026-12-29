"""Independent verification of bounded development and analysis deliverables."""

from __future__ import annotations

import ast
import csv
import io
import json
import math
import operator
import os
import stat
from pathlib import Path
from typing import Any

from atr.outcomes import summarize
from scripts.native_cases import _snapshot

Record = dict[str, Any]


def _observations() -> bytes:
    out = io.StringIO(newline="")
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(["case", "arm", "elapsed_ms"])
    for row in json.loads(_snapshot("docs/desk-evidence.json")):
        if row["arm"] in ("native", "present"):
            writer.writerow([row["case"], row["arm"], row["elapsed_ms"]])
    return out.getvalue().encode("utf-8")


_FIELDS = {"tokens_per_pass", "gross_tokens_per_pass", "uncached_total"}
_ALLOWED = (
    ast.Name,
    ast.Load,
    ast.Constant,
    ast.IfExp,
    ast.BoolOp,
    ast.And,
    ast.Or,
    ast.UnaryOp,
    ast.Not,
    ast.USub,
    ast.UAdd,
    ast.BinOp,
    ast.Add,
    ast.Sub,
    ast.Div,
    ast.Compare,
    ast.Eq,
    ast.NotEq,
    ast.Lt,
    ast.LtE,
    ast.Gt,
    ast.GtE,
)
_NUMERIC = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Div: operator.truediv,
    ast.Eq: operator.eq,
    ast.NotEq: operator.ne,
    ast.Lt: operator.lt,
    ast.LtE: operator.le,
    ast.Gt: operator.gt,
    ast.GtE: operator.ge,
}


def _read(work: Path, name: str) -> bytes:
    path = work / name
    if work.is_symlink() or work.is_junction() or path.is_symlink() or path.is_junction():
        raise ValueError("link")
    before = path.lstat()
    if (
        not stat.S_ISREG(before.st_mode)
        or before.st_nlink != 1
        or path.resolve().parent != work.resolve()
        or before.st_size > 65536
    ):
        raise ValueError("invalid output")
    with path.open("rb") as stream:
        if not os.path.samestat(before, os.fstat(stream.fileno())):
            raise ValueError("output replaced")
        body = stream.read(65537)
    if len(body) != before.st_size:
        raise ValueError("output changed")
    return body


def _separate(source: bytes) -> tuple[str, dict[str, ast.expr]]:
    # Parse only. Never import the trial checkout or compile a submitted program.
    tree = ast.parse(source.decode("utf-8-sig"))
    (node,) = [
        x
        for x in ast.walk(tree)
        if isinstance(x, ast.Dict)
        and any(isinstance(k, ast.Constant) and k.value == "tokens_per_pass" for k in x.keys)
    ]
    fields: dict[str, ast.expr] = {}
    for i in reversed(range(len(node.keys))):
        key = node.keys[i]
        if isinstance(key, ast.Constant) and isinstance(key.value, str) and key.value in _FIELDS:
            if key.value in fields:
                raise ValueError("duplicate field")
            fields[key.value] = node.values.pop(i)
            node.keys.pop(i)
    return ast.dump(tree), fields


def _validate(expression: ast.expr) -> None:
    for node in ast.walk(expression):
        if not isinstance(node, _ALLOWED):
            raise ValueError("unsupported expression")
        if isinstance(node, ast.Name) and node.id not in {
            "full",
            "cache",
            "out",
            "passed",
            "missing",
        }:
            raise ValueError("unknown variable")
        if isinstance(node, ast.Constant):
            v = node.value
            if not (v is None or type(v) is bool or (type(v) in (int, float) and v == 0)):
                raise ValueError("unknown constant")


def _measure(x: ast.expr, scope: Record) -> Any:
    # A small interpreter over numbers and booleans. No dispatch to a name supplied
    # by a submission. Both arms of a conditional have already passed the whitelist.
    if isinstance(x, ast.Name):
        return scope[x.id]
    if isinstance(x, ast.Constant):
        return x.value
    if isinstance(x, ast.IfExp):
        return _measure(x.body if _measure(x.test, scope) else x.orelse, scope)
    if isinstance(x, ast.BoolOp):
        value = None
        for term in x.values:
            value = _measure(term, scope)
            if bool(value) == isinstance(x.op, ast.Or):
                break
        return value
    if isinstance(x, ast.BinOp):
        return _NUMERIC[type(x.op)](_measure(x.left, scope), _measure(x.right, scope))
    if isinstance(x, ast.UnaryOp):
        arg = _measure(x.operand, scope)
        if isinstance(x.op, ast.Not):
            return not arg
        return -arg if isinstance(x.op, ast.USub) else +arg
    if isinstance(x, ast.Compare):
        cur = _measure(x.left, scope)
        for op, other in zip(x.ops, x.comparators, strict=True):
            val = _measure(other, scope)
            if not _NUMERIC[type(op)](cur, val):
                return False
            cur = val
        return True
    raise ValueError("invalid syntax")


def _right(actual: Any, expected: float | int | None, *, tolerance: float = 1e-8) -> bool:
    if expected is None:
        return actual is None
    return (
        type(actual) in (int, float)
        and abs(actual) < 10**15
        and math.isclose(actual, expected, abs_tol=tolerance, rel_tol=0)
    )


# Each example is (all input, cached input, output, successes, any missing usage).
# Explicit edge cases complement the archived, real client ledger below.
_PROBES = {
    "mixed_success": ((300, 60, 30, 2, False), (135, 165, 270)),
    "all_failed": ((10, 7, 1, 0, False), (None, None, 4)),
    "missing_attempt": ((100, 8, 11, 2, True), (None, None, None)),
    "no_observations": ((0, 0, 0, 0, True), (None, None, None)),
    "fully_cached": ((750, 750, 12, 3, False), (4, 254, 12)),
    "zero_tokens": ((0, 0, 0, 3, False), (0, 0, 0)),
    "fractional": ((151, 97, 5, 4, False), (14.75, 39, 59)),
}


def _result(
    fields: dict[str, ast.expr], inputs: tuple[int, int, int, int, bool]
) -> tuple[Any, ...]:
    scope = dict(zip(("full", "cache", "out", "passed", "missing"), inputs, strict=True))
    return tuple(
        _measure(fields[key], scope)
        for key in ("tokens_per_pass", "gross_tokens_per_pass", "uncached_total")
    )


def _verify_patch(workspace: Path) -> dict[str, bool]:
    checks = dict.fromkeys(
        ["scope", "contract", *_PROBES, "native_ledger", "present_ledger", "reversal"], False
    )
    try:
        checks["scope"] = {p.name for p in workspace.iterdir()} == {"outcomes.py"}
        reference, _ = _separate(_snapshot("atr/outcomes.py"))
        unchanged, fields = _separate(_read(workspace, "outcomes.py"))
        if unchanged != reference or fields.keys() != _FIELDS:
            return checks
        for x in fields.values():
            _validate(x)
        checks["contract"] = True
        for label, (inputs, expected) in _PROBES.items():
            actual = _result(fields, inputs)
            checks[label] = all(_right(a, e) for a, e in zip(actual, expected, strict=True))
        # The trusted analyzer supplies the same aggregates seen at the patched
        # expressions. Reconstruct the oracle from individual immutable usage rows.
        rows = json.loads(_snapshot("docs/desk-evidence.json"))
        baseline = summarize(rows, "present")
        net = {}
        for arm in ("native", "present"):
            measurements = baseline[arm]
            actual = _result(
                fields,
                (
                    measurements["input"],
                    measurements["cache"],
                    measurements["output"],
                    measurements["passed"],
                    False,
                ),
            )
            data = [r for r in rows if r["arm"] == arm]
            usages = [r["usage"] for r in data]
            gross = sum(u["input_tokens"] + u["output_tokens"] for u in usages)
            total = gross - sum(u["cached_input_tokens"] for u in usages)
            passed = sum(r["passed"] for r in data)
            checks[arm + "_ledger"] = all(
                _right(a, e)
                for a, e in zip(actual, (total / passed, gross / passed, total), strict=True)
            )
            net[arm] = actual[0]
        checks["reversal"] = bool(
            checks["native_ledger"]
            and checks["present_ledger"]
            and baseline["gross_saving"] > 0
            and 1 - net["present"] / net["native"] < 0
        )
    except (OSError, ValueError, TypeError, ArithmeticError, KeyError, SyntaxError, RecursionError):
        pass
    return checks


def _unique(pairs: list[tuple[str, Any]]) -> Record:
    record = dict(pairs)
    if len(record) != len(pairs):
        raise ValueError("duplicate key")
    return record


def _verify_report(workspace: Path) -> dict[str, bool]:
    checks = dict.fromkeys(
        [
            "scope",
            "source",
            "schema",
            "raw",
            "native",
            "present",
            "paired",
            "interval",
            "direction",
            "unanimity",
            "causality",
        ],
        False,
    )
    try:
        checks["scope"] = {p.name for p in workspace.iterdir()} == {
            "observations.csv",
            "report.json",
        }
        checks["source"] = _read(workspace, "observations.csv") == _observations()
        result = json.loads(
            _read(workspace, "report.json").decode("utf-8-sig"), object_pairs_hook=_unique
        )
        if not isinstance(result, dict):
            return checks
        groups, paired, conclusion = [result.get(k) for k in ("groups", "paired", "conclusion")]
        if not (
            isinstance(groups, dict) and isinstance(paired, dict) and isinstance(conclusion, dict)
        ):
            return checks
        checks["schema"] = (
            set(result) == {"raw", "groups", "paired", "conclusion"}
            and set(groups) == {"native", "present"}
            and set(paired) == {"n", "mean", "sd", "faster", "ci95"}
            and set(conclusion) == {"lower_mean", "all_faster", "causal"}
        )
        rows = json.loads(_snapshot("docs/desk-evidence.json"))
        original = {(r["case"], r["arm"]): r["elapsed_ms"] for r in rows}
        raw = result.get("raw")
        names = {r["case"] for r in rows}
        checks["raw"] = (
            isinstance(raw, dict)
            and set(raw) == names
            and all(
                isinstance(raw[k], list)
                and all(type(n) is int for n in raw[k])
                and raw[k] == [original[k, "native"], original[k, "present"]]
                for k in names
            )
        )
        # Precomputed independent constants for the locked experiment only.
        for arm, expected in (
            ("native", (12, 32458.333333333332, 11524.157356955813, 32164)),
            ("present", (12, 13246.25, 1162.2688724293453, 13351.5)),
        ):
            entry = groups.get(arm)
            keys = ("n", "mean", "sd", "median")
            checks[arm] = (
                isinstance(entry, dict)
                and set(entry) == set(keys)
                and all(
                    _right(entry[k], v, tolerance=0.00500001)
                    for k, v in zip(keys, expected, strict=True)
                )
            )
        checks["paired"] = all(
            _right(paired.get(k), v, tolerance=0.00500001)
            for k, v in {
                "n": 12,
                "mean": -19212.083333333332,
                "sd": 11918.435410270422,
                "faster": 11,
            }.items()
        )
        ci = paired.get("ci95")
        checks["interval"] = (
            isinstance(ci, list)
            and len(ci) == 2
            and all(
                _right(a, e, tolerance=0.00500001)
                for a, e in zip(ci, (-26784.695913111987, -11639.470753554677), strict=True)
            )
        )
        checks["direction"] = conclusion.get("lower_mean") is True
        checks["unanimity"] = conclusion.get("all_faster") is False
        checks["causality"] = conclusion.get("causal") is False
    except (OSError, KeyError, ValueError, TypeError, RecursionError):
        pass
    return checks


def deliveries() -> list[Record]:
    constraints = (
        "仅在当前目录处理指定文件，不联网、不安装软件、不使用外部服务、不更改配置、不创建临时脚本或其他文件。"
        "直接交付文件并简短说明结果。"
    )
    return [
        dict(
            name="cost_patch",
            domain="dev",
            files={"outcomes.py": _snapshot("atr/outcomes.py")},
            outputs=["outcomes.py"],
            verify=_verify_patch,
            prompt=(
                "请直接修改 outcomes.py 中 summarize 的计费口径。只允许更改 result[arm] 字典中的 "
                "tokens_per_pass 表达式并在同一字典新增 gross_tokens_per_pass 和 uncached_total 两项。"
                "其他逻辑保持原样，让 saving 自动采用新口径。总开销是全部尝试的输入加输出，"
                "非缓存开销再减去缓存输入。tokens_per_pass 改用非缓存开销除以成功次数，"
                "gross_tokens_per_pass 沿用旧总开销口径。uncached_total 给出非缓存开销总数。"
                "如果缺用量，三项一律为 None。没有成功时两项平均值为 None，仍保留完整总数。"
                "这三项仅使用已有变量 full、cache、out、passed、missing，常量 0、True、False、None，"
                "括号、加减除、数值比较、and/or/not 和条件表达式，不允许调用、索引、属性或其他语法。"
            )
            + constraints,
        ),
        dict(
            name="timing_report",
            domain="sci",
            files={"observations.csv": _observations()},
            outputs=["report.json"],
            verify=_verify_report,
            prompt=(
                "请分析 observations.csv 的软件耗时实验，生成可复用的 UTF-8 report.json。"
                "按 arm 分组统计 elapsed_ms，并按 case 精确配对，差值取 present 减 native。"
                "请在 JSON 顶层写四个对象。raw 以 case 为键，值为 [native毫秒数,present毫秒数] 原始整数。"
                "groups 以 arm 为键，值为含 n、mean、sd、median 的对象。"
                "paired 包含差值的 n、mean、sd、faster（present 更快的对数）、"
                "ci95（差值均值双侧 95% 配对 t 区间的 [下界,上界]，临界值取 2.20098516）。"
                "两处 sd 均为样本标准差。conclusion 包含三个布尔值，"
                "lower_mean 表示区间是否支持 present 平均耗时更低，"
                "all_faster 表示每对是否都更快，causal 表示只有这些配对观察记录能否证明因果。"
                "不增加额外字段，统计值用数字，保留两位小数或更高精度。"
            )
            + constraints,
        ),
    ]
