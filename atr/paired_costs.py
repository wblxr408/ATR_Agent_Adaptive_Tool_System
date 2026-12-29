"""Analyze matched trial ledgers. Failed attempts consume resources too."""

from __future__ import annotations

import json
import re
from collections import defaultdict
from dataclasses import dataclass
from fractions import Fraction
from typing import Any

from atr.inference_contract import DEFAULT_DECISION, Decision

Report = dict[str, Any]


def _identifier(s: str) -> str:
    if (
        not isinstance(s, str)
        or not re.fullmatch(r"[\w][\w.-]{0,59}", s)
        or re.search(
            r"secret|password|email|private|token[_-]?key|github_pat_|^sk-|patient|phone|customer|person|user_id",
            s,
            re.I,
        )
    ):
        raise ValueError
    return s


def _net(row: Report) -> int:
    units = [row[k] for k in ("input_tokens", "cached_input_tokens", "output_tokens")]
    if any(type(x) is not int or not 0 <= x <= 2**53 for x in units):
        raise ValueError
    raw, hit, out = units
    if hit > raw or row.get("total_tokens", raw + out) != raw + out:
        raise ValueError
    return int(raw - hit + out)


@dataclass(frozen=True)
class Observation:
    batch: str
    name: str
    success: bool
    cost: int
    followup: int
    exception: str
    total: int = 0
    ms: int = 0


Pair = tuple[Observation, Observation]


def _unique(items: list[tuple[str, Any]]) -> Report:
    fields = dict(items)
    if len(fields) != len(items):
        raise ValueError
    return fields


def _pairs(body: bytes, base: str, new: str, *, metrics: bool = False) -> list[Pair]:
    if base == new or any(_identifier(s) in ("pairs", "exceptions") for s in (base, new)):
        raise ValueError
    rows = json.loads(body.decode("utf-8-sig"), object_pairs_hook=_unique)
    if not isinstance(rows, list) or not 2 <= len(rows) <= 4096:
        raise ValueError
    index: dict[tuple[str, str, int, str], dict[str, Observation]] = defaultdict(dict)
    for r in rows:
        batch, name, arm = (_identifier(r[k]) for k in ("batch", "name", "arm"))
        trial, spec, passed, checks = r["trial"], r["controls"], r["passed"], r["checks"]
        if (
            batch == "all"
            or arm not in (base, new)
            or type(trial) is not int
            or trial < 0
            or type(passed) is not bool
            or not isinstance(checks, dict)
            or any(type(v) is not bool for v in checks.values())
            or not isinstance(spec, (list, dict))
            or not spec
        ):
            raise ValueError
        key = (batch, name, trial, json.dumps(spec, sort_keys=True, allow_nan=False))
        pair = index[key]
        if arm in pair:
            raise ValueError
        cost = _net(r["usage"])
        later = 0
        if r.get("first_usage") is not None:
            first = r["first_usage"]
            later = cost - _net(first)
            if later < 0 or any(
                first[c] > r["usage"][c]
                for c in ("input_tokens", "cached_input_tokens", "output_tokens")
            ):
                raise ValueError
        exception = (
            f"{batch}/{name}/{trial}/{arm}"
            if not passed and checks and all(checks.values())
            else ""
        )
        duration = 0
        if metrics:
            from atr.delivery_metrics import COUNTERS, noncached

            duration = r["elapsed_ms"]
            if type(duration) is not int or not 0 <= duration <= 2**53:
                raise ValueError("missing or invalid elapsed time")
            noncached(r["usage"])
            if r.get("first_usage") is not None:
                first = r["first_usage"]
                noncached(first)
                noncached(
                    {
                        k: r["usage"][k] - first[k]
                        for k in COUNTERS
                        if k in first and k in r["usage"]
                    }
                )
        total = r["usage"]["input_tokens"] + r["usage"]["output_tokens"]
        pair[arm] = Observation(batch, name, passed, cost, later, exception, total, duration)
    return [(v[base], v[new]) for v in index.values()]


def _totals(pairs: list[Pair], arm: int) -> list[int]:
    items = [t[arm] for t in pairs]
    return [
        sum(x.success for x in items),
        sum(x.cost for x in items),
        sum(x.followup for x in items),
    ]


def _rates(pairs: list[Pair]) -> Report:
    x, a, _ = _totals(pairs, 0)
    y, b, _ = _totals(pairs, 1)
    matched = [(m, n) for m, n in pairs if m.success and n.success]
    c, d = _totals(matched, 0)[1], _totals(matched, 1)[1]
    attempt = (a - b) / a if a else None
    paired = (c - d) / c if c else None
    delivered = (a * y - b * x) / (a * y) if x * y * a else None
    known = [p for p in (attempt, paired, delivered) if p is not None]
    return dict(
        attempt=attempt,
        paired=paired,
        delivered=delivered,
        reversal=bool(known and min(known) < 0 < max(known)),
    )


def _permutation(pairs: list[Pair], decision: Decision, metric: str = "cost") -> Report:
    # With the combined totals fixed, only the left arm needs updating.
    # A Gray-code walk visits each assignment once, changing a single cluster.
    changes: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for a, b in pairs:
        block = changes[a.name]
        block[0] += b.success - a.success
        block[1] += getattr(b, metric) - getattr(a, metric)
    swaps = list(changes.values())
    if len(swaps) > 18:
        raise ValueError
    left, right = (sum(row[i].success for row in pairs) for i in (0, 1))
    cost, other = (sum(getattr(row[i], metric) for row in pairs) for i in (0, 1))
    n = left + right
    total = cost + other
    num, den = cost * right - other * left, left * right
    valid = extreme = 0
    for i in range(1 << len(swaps)):
        if i:
            bit = i & -i
            ds, dc = swaps[bit.bit_length() - 1]
            direction = -1 if (bit << 1) & i else 1
            left += ds * direction
            cost += dc * direction
        denom = left * (n - left)
        if denom:
            valid += 1
            if den and abs(cost * n - total * left) * den >= abs(num) * denom:
                extreme += 1
    return dict(
        tasks=len(swaps),
        valid=valid,
        extreme=extreme,
        difference=num / den if den else None,
        p=extreme / valid if valid and den else None,
        supported=bool(num > 0 and den and valid and decision.accepts(Fraction(extreme, valid))),
    )


def compare_costs(
    body: bytes, base: str, new: str, mode: str, *, decision: Decision = DEFAULT_DECISION
) -> Report:
    """The unit of exchange is the task across all batches and repetitions."""
    try:
        pairs = _pairs(body, base, new)
        groups = sorted({a.batch for a, _ in pairs})
        if len(groups) > 32:
            return {}
        output: Report = {}
        for group in ["all", *groups]:
            if mode == "exact":
                output[group] = _permutation([p for p in pairs if p[0].batch != group], decision)
                continue
            selected = [p for p in pairs if group == "all" or p[0].batch == group]
            if mode == "audit":
                output[group] = {
                    "pairs": len(selected),
                    base: _totals(selected, 0),
                    new: _totals(selected, 1),
                    "exceptions": sorted(r.exception for p in selected for r in p if r.exception),
                }
            elif mode == "savings":
                output[group] = _rates(selected)
            else:
                return {}
        return output
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError, OverflowError):
        return {}
