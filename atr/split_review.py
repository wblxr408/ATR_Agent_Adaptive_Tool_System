"""Recognize only the generated split and independently reconcile its SQLite rows."""

from __future__ import annotations

import re
from collections import defaultdict
from typing import Any

from atr.apportion import statement

_NAME = r"[a-zA-Z_]\w{0,47}"
_IDENT = rf'("{_NAME}"|{_NAME})'
_TOKEN = re.compile(r'"[A-Za-z_]\w*"|\w+|\?\d+|<=|>=|\S', re.ASCII)


def _matches_split(actual: str, template: str) -> bool:
    """Check the whole operator, retaining punctuation and token boundaries.

    Only names quoted by the generator may lose quotes. ASC is optional at
    the existing ascending sort keys, never at the descending remainder.
    """
    expected = _TOKEN.findall(template)
    supplied = _TOKEN.findall(actual)
    index = 0
    for i, word in enumerate(expected):
        if index >= len(supplied):
            return False
        observed = supplied[index]
        if word != observed and not (word.startswith('"') and word[1:-1] == observed):
            return False
        index += 1
        if (
            index < len(supplied)
            and supplied[index] == "ASC"
            and (
                (word == "k" and expected[i - 3 : i] == ["r", "DESC", ","])
                or (word in ("g", "k") and i >= len(expected) - 3)
            )
        ):
            index += 1
    return index == len(supplied)


def allowance_index(sql: str) -> int | None:
    """A nonrecursive CTE prefix may supply the input. The split itself must match in full."""
    if "atr_input(" not in sql:
        return None
    normalized = " ".join(sql.split())
    head = re.match(r"WITH (?:RECURSIVE )?", normalized, re.I | re.ASCII)
    if not head:
        return None
    start = normalized.index("atr_input(")
    prefix = normalized[head.end() : start].strip()
    # Do not permit a second definition, shadowing or references into the operator.
    if "atr_" in prefix.casefold():
        return None
    tail = normalized[start:]
    if prefix and not prefix.endswith(","):
        # Allow CTEs followed by SELECT * FROM (<verbatim split>), without any
        # projection or post-processing of the generated amounts.
        if not re.search(
            r"\) SELECT \* FROM \(\s*WITH RECURSIVE$", prefix, re.I | re.ASCII
        ) or not tail.endswith(")"):
            return None
        tail = tail[:-1].rstrip()
    columns = re.findall(r"\bAS " + _IDENT, tail.rpartition("SELECT ")[2], flags=re.ASCII)
    source = re.search(r"\bFROM " + _IDENT, tail, flags=re.ASCII)
    parameter = re.search(r"MAX\s*\(\s*n\s*-\s*\?([0-9]{1,2})\s*,\s*0\s*\)", tail)
    if len(columns) != 4 or not source or not parameter:
        return None
    index = int(parameter[1])
    group, part, weight, output = (c.strip('"') for c in columns)
    try:
        expected = statement(source[1].strip('"'), group, part, weight, index, output)
    except ValueError:
        return None
    return index if _matches_split("WITH RECURSIVE " + tail, expected) else None


def reconcile(rows: list[tuple[Any, ...]], allowance: int) -> int:
    """Check every entitlement with unbounded integers, independent of SQLite's carry steps."""
    groups: dict[Any, dict[Any, tuple[int, int]]] = defaultdict(dict)
    for group, part, weight, billed in rows:
        if (
            any(type(key) not in (type(None), int, str) for key in (group, part))
            or type(weight) is not int
            or type(billed) is not int
            or not 0 <= billed <= weight
            or part in groups[group]
        ):
            raise ValueError("invalid split row")
        groups[group][part] = weight, billed
    if not groups or type(allowance) is not int or allowance < 0:
        raise ValueError("invalid split inputs")
    for parts in groups.values():
        total = sum(weight for weight, _ in parts.values())
        target = max(total - allowance, 0)
        shares = {k: divmod(target * weight, total or 1) for k, (weight, _) in parts.items()}
        left = target - sum(q for q, _ in shares.values())
        # SQLite default ordering for the supported key types: NULL, integer, text.
        priority = sorted(
            shares,
            key=lambda k: (-shares[k][1], k is not None, isinstance(k, str), k),
        )
        winners = set(priority[:left])
        if any(billed != shares[k][0] + (k in winners) for k, (_, billed) in parts.items()):
            raise ValueError("split disagrees with exact entitlement")
    return len(groups)
