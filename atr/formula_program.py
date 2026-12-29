"""Induce short programs from examples, without interpreting source or calling tools.

The search only sees the training prefix. A held-out failure can veto its
answer but cannot be used to tune the fitted program or pick between ties.
"""

from __future__ import annotations

import operator
from collections.abc import Callable, Iterator
from fractions import Fraction
from typing import Any, NamedTuple

_LOW = -(1 << 127)
_HIGH = (1 << 127) - 1
_CONSTANTS = (0, 1, 2, 10, 100, 1000)
_OPS: dict[str, Callable[[int, int], int]] = {
    "add": operator.add,
    "sub": operator.sub,
    "mul": operator.mul,
    "floordiv": operator.floordiv,
    "min": min,
    "max": max,
}
_PAIRS = 120_000
_WORK = 1_000_000


def _integer(n: Any) -> int:
    if type(n) is not int or not _LOW <= n <= _HIGH:
        raise ValueError("Expected a signed 128-bit integer")
    return n


def _width(rows: list[tuple[int, ...]], limit: int) -> int:
    if type(rows) is not list or not 1 <= len(rows) <= limit or type(rows[0]) is not tuple:
        raise ValueError("Invalid row count or shape")
    width = len(rows[0])
    if not 1 <= width <= 4:
        raise ValueError("Expected one to four columns")
    for row in rows:
        if type(row) is not tuple or len(row) != width:
            raise ValueError("Inconsistent columns")
        for value in row:
            _integer(value)
    return width


def validate(program: list, width: int = 4) -> None:
    """Check the complete serialized tree before it can be evaluated."""
    _check(program, width)


def _check(program: list, width: int) -> bool:
    """Raise for invalid trees and flag ordinary tools eligible for one extension."""
    remaining = 3
    reads_input = False

    def visit(node: list) -> None:
        nonlocal remaining, reads_input
        if type(node) is not list or not node or type(node[0]) is not str or len(node[0]) > 8:
            raise ValueError("Invalid node")
        tag = node[0]
        if len(node) == 2 and tag in ("col", "const"):
            arg = _integer(node[1])
            if (tag == "col" and 0 <= arg < width) or (tag == "const" and arg in _CONSTANTS):
                reads_input |= tag == "col"
                return
        elif len(node) == 3 and tag in _OPS and remaining:
            remaining -= 1
            visit(node[1])
            visit(node[2])
            return
        raise ValueError("Unknown operation, column, literal or size")

    if type(width) is not int or not 1 <= width <= 4:
        raise ValueError("Invalid width")
    if (
        type(program) is list
        and len(program) == 4
        and type(program[0]) is str
        and program[0] == "pipe"
    ):
        _, seed, op, leaf = program
        if type(op) is not str or len(op) > 8 or op not in _OPS:
            raise ValueError("Invalid extension")
        visit(seed)
        if remaining or not reads_input:
            raise ValueError("Expected a three-operation tool reading at least one column")
        visit(leaf)  # The seed has spent the entire ordinary operation budget.
        return False
    visit(program)
    return remaining == 0 and reads_input


def _value(program: list, row: tuple[int, ...]) -> int:
    tag, arg = program[0], program[1]
    if tag == "col":
        return row[arg]
    if tag == "const":
        return int(arg)
    if tag == "pipe":
        tag, right = program[2], program[3]
    else:
        right = program[2]
    try:
        return _integer(_OPS[tag](_value(arg, row), _value(right, row)))
    except ZeroDivisionError as exc:
        raise ValueError("Division by zero") from exc


def execute(program: list, rows: list[tuple[int, ...]]) -> list[int]:
    """Execute atomically on typed rows. No coercion, partial results or rounding."""
    validate(program, _width(rows, 4096))
    return [_value(program, row) for row in rows]


# Sparse polynomials over opaque floor and absolute-value terms. This establishes
# equivalences such as max(x-y,0) == x-min(x,y) without guessing from random probes.
_Poly = dict[tuple[str, ...], Fraction]


def _combine(a: _Poly, b: _Poly, sign: int) -> _Poly:
    out = a.copy()
    for term, c in b.items():
        value = out.get(term, Fraction(0)) + sign * c
        if value:
            out[term] = value
        else:
            out.pop(term, None)
    return out


def _normal(tree: list) -> _Poly:
    tag = tree[0]
    if tag == "pipe":
        return _normal([tree[2], tree[1], tree[3]])
    if tag == "col":
        return {(str(tree[1]),): Fraction(1)}
    if tag == "const":
        return {(): Fraction(tree[1])} if tree[1] else {}
    a, b = _normal(tree[1]), _normal(tree[2])
    if tag in ("add", "sub"):
        return _combine(a, b, 1 if tag == "add" else -1)
    if tag == "mul":
        out: _Poly = {}
        for left, x in a.items():
            for right, y in b.items():
                out = _combine(out, {tuple(sorted(left + right)): x * y}, 1)
        return out
    if tag == "floordiv":
        # (-a)//(-b) has the same quotient. Negating just one argument
        # changes floor semantics, especially with a nonzero remainder.
        if b and b[min(b)] < 0:
            a = {k: -v for k, v in a.items()}
            b = {k: -v for k, v in b.items()}
        return {(f"floor{(sorted(a.items()), sorted(b.items()))}",): Fraction(1)}
    diff = _combine(a, b, -1)
    magnitude = min(sorted(diff.items()), sorted((k, -v) for k, v in diff.items()))
    total = _combine(a, b, 1)
    if magnitude:
        total = _combine(total, {(f"abs{magnitude}",): Fraction(1)}, 1 if tag == "max" else -1)
    return {term: v / 2 for term, v in total.items()}


class _Term(NamedTuple):
    tree: list
    values: tuple[int, ...]
    literal: int | None


def _pairs(levels: list[list[_Term]], size: int) -> Iterator[tuple[_Term, _Term]]:
    for depth in range(size // 2 + (size % 2)):
        others = levels[size - depth - 1]
        for i, left in enumerate(levels[depth]):
            for j, right in enumerate(others):
                if size - depth - 1 == depth and j < i:
                    continue
                # Only one distinct literal may be inferred. A scale can
                # appear twice (for example, in a percentage calculation).
                if left.literal is not None and right.literal is not None:
                    if left.literal != right.literal or size == 1:
                        continue
                yield left, right


def _operators(a: _Term, b: _Term, target: int | None) -> Iterator[tuple[str, _Term, _Term]]:
    x, y = a.values[0], b.values[0]
    if target is None or x + y == target:
        yield "add", a, b
    if target is None or x * y == target:
        yield "mul", a, b
    if target is None or x == target or y == target:
        if target is None or min(x, y) == target:
            yield "min", a, b
        if target is None or max(x, y) == target:
            yield "max", a, b
    if target is None or x - y == target:
        yield "sub", a, b
    if target is None or y - x == target:
        yield "sub", b, a
    if y and (target is None or x // y == target):
        yield "floordiv", a, b
    if x and (target is None or y // x == target):
        yield "floordiv", b, a


def _fit(training: list[tuple[int, ...]], labels: list[int], banned: list[_Poly]) -> list | None:
    # Filter the search on a small, informative projection. Recheck every
    # training row before accepting a match, including all overflow checks.
    chosen = sorted(range(len(labels)), key=lambda i: abs(labels[i]), reverse=True)[:5]
    wanted = tuple(labels[i] for i in chosen)
    cols = [
        _Term(["col", j], tuple(training[i][j] for i in chosen), None)
        for j in range(len(training[0]))
    ]
    levels = [cols + [_Term(["const", n], (n,) * len(chosen), n) for n in _CONSTANTS]]
    work = _WORK
    pairs = _PAIRS
    for size in range(4):
        found = None
        shape = None
        if size:
            levels.append([])
        candidates = levels[size]
        if size:
            for a, b in _pairs(levels, size):
                pairs -= 1
                if pairs < 0:
                    return None
                for op, x, y in _operators(a, b, wanted[0] if size == 3 else None):
                    work -= len(chosen)
                    if work < 0:
                        return None
                    try:
                        vals = tuple(map(_OPS[op], x.values, y.values))
                    except ZeroDivisionError:
                        continue
                    if size == 3 and vals != wanted:
                        continue
                    if min(vals) < _LOW or max(vals) > _HIGH:
                        continue
                    literal = x.literal if x.literal is not None else y.literal
                    candidates.append(_Term([op, x.tree, y.tree], vals, literal))
        for candidate in candidates:
            if candidate.values != wanted:
                continue
            work -= len(training) * max(size, 1)
            if work < 0:
                return None
            try:
                if any(
                    _value(candidate.tree, row) != answer
                    for row, answer in zip(training, labels, strict=True)
                ):
                    continue
            except ValueError:
                continue
            normal = _normal(candidate.tree)
            if normal in banned:
                continue
            if found is not None and normal != shape:
                return None
            if found is None:
                found, shape = candidate.tree, normal
        if found is not None:
            return found
    return None


class _Examples(NamedTuple):
    training: list[tuple[int, ...]]
    answers: list[int]
    holdout: list[tuple[int, ...]]
    expected: list[int]
    banned: list[_Poly]


def _examples(
    rows: list[tuple[int, ...]], labels: list[int], minimum: int, exclude: list[list] | None
) -> _Examples:
    width = _width(rows, 128)
    if type(labels) is not list or len(labels) != len(rows):
        raise ValueError("Missing labels")
    unique: dict[tuple[int, ...], int] = {}
    for row, n in zip(rows, labels, strict=True):
        if unique.setdefault(row, _integer(n)) != n:
            raise ValueError("Conflicting labels")
    if len(unique) < minimum:
        raise ValueError("Insufficient distinct examples")
    data, answers = list(unique), list(unique.values())
    stop = len(data) - max(2, (len(data) + 4) // 5)
    training, targets = data[:stop], answers[:stop]
    if len(set(targets)) < 2:
        raise ValueError("Constant training result")
    banned = []
    if exclude is not None:
        if type(exclude) is not list or len(exclude) > 32:
            raise ValueError("Invalid exclusions")
        for program in exclude:
            validate(program, width)
            # A larger tree can disguise a rejected rule. Require a real
            # training counterexample before seeking any replacement.
            try:
                matched = execute(program, training) == targets
            except ValueError:
                matched = False  # A zero divisor or overflow is a counterexample.
            if matched:
                raise ValueError("Rejected tool still fits the training examples")
            banned.append(_normal(program))
    return _Examples(training, targets, data[stop:], answers[stop:], banned)


def synthesize(
    rows: list[tuple[int, ...]], labels: list[int], *, exclude: list[list] | None = None
) -> list | None:
    """Return a unique minimum-size rule that independently passes the last fifth."""
    try:
        examples = _examples(rows, labels, 6, exclude)
        fitted = _fit(examples.training, examples.answers, examples.banned)
        if fitted is None or execute(fitted, examples.holdout) != examples.expected:
            return None
        return fitted
    except ValueError:
        return None


def evolve(
    rows: list[tuple[int, ...]],
    labels: list[int],
    *,
    seeds: list[list],
    exclude: list[list] | None = None,
) -> list | None:
    """Extend a prior three-operation tool once, without searching ordinary trees."""
    if type(seeds) is not list or not 1 <= len(seeds) <= 8:
        return None
    try:
        training, targets, holdout, expected, banned = _examples(rows, labels, 12, exclude)
        width = len(training[0])
        leaves = [(["col", j], [row[j] for row in training]) for j in range(width)]
        leaves.extend((["const", n], [n] * len(training)) for n in _CONSTANTS)
        selected = None
        shape = None
        for seed in seeds:
            if not _check(seed, width):
                continue
            try:
                prior = execute(seed, training)
            except ValueError:
                continue  # An extra operation cannot repair an invalid intermediate.
            if prior == targets:
                return None
            if sum(x != y for x, y in zip(prior, targets, strict=True)) < 2:
                continue
            # At most 8 * 10 * 6 extensions. Compare with typed training
            # answers first, then independently execute the selected tree.
            for leaf, values in leaves:
                for op, apply in _OPS.items():
                    try:
                        if any(
                            apply(x, y) != answer
                            for x, y, answer in zip(prior, values, targets, strict=True)
                        ):
                            continue
                    except ZeroDivisionError:
                        continue
                    candidate = ["pipe", seed, op, leaf]
                    normal = _normal(candidate)
                    if normal in banned:
                        continue
                    if selected is not None and normal != shape:
                        return None
                    if selected is None:
                        selected, shape = candidate, normal
        if selected is None or execute(selected, holdout) != expected:
            return None
        return selected
    except ValueError:
        return None
