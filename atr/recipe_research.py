"""Infer small grouped analyses. Recipes contain field names and closed operators only."""

from __future__ import annotations

import csv
import io
import json
import re
import statistics
from decimal import Context, Decimal, localcontext
from fractions import Fraction
from math import isqrt

_HEAD = re.compile(r"[\w][\w .()%-]{0,47}")
_PRIVATE = re.compile(
    r"password|credential|secret|api.?key|cookie|phone|email|身份证|手机号|密钥|密码", re.I
)
_VALUE = re.compile(r"[+-]?(?:[0-9]{1,24}(?:\.[0-9]{0,18})?|\.[0-9]{1,18})(?:[eE][+-]?[0-9]{1,2})?")
_RESULT = re.compile(r"-?[0-9]{1,64}(?:\.[0-9]{1,192})?")
_UNARY = ("sum", "mean", "min", "max", "range", "median")
_ADVANCED = {"weighted_mean": 2, "mean_delta": 2, "sample_sd": 1}
_ARITY = {"count": 0, **dict.fromkeys(_UNARY, 1), **_ADVANCED}
_ERRORS = (ValueError, csv.Error, KeyError, ArithmeticError)

type Row = dict[str, str]
type Columns = dict[str, dict[str, list[Fraction]]]


def _header(names: list[str]) -> bool:
    return (
        1 <= len(names) <= 32
        and all(
            isinstance(k, str) and _HEAD.fullmatch(k) and k == k.strip() and not _PRIVATE.search(k)
            for k in names
        )
        and len({k.casefold() for k in names}) == len(names)
    )


def _table(raw: bytes) -> tuple[list[str], list[Row]]:
    if not isinstance(raw, bytes) or not 0 < len(raw) <= 1_048_576:
        raise ValueError
    data = csv.reader(io.StringIO(raw.decode("utf-8-sig"), newline=""), strict=True)
    names = next(data, [])
    if not _header(names):
        raise ValueError
    rows: list[Row] = []
    for row in data:
        if (
            len(rows) >= 8192
            or len(row) != len(names)
            or any(len(v) > 256 or not v.isprintable() for v in row)
        ):
            raise ValueError
        rows.append(dict(zip(names, row, strict=True)))
    if not rows:
        raise ValueError
    return names, rows


def _group(value: str) -> str:
    if not value or value != value.strip() or (value[0] in "=+-@" and not _VALUE.fullmatch(value)):
        raise ValueError
    return value


def _num(value: str) -> Fraction:
    if not _VALUE.fullmatch(value):
        raise ValueError
    x = Decimal(value)
    e = x.as_tuple().exponent
    if not -18 <= x.adjusted() <= 24 or not isinstance(e, int) or e < -18:
        raise ValueError
    return Fraction(x)


def _format(x: Fraction) -> str:
    # Base-ten terminating results are exact. Other ratios have a fixed, explicit
    # reporting convention, independent of the caller's decimal rounding mode.
    d = x.denominator
    places = 0
    for base in (2, 5):
        k = 0
        while d % base == 0:
            k += 1
            d //= base
        places = max(places, k)
    if d != 1:
        places = 6
    whole, rem = divmod(abs(x.numerator) * 10**places, x.denominator)
    if 2 * rem > x.denominator or (2 * rem == x.denominator and whole % 2):
        whole += 1
    sign = "-" if x < 0 and whole else ""
    if not places:
        return sign + str(whole)
    digits = str(whole).zfill(places + 1)
    return sign + (digits[:-places] + "." + digits[-places:]).rstrip("0").rstrip(".")


def _reference(raw: bytes) -> tuple[list[str], dict[str, list[Fraction]]]:
    names, rows = _table(raw)
    if not 2 <= len(names) <= 9:
        raise ValueError
    reference: dict[str, list[Fraction]] = {}
    for row in rows:
        group = _group(row[names[0]])
        values = [row[m] for m in names[1:]]
        if group in reference or any(not _RESULT.fullmatch(v) for v in values):
            raise ValueError
        reference[group] = [Fraction(v) for v in values]
    return names, reference


def _columns(rows: list[Row], group: str, names: list[str], *, search: bool) -> Columns:
    result: Columns = {_group(row[group]): {} for row in rows}
    for name in names:
        try:
            cells = [_num(r[name]) for r in rows]
        except ValueError:
            if search:
                continue
            raise
        for row, cell in zip(rows, cells, strict=True):
            result[row[group]].setdefault(name, []).append(cell)
    return result


def _sqrt(x: Fraction) -> Fraction:
    """Round an irrational square root with an exact integer midpoint test."""
    a, b = x.numerator, x.denominator
    p, q = isqrt(a), isqrt(b)
    if p * p == a and q * q == b:
        return Fraction(p, q)
    scaled = a * 10**12
    floor = isqrt(scaled // b)
    # Equality is impossible here because the root is irrational.
    return Fraction(floor + (4 * scaled > (2 * floor + 1) ** 2 * b), 10**6)


def _calc(op: str, cols: dict[str, list[Fraction]], n: int, *args: str) -> Fraction:
    if op == "count":
        return Fraction(n)
    xs = cols[args[0]]
    if op == "sum":
        return sum(xs, Fraction())
    if op == "mean":
        return sum(xs, Fraction()) / n
    if op == "median":
        return statistics.median(xs)
    if op == "min":
        return min(xs)
    if op == "max":
        return max(xs)
    if op == "range":
        return max(xs) - min(xs)
    if op == "sample_sd":
        if n < 2:
            raise ValueError
        second = sum((x * x for x in xs), Fraction())
        return _sqrt((second - sum(xs, Fraction()) ** 2 / n) / (n - 1))
    if op == "mean_delta":
        pairs = zip(xs, cols[args[1]], strict=True)
        return sum((x - y for x, y in pairs), Fraction()) / n
    if op == "weighted_mean":
        weights = cols[args[1]]
        if min(weights) < 0 or not any(weights):
            raise ValueError
        return sum((x * w for x, w in zip(xs, weights, strict=True)), Fraction()) / sum(weights)
    raise ValueError


def _counts(rows: list[Row], group: str) -> dict[str, int]:
    result: dict[str, int] = {}
    for r in rows:
        k = _group(r[group])
        result[k] = result.get(k, 0) + 1
    return result


def _infer(
    columns: Columns,
    counts: dict[str, int],
    targets: dict[str, list[Fraction]],
    index: int,
    candidates: list[list[str]],
) -> list[str] | None:
    # A competing formula one group away would tie on a leave-one-group-out fold.
    answer = None
    for op, *args in candidates:
        misses = 0
        for k, cols in columns.items():
            x = _calc(op, cols, counts[k], *args)
            if Fraction(_format(x)) != targets[k][index]:
                misses += 1
                if misses >= 2:
                    break
        if misses <= 1:
            if misses or answer is not None:
                return None
            answer = [op, *args]
    return answer


def _search(before: bytes, after: bytes, level: int, priors: list[dict] | None) -> dict | None:
    """Search a finite hypothesis space and reject ties and inconsistent labels."""
    try:
        source, rows = _table(before)
        headings, target = _reference(after)
        size_ok = len(target) == 2 if priors is not None else len(target) >= 3
        if not size_ok or (level == 1 and len(headings) != 2) or level not in (1, 2, 3):
            return None
        key = headings[0]
        groups = (
            [key]
            if key in source
            else [name for name in source if {r[name] for r in rows} == target.keys()]
        )
        if len(groups) != 1:
            return None
        group = groups[0]
        counts = _counts(rows, group)
        if counts.keys() != target.keys():
            return None
        columns = _columns(rows, group, [n for n in source if n != group], search=True)
        names = next(iter(columns.values()))
        weights = [
            w for w in names if all(min(cols[w]) >= 0 and any(cols[w]) for cols in columns.values())
        ]
        # Even the earlier levels test richer rivals. Otherwise a restricted
        # operator vocabulary could turn an ambiguous example into a false hit.
        candidates = [["count"]] + [[op, col] for op in _UNARY for col in names]
        candidates.extend(["weighted_mean", col, w] for col in names for w in weights if w != col)
        candidates.extend(["mean_delta", x, y] for x in names for y in names if x != y)
        if min(counts.values()) >= 2:
            candidates.extend(["sample_sd", col] for col in names)
        if len(candidates) * len(rows) * (len(headings) - 1) > 1_000_000:
            return None
        metrics = []
        for i, output in enumerate(headings[1:]):
            spec = _infer(columns, counts, target, i, candidates)
            if (
                spec is None
                or (level == 1 and spec[0] not in {"count", "sum", "mean"})
                or (level < 3 and spec[0] in _ADVANCED)
            ):
                return None
            metrics.append([output, *spec])
        program = {
            "kind": "summary/v1",
            "group": group,
            "key": key,
            "metrics": metrics,
        }
        if priors is not None:
            compatible = [p for p in priors if matches(p, program)]
            if len(compatible) != 1:
                return None
            # Never remap a known role away from its still-present field.
            mapping = _mapping(compatible[0], program)
            if any(
                a != b and a.casefold() in {s.casefold() for s in source}
                for a, b in mapping.items()
            ):
                return None
        return program if verify(program, before, after) else None
    except _ERRORS:
        return None


def learn(before: bytes, after: bytes, *, level: int = 3) -> dict | None:
    return _search(before, after, level, None)


def _mapping(known: dict, program: dict) -> dict[str, str]:
    if not validate(known) or not validate(program):
        return {}
    if known["key"] != program["key"] and not (
        known["key"] == known["group"] and program["key"] == program["group"]
    ):
        return {}
    prior = {m[0]: m[1:] for m in known["metrics"]}
    if prior.keys() != {m[0] for m in program["metrics"]}:
        return {}
    mapping = {known["group"]: program["group"]}
    for field, op, *args in program["metrics"]:
        old_op, *old_args = prior[field]
        if op != old_op:
            return {}
        for a, b in zip(old_args, args, strict=True):
            if mapping.setdefault(a, b) != b:
                return {}
    # Preserve repeated uses, distinct roles and the meaning of shared names.
    if len(set(mapping.values())) != len(mapping):
        return {}
    names = {f.casefold() for f in mapping}
    if any(a != b and b.casefold() in names for a, b in mapping.items()):
        return {}
    return mapping


def matches(known: dict, program: dict) -> bool:
    """Match all outputs and their ordered inputs under a single role bijection."""
    return bool(_mapping(known, program))


def calibrate(before: bytes, after: bytes, known: list[dict]) -> dict | None:
    """Map a promoted recipe to two new groups without creating a training vote."""
    if not isinstance(known, list) or not 1 <= len(known) <= 16 or not all(map(validate, known)):
        return None
    return _search(before, after, 3, known)


def validate(program: dict) -> bool:
    if not (
        isinstance(program, dict)
        and set(program) == {"kind", "group", "key", "metrics"}
        and program["kind"] == "summary/v1"
        and _header([program["group"]])
        and isinstance(program["metrics"], list)
        and 1 <= len(program["metrics"]) <= 8
    ):
        return False
    outputs = [program["key"]]
    inputs = {program["group"]}
    for spec in program["metrics"]:
        if not (
            isinstance(spec, list)
            and 2 <= len(spec) <= 4
            and all(isinstance(s, str) for s in spec)
            and _ARITY.get(spec[1]) == len(spec) - 2
            and len(set(spec[2:])) == len(spec) - 2
            and program["group"] not in spec[2:]
        ):
            return False
        outputs.append(spec[0])
        inputs.update(spec[2:])
    return _header(outputs) and _header(list(inputs))


def family(program: dict) -> str:
    if not validate(program):
        return ""
    return json.dumps(
        [program["group"], program["key"], sorted(m[0] for m in program["metrics"])],
        ensure_ascii=False,
        separators=(",", ":"),
    )


def apply(program: dict, raw: bytes) -> bytes | None:
    if not validate(program):
        return None
    try:
        _, rows = _table(raw)
        group, metrics = program["group"], program["metrics"]
        counts = _counts(rows, group)
        needed = sorted({field for m in metrics for field in m[2:]})
        cols = _columns(rows, group, needed, search=False)
        output = io.StringIO(newline="")
        writer = csv.writer(output, lineterminator="\n")
        writer.writerow([program["key"], *(m[0] for m in metrics)])
        for k, values in cols.items():
            writer.writerow(
                [k, *(_format(_calc(op, values, counts[k], *args)) for _, op, *args in metrics)]
            )
        result = output.getvalue().encode("utf-8")
        return result if verify(program, raw, result) else None
    except _ERRORS:
        return None


def _recompute(rows: list[Row], op: str, *args: str) -> Fraction:
    # Rebuild from individual rows without sharing the optimized column plan.
    if op == "count":
        return Fraction(len(rows))
    values = [_num(row[args[0]]) for row in rows]
    if op == "sum":
        return statistics.mean(values) * len(values)
    if op == "mean":
        return Fraction(statistics.mean(values))
    if op == "mean_delta":
        base = [_num(row[args[1]]) for row in rows]
        return Fraction(statistics.mean(values) - statistics.mean(base))
    if op == "sample_sd":
        variance = statistics.variance(values)
        with localcontext(Context(prec=320)):
            root = (Decimal(variance.numerator) / Decimal(variance.denominator)).sqrt()
            if Fraction(root) ** 2 == variance:
                return Fraction(root)
            return Fraction(round(root, 6))
    if op == "weighted_mean":
        # Independent centered form, rejecting invalid weights even if the
        # supplied aggregate coincidentally matches a signed-weight calculation.
        mass = delta = Fraction()
        for value, row in zip(values, rows, strict=True):
            w = _num(row[args[1]])
            if w < 0:
                raise ValueError
            mass += w
            delta += (value - values[0]) * w
        return values[0] + delta / mass
    ordered = sorted(values)
    if op == "min":
        return ordered[0]
    if op == "max":
        return ordered[-1]
    if op == "range":
        return ordered[-1] - ordered[0]
    if op == "median":
        n = len(ordered)
        return (ordered[(n - 1) // 2] + ordered[n // 2]) / 2
    raise ValueError


def verify(program: dict, raw: bytes, result: bytes) -> bool:
    """Check group coverage, identity, headings and all values on a second path."""
    if not validate(program):
        return False
    try:
        _, rows = _table(raw)
        headings, target = _reference(result)
        metrics = program["metrics"]
        if headings != [program["key"], *(m[0] for m in metrics)]:
            return False
        groups: dict[str, list[Row]] = {}
        for row in rows:
            groups.setdefault(_group(row[program["group"]]), []).append(row)
        if groups.keys() != target.keys():
            return False
        for key, members in groups.items():
            for i, (_, op, *args) in enumerate(metrics):
                exact = _recompute(members, op, *args)
                if target[key][i] != exact:
                    # A terminating fraction has no permitted lossy rendering.
                    with localcontext(Context(prec=320)):
                        value = Decimal(exact.numerator) / Decimal(exact.denominator)
                        if Fraction(value) == exact or target[key][i] != Fraction(round(value, 6)):
                            return False
        return True
    except _ERRORS:
        return False
