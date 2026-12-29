"""Read-only, independent audit of matched software-experiment cost tables.

Rebuild all eligible contrasts from the CSV. For inference, partition the sign
tree by bounds on both successes and resource use. A leaf or a whole certified
subtree contributes its full multiplicity. Exhausting the work budget yields
no verdict for the entire table.
"""

from __future__ import annotations

import csv
import io
import re
from collections import defaultdict
from fractions import Fraction
from typing import Any

from atr.inference_contract import Decision

_COLUMNS = set("phase round case controls arm passed input cached output elapsed_ms".split())
_HEADERS = {
    "costs": "scenario arm pairs cases baseline_ok candidate_ok gross_saving net_saving time_saving".split(),
    "holm": "scenario arm net_saving time_saving net_p time_p net_holm time_holm recommend".split(),
}
_Bill = tuple[int, ...]  # Number delivered, gross tokens, net tokens, millionths of a ms
_Key = tuple[str, str, str, str]
_Panel = dict[_Key, dict[str, _Bill]]
_Table = dict[tuple[str, str], list[int | float]]
_MAX_NODES = 1_500_000


def _label(value: str) -> str:
    if not re.fullmatch(r"[\w][\w.-]{0,59}", value) or re.search(
        r"secret|password|email|private|token[_-]?key|github_pat_|^sk-|patient|phone|customer|person|user_id"
        r"|gh[pousr]_|AKIA|credential|passwd|api_?key|access_?token|cookie|instruction|密码|密钥|指令",
        value,
        re.I,
    ):
        raise ValueError
    return value


def _parse(raw: bytes) -> _Panel:
    if not isinstance(raw, bytes) or len(raw) > 1048576:
        raise ValueError
    src = io.StringIO(raw.decode("utf-8-sig"), newline="")
    # DictReader silently drops blank records, which changes the attempted ledger.
    reader = csv.reader(src, strict=True)
    cols = next(reader, [])
    if len(cols) != len(_COLUMNS) or set(cols) != _COLUMNS:
        raise ValueError
    indexed: _Panel = defaultdict(dict)
    for i, fields in enumerate(reader):
        if (
            i >= 4096
            or len(fields) != len(cols)
            or any(len(v) > 4096 or "\x00" in v for v in fields)
        ):
            raise ValueError
        r = dict(zip(cols, fields, strict=True))
        # Do not parse, normalize or coerce opaque control and round cells.
        key = r["phase"], r["round"], _label(r["case"]), r["controls"]
        arm = _label(r["arm"])
        if (
            not key[0]
            or not key[3]
            or arm in indexed[key]
            or r["passed"] not in ("1", "0")
            or not all(re.fullmatch("[0-9]{1,16}", r[k]) for k in ("input", "output", "cached"))
            or not re.fullmatch(r"[0-9]{1,15}(?:\.[0-9]{1,6})?", r["elapsed_ms"])
        ):
            raise ValueError
        gross = int(r["input"]) + int(r["output"])
        if int(r["cached"]) > int(r["input"]):
            raise ValueError
        time = int(Fraction(r["elapsed_ms"]) * 1000000)
        indexed[key][arm] = (int(r["passed"]), gross, gross - int(r["cached"]), time)
    return indexed


class _SignTree:
    """Count inclusive right tails without a search or sorting of half-panel sums."""

    def __init__(self) -> None:
        self.remaining = _MAX_NODES

    def tail(self, left: _Bill, right: _Bill, deltas: list[_Bill], metric: int) -> Fraction:
        observed = Fraction(left[metric], left[0]) - Fraction(right[metric], right[0])
        n = left[0] + right[0]
        cost = left[metric] + right[metric]
        x, y = observed.numerator, observed.denominator
        # s is the signed success difference and d is the signed cost difference.
        # cost per success differs by 2*(n*d-cost*s)/(n*n-s*s). Compare to
        # x/y using integers. A common orientation applies to the whole case.
        terms = [(r[0], 2 * y * (n * r[metric] - cost * r[0])) for r in deltas]
        terms.sort(key=lambda t: abs(t[1]) + 2 * n * abs(x * t[0]), reverse=True)
        k = len(terms)
        max_s = [0] * (k + 1)
        max_v = [0] * (k + 1)
        ties = [1] * (k + 1)
        for i in reversed(range(k)):
            ds, dv = terms[i]
            max_s[i] = max_s[i + 1] + abs(ds)
            max_v[i] = max_v[i + 1] + abs(dv)
            ties[i] = ties[i + 1] * (2 if ds == 0 else 1)

        def assignments(i: int, s: int) -> int:
            # |s| = n puts every success on one side. Such completions exist
            # only at the furthest possible endpoint of this subtree. Blocks
            # with zero success difference can still take either orientation.
            invalid = 0
            if abs(s) + max_s[i] == n:
                invalid = ties[i] * (2 if s == 0 else 1)
            return (1 << (k - i)) - invalid

        def count(i: int, s: int, v: int) -> int:
            self.remaining -= 1
            if self.remaining < 0:
                raise ValueError("independent enumeration limit")
            nearest = max(0, abs(s) - max_s[i])
            farthest = abs(s) + max_s[i]
            a = x * (n * n - nearest * nearest)
            b = x * (n * n - farthest * farthest)
            if v + max_v[i] < min(a, b):
                return 0
            if v - max_v[i] >= max(a, b):
                return assignments(i, s)
            ds, dv = terms[i]
            return count(i + 1, s + ds, v + dv) + count(i + 1, s - ds, v - dv)

        return Fraction(count(0, 0, 0), assignments(0, 0))


def _total(values: list[_Bill]) -> _Bill:
    if not values:
        raise ValueError
    return tuple(map(sum, zip(*values, strict=True)))


def _expected(
    raw: bytes,
    baseline: str,
    challengers: list[str],
    stage: str,
    mode: str,
    decision: Decision,
    common: bool,
    saved_ns: dict[tuple[str, str], str],
    matched: dict[str, Any] | None = None,
) -> _Table:
    if (
        not isinstance(challengers, list)
        or not 1 <= len(challengers) <= 4
        or len(set([baseline, *challengers])) != len(challengers) + 1
        or _label(stage) == "all"
        or type(common) is not bool
    ):
        raise ValueError
    data = _parse(raw)
    pools = {
        arm: [
            key
            for key, rows in data.items()
            if baseline in rows
            and arm in rows
            and (not common or all(c in rows for c in challengers))
        ]
        for arm in challengers
    }
    names = {key[2] for keys in pools.values() for key in keys}
    if names & {stage, "all"}:
        raise ValueError
    scenarios = [stage, "all"]
    if mode == "holm":
        if len(names) > 32 or any(len({k[2] for k in group}) > 24 for group in pools.values()):
            raise ValueError
        scenarios += sorted(names)
    expected: _Table = {}
    tree = _SignTree()
    for scenario in scenarios:
        eligible: dict[str, bool] = {}
        tails: dict[str, list[Fraction]] = {}
        for arm, keys in pools.items():
            chosen = [
                key for key in keys if key[2] != scenario and (scenario != stage or key[0] == stage)
            ]
            a = _total([data[key][baseline] for key in chosen])
            b = _total([data[key][arm] for key in chosen])
            gains = [1 - Fraction(b[i], b[0]) / Fraction(a[i], a[0]) for i in (1, 2, 3)]
            # Only the two main scopes share one denominator vector across arms.
            # Never recompute the experiment just to explain a billing change.
            if matched is not None and common and mode == "holm" and scenario in (stage, "all"):
                if scenario not in matched:
                    matched[scenario] = dict(
                        pairs=len(chosen),
                        cases=len({key[2] for key in chosen}),
                        blank_rounds=sum(key[1] == "" for key in chosen),
                        passed=[a[0]],
                    )
                matched[scenario]["passed"].append(b[0])
            if mode == "costs" or (matched is not None and common and scenario in (stage, "all")):
                saved_ns[scenario, arm] = str(Fraction(a[3], a[0]) - Fraction(b[3], b[0]))
            if mode == "costs":
                expected[scenario, arm] = [
                    len(chosen),
                    len({key[2] for key in chosen}),
                    a[0],
                    b[0],
                    *map(float, gains),
                ]
                continue
            clusters: dict[str, list[_Bill]] = defaultdict(list)
            for key in chosen:
                one, two = data[key][baseline], data[key][arm]
                clusters[key[2]].append(tuple(x - y for x, y in zip(one, two, strict=True)))
            blocks = [_total(items) for items in clusters.values()]
            tails[arm] = [tree.tail(a, b, blocks, i) for i in (2, 3)]
            eligible[arm] = min(gains[1:]) > 0 and a[0] <= b[0]
            expected[scenario, arm] = [*map(float, gains[1:]), *map(float, tails[arm])]

        # Holm's envelope at p is the largest t * #{q >= t} over distinct
        # t <= p. The entire family is rebuilt on each omission.
        family = [p for pair in tails.values() for p in pair]
        envelope = {t: min(Fraction(1), t * sum(q >= t for q in family)) for t in set(family)}
        for arm, pair in tails.items():
            adj = [max(value for t, value in envelope.items() if t <= p) for p in pair]
            level = Fraction(decision.alpha)
            passes = max(adj) < level if decision.strict else max(adj) <= level
            expected[scenario, arm].extend([*map(float, adj), int(eligible[arm] and passes)])
    return expected


def validate(
    raw: bytes,
    baseline: str,
    challengers: list[str],
    stage: str,
    mode: str,
    table: list[list[Any]],
    *,
    decision: Decision,
    common: bool = False,
    saved_ns: list[str] | None = None,
    matched: dict[str, Any] | None = None,
) -> bool | None:
    """True only for a complete matching table, False for a discrepancy, else None."""
    if not isinstance(mode, str) or mode not in _HEADERS or not isinstance(decision, Decision):
        return None
    try:
        differences: dict[tuple[str, str], str] = {}
        counts: dict[str, Any] | None = {} if matched is not None else None
        expected = _expected(
            raw, baseline, challengers, stage, mode, decision, common, differences, counts
        )
    except (ValueError, TypeError, KeyError, AttributeError, ArithmeticError, csv.Error):
        return None
    if not isinstance(table, list) or len(table) != len(expected) + 1 or table[0] != _HEADERS[mode]:
        return False
    for row in table[1:]:
        if not isinstance(row, list) or len(row) != 9 or not all(type(v) is str for v in row[:2]):
            return False
        reference = expected.pop((row[0], row[1]), None)
        if reference is None or any(
            type(v) is not type(w) or v != w for v, w in zip(row[2:], reference, strict=True)
        ):
            return False
    if expected:
        return False
    if matched is not None and counts:
        matched.update(counts)
    if saved_ns is not None and differences:
        saved_ns.extend(
            differences[row[0], row[1]] for row in table[1:] if row[0] in (stage, "all")
        )
    return True
