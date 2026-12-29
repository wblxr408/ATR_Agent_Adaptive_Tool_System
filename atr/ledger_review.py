"""Independent in-memory audit of matched experiment costs.

The source and every table cell are checked afresh. No table field decides
which inputs to include. Unsupported ledgers are unscored, never certified.
"""

from __future__ import annotations

import json
import math
import re
from collections import defaultdict
from fractions import Fraction
from itertools import product
from typing import Any, NamedTuple

from atr.inference_contract import Decision

Table = list[list[Any]]
Vector = tuple[int, ...]
_METRICS = ("noncached", "total", "ms")
_HEADERS = {
    "units": "batch arm pairs tasks successes noncached followup total ms unit_noncached unit_total unit_ms",
    "cluster": "scenario metric tasks valid extreme difference p holm supported",
    "balanced": "scenario metric pairs tasks mean_difference raw_extreme maxT_extreme adjusted_p supported",
}
_MAX_COMBINATIONS = 2_000_000


class _Trial(NamedTuple):
    batch: str
    task: str
    arms: tuple[Vector, Vector]  # successes, net input + output, total, elapsed, later turns


def _unique(items: list[tuple[str, Any]]) -> dict[str, Any]:
    row = dict(items)
    if len(row) != len(items):
        raise ValueError
    return row


def _number(value: Any) -> int:
    if type(value) is not int or not 0 <= value <= 2**53:
        raise ValueError
    return int(value)


def _receipt(data: dict[str, Any]) -> tuple[int, int]:
    raw, hit, out = (
        _number(data[k])
        for k in (
            "input_tokens",
            "cached_input_tokens",
            "output_tokens",
        )
    )
    if (
        _number(data.get("reasoning_output_tokens", 0)) > out
        or hit + _number(data.get("cache_write_input_tokens", 0)) > raw
        or type(data.get("total_tokens", raw + out)) is not int
        or data.get("total_tokens", raw + out) != raw + out
    ):
        raise ValueError
    return raw + out - hit, raw + out


def _read(body: bytes, base: str, new: str) -> list[_Trial]:
    if not isinstance(body, bytes) or len(body) > 4 * 1024**2 or base == new:
        raise ValueError
    data = json.loads(body.decode("utf-8-sig"), object_pairs_hook=_unique)
    if not isinstance(data, list) or not 2 <= len(data) <= 4096:
        raise ValueError
    groups: dict[tuple[str, str, int, str], dict[str, Vector]] = defaultdict(dict)
    for r in data:
        batch, task, arm = r["batch"], r["name"], r["arm"]
        if (
            any(not re.fullmatch(r"[\w][\w.-]{0,59}", s) for s in (batch, task, arm))
            or batch == "all"
            or arm not in (base, new)
            or arm in ("pairs", "exceptions")
            or type(r["passed"]) is not bool
            or not isinstance(r["checks"], dict)
            or not all(type(v) is bool for v in r["checks"].values())
            or not isinstance(r["controls"], (dict, list))
            or not r["controls"]
        ):
            raise ValueError
        config = json.dumps(r["controls"], sort_keys=True, allow_nan=False)
        row = groups[batch, task, _number(r["trial"]), config]
        if arm in row:
            raise ValueError
        usage = r["usage"]
        net, total = _receipt(usage)
        later = 0
        first = r.get("first_usage")
        if first is not None:
            initial, _ = _receipt(first)
            later = net - initial
            added_input = usage["input_tokens"] - first["input_tokens"]
            added_hits = usage["cached_input_tokens"] - first["cached_input_tokens"]
            writes = "cache_write_input_tokens"
            reasoning = "reasoning_output_tokens"
            if writes in first and writes in usage:
                added_hits += usage[writes] - first[writes]
            if added_hits > added_input or (
                reasoning in first
                and reasoning in usage
                and usage[reasoning] - first[reasoning]
                > usage["output_tokens"] - first["output_tokens"]
            ):
                raise ValueError
            if later < 0 or any(
                first[k] > usage[k]
                for k in (
                    "input_tokens",
                    "cached_input_tokens",
                    "output_tokens",
                    "reasoning_output_tokens",
                    "cache_write_input_tokens",
                )
                if k in first and k in usage
            ):
                raise ValueError
        row[arm] = (int(r["passed"]), net, total, _number(r["elapsed_ms"]), later)
    if len({k[0] for k in groups}) > 32 or len({k[1] for k in groups}) > 16:
        raise ValueError
    return [_Trial(k[0], k[1], (v[base], v[new])) for k, v in groups.items()]


def _sum(rows: list[Vector]) -> Vector:
    return tuple(map(sum, zip(*rows, strict=True)))


def _units(data: list[_Trial], arms: tuple[str, str]) -> Table:
    output: Table = []
    for label in ["all", *sorted({r.batch for r in data})]:
        rows = [r for r in data if label == "all" or r.batch == label]
        for i, arm in enumerate(arms):
            passed, net, total, ms, later = _sum([r.arms[i] for r in rows])
            output.append(
                [
                    label,
                    arm,
                    len(rows),
                    len({r.task for r in rows}),
                    passed,
                    net,
                    later,
                    total,
                    ms,
                    *(float(Fraction(x, passed)) if passed else None for x in (net, total, ms)),
                ]
            )
    return output


def _cartesian(blocks: list[Vector]) -> list[Vector]:
    """All signed sums for one half, retaining multiplicity at ties."""
    choices = [(b, tuple(-v for v in b)) for b in blocks]
    return [tuple(map(sum, zip(*terms, strict=True))) for terms in product(*choices)]


def _assignments(blocks: list[Vector]) -> product[tuple[Vector, Vector]]:
    # Each task has one sign shared by all outcomes and all repetitions.
    if len(blocks) == 1:
        return product(_cartesian(blocks), [tuple(0 for _ in blocks[0])])
    cut = len(blocks) // 2
    return product(_cartesian(blocks[:cut]), _cartesian(blocks[cut:]))


def _accepts(d: Decision, hits: int, n: int) -> bool:
    level = Fraction(d.alpha)
    p = Fraction(hits, n)
    return p < level if d.strict else p <= level


def _cluster(data: list[_Trial], d: Decision) -> Table:
    """Whole-task swaps, variable success denominators, two-sided tails, Holm."""
    output: Table = []
    pending = []
    for label in ["all", *sorted({r.batch for r in data})]:
        grouped: dict[str, list[Vector]] = defaultdict(list)
        pool: list[Vector] = []
        for trial in data:
            if trial.batch == label:
                continue
            first, second = trial.arms
            pool.extend((first, second))
            grouped[trial.task].append(tuple(first[k] - second[k] for k in range(4)))
        if not grouped:
            raise ValueError
        pending.append((label, _sum(pool), [_sum(g) for g in grouped.values()]))
    if sum(1 << len(blocks) for _, _, blocks in pending) > _MAX_COMBINATIONS:
        raise ValueError
    for label, totals, blocks in pending:
        n, base_net, base_total, base_ms, _ = totals
        obs = _sum(blocks)
        # Reconstruct the two rates using pooled and signed totals. Given
        # pooled successes n and signed successes s, their product is
        # (n*n - s*s)/4. A zero product excludes exactly this assignment.
        denominator = n * n - obs[0] * obs[0]
        if not denominator:
            raise ValueError
        target = [n * obs[k] - totals[k] * obs[0] for k in (1, 2, 3)]
        t0, t1, t2 = map(abs, target)
        valid = net = total = ms = 0
        for (a, x, y, z), (b, p, q, r) in _assignments(blocks):
            s = a + b
            den = n * n - s * s
            if den:
                valid += 1
                net += abs(n * (x + p) - base_net * s) * denominator >= t0 * den
                total += abs(n * (y + q) - base_total * s) * denominator >= t1 * den
                ms += abs(n * (z + r) - base_ms * s) * denominator >= t2 * den
        hits = [net, total, ms]
        for j, metric in enumerate(_METRICS):
            # An entire tied block receives the same running upper envelope.
            adj = min(valid, max(h * sum(x >= h for x in hits) for h in hits if h <= hits[j]))
            output.append(
                [
                    label,
                    metric,
                    len(blocks),
                    valid,
                    hits[j],
                    2 * target[j] / denominator,
                    hits[j] / valid,
                    adj / valid,
                    int(target[j] > 0 and _accepts(d, adj, valid)),
                ]
            )
    return output


def _balanced(data: list[_Trial], d: Decision) -> Table:
    """Pairwise successes only. Average within each task before equally weighting tasks."""
    groups: dict[str, list[Vector]] = defaultdict(list)
    for _, task, (first, second) in data:
        if first[0] and second[0]:
            groups[task].append(tuple(first[k] - second[k] for k in (1, 2, 3)))
    if "all" in groups or len(groups) < 2:
        raise ValueError
    means = {key: tuple(Fraction(n, len(rows)) for n in _sum(rows)) for key, rows in groups.items()}
    output: Table = []
    for omit in ["all", *sorted(groups)]:
        keep = [key for key in groups if key != omit]
        n, pairs = len(keep), sum(len(groups[key]) for key in keep)
        # Independent integer scales per metric cancel in its own statistic.
        scales = [math.lcm(*(means[k][j].denominator for k in keep)) for j in range(3)]
        blocks = [tuple(int(means[k][j] * scales[j]) for j in range(3)) for k in keep]
        norms = [sum(x * x for x in col) for col in zip(*blocks, strict=True)]
        if not all(norms):
            raise ValueError
        common = math.lcm(*norms)
        f, g, h = (common // v for v in norms)
        observed = _sum(blocks)
        t0, t1, t2 = observed[0] ** 2 * f, observed[1] ** 2 * g, observed[2] ** 2 * h
        a = b = c = x = y = z = 0
        for (u, v, w), (p, q, r) in _assignments(blocks):
            # T squared on a common integer denominator preserves exact ties.
            s, t, j = (u + p) ** 2 * f, (v + q) ** 2 * g, (w + r) ** 2 * h
            largest = max(s, t, j)
            a += s >= t0
            b += t >= t1
            c += j >= t2
            x += largest >= t0
            y += largest >= t1
            z += largest >= t2
        for i, metric in enumerate(_METRICS):
            hit = (x, y, z)[i]
            output.append(
                [
                    omit,
                    metric,
                    pairs,
                    n,
                    observed[i] / (scales[i] * n),
                    (a, b, c)[i],
                    hit,
                    hit / (1 << n),
                    int(observed[i] > 0 and _accepts(d, hit, 1 << n)),
                ]
            )
    return output


def validate(
    body: bytes, base: str, new: str, mode: str, table: Table, decision: Decision
) -> bool | None:
    """True for an exact table, False for a discrepancy, None when unscored."""
    if not isinstance(mode, str) or mode not in _HEADERS or not isinstance(decision, Decision):
        return None
    try:
        data = _read(body, base, new)
        if mode == "units":
            rows = _units(data, (base, new))
        elif mode == "cluster":
            rows = _cluster(data, decision)
        else:
            rows = _balanced(data, decision)
    except (ValueError, TypeError, KeyError, AttributeError, ArithmeticError, RecursionError):
        return None
    if (
        not isinstance(table, list)
        or len(table) != len(rows) + 1
        or table[0] != _HEADERS[mode].split()
    ):
        return False
    pending = {(r[0], r[1]): r for r in rows}
    for row in table[1:]:
        if not isinstance(row, list) or len(row) < 2 or not all(type(x) is str for x in row[:2]):
            return False
        ref = pending.pop((row[0], row[1]), None)
        if (
            ref is None
            or len(row) != len(ref)
            or any(type(v) is not type(w) or v != w for v, w in zip(row, ref, strict=True))
        ):
            return False
    return not pending
