"""Bounded relational operations over immutable files; only fixed SQL touches scratch data."""

from __future__ import annotations

import csv
import heapq
import json
import operator
import sqlite3
from collections.abc import Callable, Generator, Iterable, Iterator
from contextlib import closing
from dataclasses import dataclass
from decimal import ROUND_HALF_EVEN, Decimal, InvalidOperation
from itertools import chain, groupby, islice
from pathlib import Path
from typing import Any

from atr.errors import ATRError
from atr.models import Json, canonical

Row = dict[str, str]
Check = Callable[[], None]
# Up to 64 integer digits and 48 decimal places per input. Leave space for products
# and count factors in sample variance over a multi-GiB file.
PRECISION = 256
_MAX_SCALE = 48


def require(condition: object, error: str = "invalid_plan") -> None:
    if not condition:
        raise ATRError(error, "local workflow contract")


def number(value: Any) -> Decimal:
    require(type(value) in (int, str, float), "invalid_number")
    raw = str(value)
    require(len(raw) <= 128 and "_" not in raw, "invalid_number")
    try:
        d = Decimal(raw)
        exponent = d.as_tuple().exponent
        require(
            d.is_finite()
            and d.adjusted() < 64
            and isinstance(exponent, int)
            and exponent >= -_MAX_SCALE,
            "invalid_number",
        )
        return d
    except InvalidOperation as e:
        raise ATRError("invalid_number", "invalid decimal value") from e


def decimal_string(value: Decimal, *, scale: int | None = None) -> str:
    # Round only derived statistics. Fine-grained measurements need more than 18
    # places after division, otherwise downstream ranking can reverse adjacent groups.
    if scale is not None:
        digits = min(_MAX_SCALE, max(18, scale + 12))
        value = value.quantize(Decimal(1).scaleb(-digits), rounding=ROUND_HALF_EVEN)
    return format(value.normalize(), "f") if value else "0"


def fields(names: Any, columns: list[str], *, empty: bool = False) -> list[str]:
    require(
        isinstance(names, list)
        and (empty or names)
        and all(isinstance(s, str) and s in columns for s in names)
        and len(set(names)) == len(names),
        "invalid_fields",
    )
    return list(names)


def read_header(path: Path, kind: str) -> list[str]:
    if kind == "txt":
        return ["text"]
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        names = next(csv.reader(handle, delimiter="\t" if kind == "tsv" else ",", strict=True), [])
    require(
        0 < len(names) <= 512
        and all(s.strip() and len(s) <= 256 for s in names)
        and len(set(names)) == len(names)
        and len(canonical(names).encode()) <= 8192,
        "invalid_header",
    )
    return names


@dataclass(frozen=True)
class Table:
    ref: str
    path: Path
    kind: str
    columns: list[str]
    roots: list[str]
    count: int | None
    check: Check
    exclusions: dict[str, int]
    metrics: list[str]

    def rows(self) -> Generator[Row, None, None]:
        self.check()
        with self.path.open("r", encoding="utf-8-sig", newline="") as handle:
            if self.kind == "txt":
                for index, line in enumerate(handle):
                    if index % 1024 == 0:
                        self.check()
                    require(len(line) <= 131072, "field_limit")
                    yield {"text": line.rstrip("\r\n")}
                return
            records = csv.reader(handle, delimiter="\t" if self.kind == "tsv" else ",", strict=True)
            require(next(records, []) == self.columns, "invalid_header")
            for index, row in enumerate(records):
                if index % 1024 == 0:
                    self.check()
                require(len(row) == len(self.columns), "invalid_row")
                yield dict(zip(self.columns, row, strict=True))


def _sort_groups(
    source: Iterable[Row], keys: list[str], numeric: set[str], db: sqlite3.Connection
) -> Iterator[tuple[list[str], Iterator[Row]]]:
    """Keep groups on disk. Constant workspace even for high-cardinality keys."""
    db.execute("CREATE TABLE groups_(k TEXT, payload TEXT)")
    db.executemany(
        "INSERT INTO groups_ VALUES(?,?)",
        ((canonical([r[k] for k in keys]), canonical({f: r[f] for f in numeric})) for r in source),
    )
    for key, rows in groupby(
        db.execute("SELECT k,payload FROM groups_ ORDER BY k,rowid"), key=operator.itemgetter(0)
    ):
        yield json.loads(key), (json.loads(record) for _, record in rows)


def _metrics(spec: Json, columns: list[str], keys: list[str]) -> list[tuple[str, str, str]]:
    items = spec["metrics"]
    require(isinstance(items, list) and 0 < len(items) <= 64)
    aliases = set(keys)
    stats: list[tuple[str, str, str]] = []
    for item in items:
        if isinstance(item, str):
            name, _, field = item.partition(":")
            alias = item
        else:
            require(isinstance(item, dict) and not set(item) - {"op", "field", "as"})
            name, field = item["op"], item.get("field", "")
            alias = item.get("as", name)
        require(name in ("count", "sum", "avg", "min", "max", "stddev", "variance"))
        require(
            isinstance(field, str) and ((name == "count" and not field) or field in columns),
            "invalid_fields",
        )
        require(
            isinstance(alias, str) and alias.strip() and len(alias) <= 256 and alias not in aliases,
            "invalid_fields",
        )
        aliases.add(alias)
        stats.append((name, field, alias))
    return stats


def _summarize(
    groups: Iterable[tuple[list[str], Iterator[Row]]],
    keys: list[str],
    stats: list[tuple[str, str, str]],
    check: Check,
) -> Iterator[Row]:
    numeric = {f for op, f, _ in stats if op != "count"}
    counted = {f for op, f, _ in stats if op == "count" and f}
    derived = {f for op, f, _ in stats if op in ("avg", "stddev", "variance")}
    squares = {f for op, f, _ in stats if op in ("stddev", "variance")}
    for group_index, (values, rows) in enumerate(groups):
        if group_index % 512 == 0:
            check()
        count = 0
        totals = dict.fromkeys(numeric, Decimal(0))
        nonempty = dict.fromkeys(counted, 0)
        scales = dict.fromkeys(derived, 0)
        minvals: dict[str, Decimal] = {}
        maxvals: dict[str, Decimal] = {}
        sumsq = dict.fromkeys(squares, Decimal(0))
        for row in rows:
            count += 1
            if count % 2048 == 0:
                check()
            for field in counted:
                if row[field].strip():
                    nonempty[field] += 1
            for field in numeric:
                v = number(row[field])
                if field in derived:
                    scales[field] = max(scales[field], -int(v.as_tuple().exponent))
                totals[field] += v
                minvals[field] = min(v, minvals.get(field, v))
                maxvals[field] = max(v, maxvals.get(field, v))
                if field in squares:
                    sumsq[field] += v * v
        out = dict(zip(keys, values, strict=True))
        for op, f, alias in stats:
            if op == "count":
                out[alias] = str(nonempty[f] if f else count)
            elif op == "sum":
                out[alias] = decimal_string(totals[f])
            elif not count or (op in ("stddev", "variance") and count < 2):
                out[alias] = ""
            elif op == "avg":
                out[alias] = decimal_string(totals[f] / count, scale=scales[f])
            elif op in ("stddev", "variance"):
                variance = (count * sumsq[f] - totals[f] * totals[f]) / (count * (count - 1))
                out[alias] = decimal_string(
                    variance.sqrt() if op == "stddev" else variance,
                    scale=scales[f] if op == "stddev" else scales[f] * 2,
                )
            else:
                out[alias] = decimal_string((minvals if op == "min" else maxvals)[f])
        yield out


def _unique(rows: Iterable[Row], keys: list[str], db: sqlite3.Connection) -> Iterator[Row]:
    db.execute("CREATE TABLE seen(k TEXT PRIMARY KEY) WITHOUT ROWID")
    for row in rows:
        key = canonical([row[field] for field in keys])
        if db.execute("INSERT OR IGNORE INTO seen VALUES(?)", (key,)).rowcount:
            yield row


def _compare(
    left: Table, right: Table, key: str, db: sqlite3.Connection, *, diff: bool, outer: bool
) -> Iterator[Row]:
    db.execute("CREATE TABLE pairs(k TEXT PRIMARY KEY, payload TEXT, visited INTEGER DEFAULT 0)")
    for item in right.rows():
        require(item[key], "empty_key")
        try:
            db.execute("INSERT INTO pairs(k,payload) VALUES(?,?)", (item[key], canonical(item)))
        except sqlite3.IntegrityError as exc:
            raise ATRError("duplicate_key", "right key must be unique") from exc
    if diff:
        db.execute("CREATE TABLE processed(k TEXT PRIMARY KEY) WITHOUT ROWID")
    changed = [f for f in left.columns if f != key]
    for row in left.rows():
        k = row[key]
        require(k, "empty_key")
        if diff and not db.execute("INSERT OR IGNORE INTO processed VALUES(?)", (k,)).rowcount:
            raise ATRError("duplicate_key", "left key must be unique")
        matched = db.execute("SELECT payload FROM pairs WHERE k=?", (k,)).fetchone()
        other: Row = json.loads(matched[0]) if matched else {}
        if not diff:
            if other or outer:
                yield {**row, **{"right." + f: other.get(f, "") for f in right.columns if f != key}}
        elif not other:
            yield {"key": k, "change": "only_left", "column": "", "left": "", "right": ""}
        else:
            db.execute("UPDATE pairs SET visited=1 WHERE k=?", (k,))
            for f in changed:
                if row[f] != other[f]:
                    yield {
                        "key": k,
                        "change": "changed",
                        "column": f,
                        "left": row[f],
                        "right": other[f],
                    }
    if diff:
        for (k,) in db.execute("SELECT k FROM pairs WHERE visited=0 ORDER BY rowid"):
            yield {"key": k, "change": "only_right", "column": "", "left": "", "right": ""}


def _valid(row: Row, nonempty: list[str], numeric: list[str]) -> bool:
    if not all(row[f].strip() for f in nonempty):
        return False
    try:
        for key in numeric:
            number(row[key])
        return True
    except ATRError:
        return False


def _filter(spec: Json, columns: list[str]) -> Callable[[Row], bool]:
    field = fields([spec["field"]], columns)[0]
    cmp, expected = spec["cmp"], spec["value"]
    tests: dict[str, Callable[[Any, Any], bool]] = {
        "eq": operator.eq,
        "ne": operator.ne,
        "gt": operator.gt,
        "lt": operator.lt,
        "gte": operator.ge,
        "lte": operator.le,
        "contains": operator.contains,
    }
    require(cmp in tests and type(expected) in (str, int, float))
    if cmp == "contains" or (cmp in ("eq", "ne") and isinstance(expected, str)):
        require(isinstance(expected, str))
        return lambda row: tests[cmp](row[field], expected)
    rhs = number(expected)
    return lambda row: tests[cmp](number(row[field]), rhs)


PARAMETERS = {
    "cell": {"column", "row"},
    "select": {"fields"},
    "aggregate": {"metrics", "group_by"},
    "count": set(),
    "filter": {"field", "cmp", "value"},
    "drop_invalid": {"fields", "numeric"},
    "unique": {"fields"},
    "top_k": {"field", "k", "desc"},
    "diff": {"right", "key"},
    "join": {"right", "key", "how"},
    "union": {"right"},
    "export": {"format", "path", "x", "y", "title"},
}


def transform(
    left: Table,
    right: Table | None,
    spec: Json,
    db: sqlite3.Connection,
    info: Json,
) -> tuple[list[str], Iterable[Row]]:
    op, cols, rows = spec["op"], left.columns, left.rows()
    if op == "cell":
        index = spec["row"]
        require(type(index) is int and 0 <= index <= 2**31 - 1)
        field = fields([spec["column"]], cols)[0]
        with closing(rows):
            one = next(islice(rows, index, index + 1), None)
        if one is None:
            raise ATRError("row_out_of_range", "selected record does not exist")
        info["value"] = one[field]
        return [field], [{field: one[field]}]
    if op == "select":
        selected = fields(spec["fields"], cols)
        return selected, ({f: r[f] for f in selected} for r in rows)
    if op == "count":
        n = left.count if left.count is not None else sum(1 for _ in rows)
        info["value"] = n
        return ["count"], [{"count": str(n)}]
    if op == "filter":
        return cols, filter(_filter(spec, cols), rows)
    if op == "drop_invalid":
        required = fields(spec.get("fields", []), cols, empty=True)
        numeric = fields(spec.get("numeric", []), cols, empty=True)
        require(required or numeric)

        def cleaned() -> Iterator[Row]:
            info["excluded_rows"] = 0
            for row in rows:
                if _valid(row, required, numeric):
                    yield row
                else:
                    info["excluded_rows"] += 1

        return cols, cleaned()
    if op == "unique":
        return cols, _unique(rows, fields(spec.get("fields", cols), cols), db)
    if op == "top_k":
        field = fields([spec["field"]], cols)[0]
        size, desc = spec["k"], spec.get("desc", True)
        require(type(size) is int and 1 <= size <= 10000 and type(desc) is bool)
        pick = heapq.nlargest if desc else heapq.nsmallest
        return cols, pick(size, rows, key=lambda row: number(row[field]))
    if op == "aggregate":
        keys = fields(spec.get("group_by", []), cols, empty=True)
        stats = _metrics(spec, cols, keys)
        measured = {field for _, field, _ in stats if field}
        groups = _sort_groups(rows, keys, measured, db) if keys else iter([([], rows)])
        info["metrics"] = [s[2] for s in stats]
        return [*keys, *info["metrics"]], _summarize(groups, keys, stats, left.check)
    if right is None:
        raise ATRError("invalid_plan", "second source required")
    if op == "union":
        require(cols == right.columns, "column_mismatch")
        return cols, chain(rows, right.rows())
    key = fields([spec["key"]], cols)[0]
    require(key in right.columns, "invalid_fields")
    if op == "diff":
        require(set(cols) == set(right.columns), "column_mismatch")
        return ["key", "change", "column", "left", "right"], _compare(
            left,
            right,
            key,
            db,
            diff=True,
            outer=False,
        )
    require(op == "join" and spec.get("how", "inner") in ("inner", "left"))
    merged = cols + ["right." + col for col in right.columns if col != key]
    require(len(set(merged)) == len(merged), "column_mismatch")
    return merged, _compare(left, right, key, db, diff=False, outer=spec.get("how") == "left")
