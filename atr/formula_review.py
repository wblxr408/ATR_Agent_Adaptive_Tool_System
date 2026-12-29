"""Independently check generated integer programs and all returned predictions."""

from __future__ import annotations

from fractions import Fraction
from math import floor

_MIN = -(1 << 127)
_MAX = (1 << 127) - 1
_BINARY = ("add", "sub", "mul", "floordiv", "min", "max")


def _number(value: object) -> bool:
    return type(value) is int and _MIN <= value <= _MAX


def _tree(program: list, width: int) -> list[tuple[str, int]]:
    """Read a bounded tree once. A cycle also exhausts the three-operation budget."""
    todo = [program]
    reverse = []
    operations = 0
    while todo:
        node = todo.pop()
        if type(node) is not list or len(node) not in (2, 3) or type(node[0]) is not str:
            raise ValueError
        op = node[0]
        if len(node) == 2:
            value = node[1]
            if type(value) is not int or not (
                (op == "col" and 0 <= value < width)
                or (op == "const" and value in (0, 1, 2, 10, 100, 1000))
            ):
                raise ValueError
            reverse.append((op, value))
        else:
            operations += 1
            if operations > 3 or op not in _BINARY:
                raise ValueError
            reverse.append((op, 0))
            todo.extend((node[1], node[2]))
    reverse.reverse()
    return reverse


def _postfix(program: list, width: int) -> list[tuple[str, int]]:
    """A pipe extends one ordinary three-operation tree with one leaf and one operator."""
    if type(program) is not list or len(program) != 4:
        return _tree(program, width)
    tag, seed, op, leaf = program
    if type(tag) is not str or tag != "pipe" or type(op) is not str or op not in _BINARY:
        raise ValueError
    terms = _tree(seed, width)
    # A full binary tree with three operations has four leaves.
    if len(terms) != 7 or not any(name == "col" for name, _ in terms):
        raise ValueError
    tail = _tree(leaf, width)
    if len(tail) != 1:
        raise ValueError
    return [*terms, *tail, (op, 0)]


def _review(terms: list[tuple[str, int]], row: tuple[int, ...]) -> Fraction:
    """Use exact rational arithmetic, independent of the synthesis engine's integer evaluator."""
    stack: list[Fraction] = []
    for op, index in terms:
        if op in ("col", "const"):
            stack.append(Fraction(row[index] if op == "col" else index))
            continue
        right, left = stack.pop(), stack.pop()
        match op:
            case "add":
                value = left + right
            case "sub":
                value = left - right
            case "mul":
                value = left * right
            case "floordiv":
                value = Fraction(floor(left / right))
            case "min":
                value = min(left, right)
            case "max":
                value = max(left, right)
            case _:
                raise ValueError
        if not _MIN <= value.numerator <= _MAX:
            raise ValueError
        stack.append(value)
    return stack[0]


def verify(
    program: list, rows: list[tuple[int, ...]], expected: list[int | None], actual: list[int]
) -> bool:
    """Accept only exact, in-range recomputations consistent with every observed label."""
    if (
        type(rows) is not list
        or type(expected) is not list
        or type(actual) is not list
        or not 1 <= len(rows) <= 4096
        or len(rows) != len(expected)
        or len(rows) != len(actual)
        or type(rows[0]) is not tuple
        or not 1 <= len(rows[0]) <= 4
    ):
        return False
    width = len(rows[0])
    try:
        terms = _postfix(program, width)
        for row, known, answer in zip(rows, expected, actual, strict=True):
            if (
                type(row) is not tuple
                or len(row) != width
                or not all(map(_number, row))
                or not _number(answer)
                or (known is not None and (not _number(known) or known != answer))
            ):
                return False
            if answer != _review(terms, row):
                return False
    except (ArithmeticError, ValueError):
        return False
    return True
