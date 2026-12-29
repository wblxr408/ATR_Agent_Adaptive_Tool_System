"""Exact paired delivery costs for unbalanced multi-arm software trials.

Match raw phase, round, case and control cells per contrast or across all
requested arms. Keep failed attempts in cost sums. A case is one cluster across
phases. Condition each right tail on swaps with successes on both sides.
"""

from __future__ import annotations

import csv
import io
import re
from bisect import bisect_left
from collections import defaultdict
from fractions import Fraction
from typing import Any, NamedTuple

from atr.inference_contract import DEFAULT_DECISION, Decision
from atr.paired_costs import _identifier

_COLUMNS = "phase round case controls arm passed input cached output elapsed_ms".split()
_COSTS = (
    "scenario arm pairs cases baseline_ok candidate_ok gross_saving net_saving time_saving".split()
)
_HOLM = "scenario arm net_saving time_saving net_p time_p net_holm time_holm recommend".split()


class _Bill(NamedTuple):
    ok: int
    gross: int
    net: int
    time: int

    def plus(self, other: _Bill) -> _Bill:
        return _Bill(
            self.ok + other.ok,
            self.gross + other.gross,
            self.net + other.net,
            self.time + other.time,
        )


_ZERO = _Bill(0, 0, 0, 0)
_Key = tuple[str, str, str, str]
_Pair = tuple[_Bill, _Bill]
_Block = tuple[int, int, int]


def _safe_key(name: str) -> str:
    if re.search(
        r"gh[pousr]_|AKIA|credential|passwd|api_?key|access_?token|cookie|instruction|密码|密钥|指令",
        name,
        re.I,
    ):
        raise ValueError
    return _identifier(name)


def _bill(row: dict[str, str]) -> _Bill:
    nums = [row[k] for k in ("input", "cached", "output")]
    delay = row["elapsed_ms"]
    if (
        row["passed"] not in {"0", "1"}
        or any(not re.fullmatch("[0-9]{1,16}", s) for s in nums)
        or not re.fullmatch(r"[0-9]{1,15}(?:\.[0-9]{1,6})?", delay)
    ):
        raise ValueError
    before, hit, out = map(int, nums)
    if hit > before:
        raise ValueError
    main, _, rest = delay.partition(".")
    return _Bill(
        int(row["passed"]), before + out, before + out - hit, int(main + rest.ljust(6, "0"))
    )


def _read(raw: bytes) -> dict[str, dict[_Key, _Bill]]:
    if len(raw) > 1048576:
        raise ValueError
    reader = csv.reader(io.StringIO(raw.decode("utf-8-sig"), newline=""), strict=True)
    fields = next(reader)
    if sorted(fields) != sorted(_COLUMNS):
        raise ValueError
    arms: dict[str, dict[_Key, _Bill]] = defaultdict(dict)
    for idx, cells in enumerate(reader):
        row = dict(zip(fields, cells, strict=True))
        key = (row["phase"], row["round"], _safe_key(row["case"]), row["controls"])
        arm = arms[_safe_key(row["arm"])]
        if (
            idx >= 4096
            or key in arm
            or not key[0]
            or not key[3]
            or any("\x00" in c or len(c) > 4096 for c in cells)
        ):
            raise ValueError
        arm[key] = _bill(row)
    return arms


def _states(swaps: list[_Block]) -> dict[int, tuple[list[int], list[int]]]:
    # Store the change on the baseline side of each half, by number of successes.
    states = [(0, 0, 0)]
    for ds, dn, dt in swaps:
        states.extend([(s + ds, n + dn, t + dt) for s, n, t in states])
    grouped: dict[int, tuple[list[int], list[int]]] = defaultdict(lambda: ([], []))
    for s, n, t in states:
        net, time = grouped[s]
        net.append(n)
        time.append(t)
    return grouped


def _tails(left: _Bill, right: _Bill, pairs: list[_Pair]) -> list[Fraction]:
    # Partition swaps in two. For each possible success count, a right tail
    # becomes a lower bound on the cost change. Integer products retain ties.
    changes = [(b.ok - a.ok, b.net - a.net, b.time - a.time) for a, b in pairs]
    middle = len(changes) // 2
    a, b = _states(changes[:middle]), _states(changes[middle:])
    if (1 << middle) * len(b) > 500000:
        raise ValueError
    for arrays in b.values():
        for arr in arrays:
            arr.sort()
    n = left.ok + right.ok
    norm = left.ok * right.ok
    extreme = [0, 0]
    valid = 0
    for sa, arr_a in a.items():
        for sb, arr_b in b.items():
            successes = left.ok + sa + sb
            den = successes * (n - successes)
            if not den:
                continue
            valid += len(arr_a[0]) * len(arr_b[0])
            for j, (x, y) in enumerate(((left.net, right.net), (left.time, right.time))):
                observed = x * right.ok - y * left.ok
                cutoff = observed * den + ((x + y) * successes - x * n) * norm
                limit = -(-cutoff // (n * norm))
                values = arr_b[j]
                extreme[j] += sum(len(values) - bisect_left(values, limit - v) for v in arr_a[j])
    return [Fraction(count, valid) for count in extreme]


def _holm(ps: list[Fraction]) -> list[Fraction]:
    adjusted = [Fraction(0)] * len(ps)
    greatest = Fraction(0)
    for rank, i in enumerate(sorted(range(len(ps)), key=ps.__getitem__)):
        greatest = min(Fraction(1), max(greatest, (len(ps) - rank) * ps[i]))
        adjusted[i] = greatest
    return adjusted


def _scenario(
    label: str, pools: dict[str, dict[_Key, _Pair]], mode: str, stage: str, decision: Decision
) -> list[list[Any]]:
    rows: list[list[Any]] = []
    probabilities: list[Fraction] = []
    eligible = []
    for arm, pool in pools.items():
        groups: dict[str, _Pair] = {}
        count = 0
        left = right = _ZERO
        for (phase, _, name, _controls), (a, b) in pool.items():
            if (label == stage and phase != stage) or name == label:
                continue
            first, second = groups.get(name, (_ZERO, _ZERO))
            groups[name] = first.plus(a), second.plus(b)
            count += 1
            left, right = left.plus(a), right.plus(b)
        if not left.ok or not right.ok:
            raise ValueError
        savings = [
            (x * right.ok - y * left.ok) / (x * right.ok)
            for x, y in zip(left[1:], right[1:], strict=True)
        ]
        if mode == "costs":
            rows.append([label, arm, count, len(groups), left.ok, right.ok, *savings])
        else:
            raw = _tails(left, right, list(groups.values()))
            probabilities.extend(raw)
            eligible.append(left.ok <= right.ok and min(savings[1:]) > 0)
            rows.append([label, arm, *savings[1:], *map(float, raw)])
    if mode == "holm":
        adjusted = _holm(probabilities)
        for i, row in enumerate(rows):
            pair = adjusted[2 * i : 2 * i + 2]
            row.extend([*map(float, pair), int(eligible[i] and decision.accepts(max(pair)))])
    return rows


def analyze(
    raw: bytes,
    baseline: str,
    challengers: list[str],
    stage: str,
    mode: str,
    *,
    decision: Decision = DEFAULT_DECISION,
    common: bool = False,
) -> list[list[Any]]:
    """Return a header and rows or no table for malformed or undefined contrasts.

    By default each challenger is paired separately with the baseline. Set common
    to restrict all comparisons to keys observed in every requested arm.
    In costs mode compare the selected phase and all phases. In holm mode also
    omit each case in the union of paired cases from all phases, restoring all
    other cases before the next omission. Reject missing observed denominators.
    """
    try:
        if (
            mode not in ("costs", "holm")
            or not 1 <= len(challengers) <= 4
            or len({baseline, *challengers}) != len(challengers) + 1
            or _safe_key(stage) == "all"
        ):
            return []
        arms = _read(raw)
        base = arms[baseline]
        if common:
            # Freeze support before forming clusters or computing any omissions.
            # An unsuccessful run still supplies a valid paired observation.
            base = {k: v for k, v in base.items() if all(k in arms[a] for a in challengers)}
            if not base:
                return []
        pools = {
            arm: {k: (v, arms[arm][k]) for k, v in base.items() if k in arms[arm]}
            for arm in challengers
        }
        names = {k[2] for pool in pools.values() for k in pool}
        if {stage, "all"} & names:
            return []
        scenarios = [stage, "all"]
        if mode == "holm":
            if len(names) > 32 or any(len({k[2] for k in p}) > 24 for p in pools.values()):
                return []
            scenarios.extend(sorted(names))
        output: list[list[Any]] = [list(_COSTS if mode == "costs" else _HOLM)]
        for label in scenarios:
            output.extend(_scenario(label, pools, mode, stage, decision))
        return output
    except (ValueError, KeyError, ArithmeticError, csv.Error, StopIteration, TypeError):
        return []
