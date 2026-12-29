"""Paired delivery ledgers with correlated outcomes and two distinct estimands."""

from __future__ import annotations

import math
from collections import defaultdict
from fractions import Fraction
from typing import Any

from atr.delivery_study import _holm
from atr.inference_contract import Decision
from atr.paired_costs import Pair, _pairs, _permutation
from atr.paired_inference import _flip

_FIELDS = {"noncached": "cost", "total": "total", "ms": "ms"}
Table = list[list[Any]]


def _units(pairs: list[Pair], batches: list[str], arms: tuple[str, str]) -> Table:
    table: Table = [
        "batch arm pairs tasks successes noncached followup total ms unit_noncached unit_total unit_ms".split()
    ]
    for group in ["all", *batches]:
        for i, arm in enumerate(arms):
            obs = [r[i] for r in pairs if group == "all" or r[i].batch == group]
            passed = sum(r.success for r in obs)
            total = [sum(getattr(r, k) for r in obs) for k in _FIELDS.values()]
            table.append(
                [
                    group,
                    arm,
                    len(obs),
                    len({r.name for r in obs}),
                    passed,
                    total[0],
                    sum(r.followup for r in obs),
                    *total[1:],
                    *(v / passed if passed else None for v in total),
                ]
            )
    return table


def _cluster(pairs: list[Pair], batches: list[str], decision: Decision) -> Table:
    table: Table = ["scenario metric tasks valid extreme difference p holm supported".split()]
    budget = 6_000_000
    for omitted in ["all", *batches]:
        selected = [p for p in pairs if p[0].batch != omitted]
        tasks = len({a.name for a, _ in selected})
        budget -= len(_FIELDS) << tasks
        if not tasks or budget < 0 or not all(any(p[i].success for p in selected) for i in (0, 1)):
            raise ValueError("undefined cost or excessive enumeration")
        results = [_permutation(selected, decision, k) for k in _FIELDS.values()]
        adjusted = _holm([Fraction(r["extreme"], r["valid"]) for r in results])
        for label, r, tail in zip(_FIELDS, results, adjusted, strict=True):
            table.append(
                [
                    omitted,
                    label,
                    tasks,
                    r["valid"],
                    r["extreme"],
                    r["difference"],
                    r["p"],
                    float(tail),
                    int(r["difference"] > 0 and decision.accepts(tail)),
                ]
            )
    return table


def _balanced(pairs: list[Pair], decision: Decision) -> Table:
    """Select complete successes, then scale task means to integers before exact comparisons."""
    groups: dict[str, list[Pair]] = defaultdict(list)
    for a, b in pairs:
        if a.success and b.success:
            groups[a.name].append((a, b))
    if "all" in groups or not 2 <= len(groups) <= 16:
        raise ValueError("task deletion needs distinct, bounded groups")
    scale = math.lcm(*(len(items) for items in groups.values()))
    contrasts = {
        name: {
            label: (scale // len(items)) * sum(getattr(a, k) - getattr(b, k) for a, b in items)
            for label, k in _FIELDS.items()
        }
        for name, items in groups.items()
    }
    table: Table = [
        "scenario metric pairs tasks mean_difference raw_extreme maxT_extreme adjusted_p supported".split()
    ]
    for omitted in ["all", *sorted(groups)]:
        names = [k for k in groups if k != omitted]
        count = sum(len(groups[k]) for k in names)
        data = {label: [(contrasts[k][label], 0) for k in names] for label in _FIELDS}
        tails = _flip(data, decision)
        n = len(names)
        for label, t in tails.items():
            average = sum(a for a, _ in data[label]) / (n * scale)
            # These probabilities have an exactly representable binary denominator.
            table.append(
                [
                    omitted,
                    label,
                    count,
                    n,
                    average,
                    int(t["raw_p"] * (1 << n)),
                    int(t["adjusted_p"] * (1 << n)),
                    t["adjusted_p"],
                    int(average > 0 and t["significant"]),
                ]
            )
    return table


def outcomes(body: bytes, base: str, new: str, mode: str, decision: Decision) -> Table:
    try:
        pairs = _pairs(body, base, new, metrics=True)
        batches = sorted({a.batch for a, _ in pairs})
        if len(batches) > 32:
            return []
        if mode == "units":
            return _units(pairs, batches, (base, new))
        if mode == "cluster":
            return _cluster(pairs, batches, decision)
        if mode == "balanced":
            return _balanced(pairs, decision)
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError):
        return []
    return []
