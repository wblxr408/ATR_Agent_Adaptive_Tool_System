"""Opt-in preview of static aggregate SQL against explicit literal fixtures.

No project imports, existing databases, paths or application Python are evaluated.
Only the supplied labels are queried. Omitted or ambiguous evidence yields no preview.
"""

from __future__ import annotations

import ast
import json
import math
import re
import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import PurePosixPath
from time import monotonic
from typing import Any

from atr.query_evidence import _NAME, _QUOTED, _SENSITIVE, _TABLE, _schema
from atr.split_review import allowance_index, reconcile

Data = dict[str, Any]
Function = ast.FunctionDef | ast.AsyncFunctionDef
_PRIVATE = re.compile(
    r"\b(?:token|auth|session_id|user_id|username|ssn|passport|mobile|person_id|account_id)\b",
    re.I | re.ASCII,
)
_BLOCK = re.compile(
    r"pragma|sqlite_|recursive|load_extension|\b(?:insert|delete|update|attach|detach|vacuum|"
    r"replace|create|drop|alter|reindex|analyze|returning)\b|--|/\*|;|\|\|",
    re.I | re.ASCII,
)
_AGGREGATES = {"count", "sum", "avg", "total"}
_FUNCTIONS = _AGGREGATES | {
    "min",
    "max",
    "coalesce",
    "ifnull",
    "nullif",
    "iif",
    "abs",
    "round",
    "ceil",
    "ceiling",
    "floor",
    "row_number",
    "rank",
    "dense_rank",
    "lag",
    "lead",
}
_ADDITIVE = re.compile(
    r"(?:samples|sessions|count|n|qty|amount|units|cost|total|sum|delta|before_net|after_net|"
    r"input_tokens|output_tokens|cached_input_tokens|net_tokens|(?:total|sum)_[a-z0-9_]+)$",
    re.I | re.ASCII,
)


def _sensitive(text: str) -> bool:
    return bool(_SENSITIVE.search(text) or _PRIVATE.search(text))


def _scalar(value: Any) -> bool:
    return (
        value is None
        or type(value) is int
        and -(2**63) <= value < 2**63
        or type(value) is float
        and math.isfinite(value)
        or type(value) is str
        and len(value) <= 256
        and "\x00" not in value
    )


def _schema_from_literal(text: str, tables: Data) -> None:
    # Only column types, nullability and primary keys survive. The original
    # schema text is never passed to execute() or executescript().
    for statement in text.strip().removesuffix(";").split(";"):
        statement = statement.strip()
        if not _TABLE.fullmatch(statement) or _sensitive(statement):
            raise ValueError
        parsed = _schema(statement)
        if len(parsed) != 1:
            raise ValueError
        name, schema = next(iter(parsed.items()))
        schema["required"] = set(schema["pk"]) | set(
            re.findall(
                rf"\b({_NAME})\s+(?:TEXT|INTEGER|REAL|BLOB)\s+NOT\s+NULL\b",
                statement,
                flags=re.ASCII | re.I,
            )
        )
        if name.lower().startswith("sqlite_") or tables.setdefault(name, schema) != schema:
            raise ValueError


def _label(target: ast.expr) -> str:
    if isinstance(target, ast.Name):
        return target.id
    if isinstance(target, ast.Subscript) and isinstance(target.slice, ast.Constant):
        if isinstance(target.slice.value, str):
            return target.slice.value
    return ""


def _source(
    path: str, raw: bytes, labels: list[str], tables: Data, bindings: Data, queries: Data
) -> None:
    if (
        not re.fullmatch(r"[\w./ -]{1,235}\.py", path)
        or PurePosixPath(path).is_absolute()
        or ".." in PurePosixPath(path).parts
        or _sensitive(path)
    ):
        raise ValueError
    tree = ast.parse(raw.decode("utf-8-sig"))
    nodes = list(ast.walk(tree))
    if len(nodes) > 40000:
        raise ValueError
    parents = {child: node for node in nodes for child in ast.iter_child_nodes(node)}
    references = Counter(n.id for n in nodes if isinstance(n, ast.Name))
    assignments = Counter(
        n.id for n in nodes if isinstance(n, ast.Name) and not isinstance(n.ctx, ast.Load)
    )
    if assignments["SCHEMA"] > 1 or assignments["PARAMS"] > 1:
        raise ValueError
    for item in nodes:
        if isinstance(item, ast.Constant) and isinstance(item.value, str):
            if re.search(r"\bCREATE\s+TABLE\b", item.value, re.I):
                if isinstance(parents.get(item), (ast.JoinedStr, ast.BinOp)):
                    raise ValueError
                _schema_from_literal(item.value, tables)
        if not isinstance(item, ast.Assign) or len(item.targets) != 1:
            continue
        dest, value = item.targets[0], item.value
        label = _label(dest)
        if (
            isinstance(dest, ast.Name)
            and parents[item] is tree
            and label.isupper()
            and isinstance(value, (ast.Tuple, ast.List))
        ):
            if label in bindings:
                raise ValueError
            if references[label] == 1 or label == "PARAMS" and isinstance(value, ast.Tuple):
                bindings[label] = value
        if label not in labels:
            continue
        for call in ast.walk(value):
            if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Attribute):
                continue
            if call.func.attr != "execute":
                continue
            if label in queries or call.keywords or len(call.args) not in (1, 2):
                raise ValueError
            scope: ast.AST = item
            while scope in parents and not isinstance(scope, Function):
                scope = parents[scope]
            queries[label] = (call, scope)


def _bind(call: ast.Call, scope: ast.AST, params: tuple[Any, ...]) -> tuple[Any, ...]:
    if len(call.args) == 1:
        return ()
    arg = call.args[1]
    if isinstance(arg, ast.Name) and arg.id == "PARAMS":
        return params
    if not isinstance(scope, Function):
        raise ValueError
    if isinstance(arg, ast.Name):
        # Accept a local immutable tuple only when the definition is unambiguous.
        name = arg.id
        definitions = [
            n.value
            for n in scope.body
            if isinstance(n, ast.Assign)
            and n.lineno < call.lineno
            and len(n.targets) == 1
            and isinstance(n.targets[0], ast.Name)
            and n.targets[0].id == name
            and isinstance(n.value, ast.Tuple)
        ]
        if (
            len(definitions) != 1
            or sum(
                isinstance(n, ast.Name) and n.id == name and not isinstance(n.ctx, ast.Load)
                for n in ast.walk(scope)
            )
            != 1
        ):
            raise ValueError
        arg = definitions[0]
    if not isinstance(arg, (ast.Tuple, ast.List)):
        raise ValueError
    names = [a.arg for a in (*scope.args.posonlyargs, *scope.args.args)]
    if not isinstance(call.func, ast.Attribute) or not isinstance(call.func.value, ast.Name):
        raise ValueError
    if names and names[0] == call.func.value.id:
        names.pop(0)
    if any(
        isinstance(n, ast.Name) and n.id in names and not isinstance(n.ctx, ast.Load)
        for n in ast.walk(scope)
    ):
        raise ValueError
    mapped = dict(zip(names, params, strict=True))
    if not all(isinstance(n, ast.Name) for n in arg.elts):
        raise ValueError
    return tuple(mapped[n.id] for n in arg.elts if isinstance(n, ast.Name))


def _populate(db: sqlite3.Connection, tables: Data, bindings: Data) -> dict[str, set[str]]:
    available: dict[str, set[str]] = {}
    for name, schema in tables.items():
        source = bindings.get(name.upper())
        if source is None:
            continue
        rows = ast.literal_eval(source)
        fields, pk = schema["fields"], schema["pk"]
        if len(rows) > 4096 or len(available) >= 12:
            raise ValueError
        for row in rows:
            if (
                not isinstance(row, (tuple, list))
                or len(row) != len(fields)
                or not all(map(_scalar, row))
                or any(
                    v is None and k in schema["required"] for k, v in zip(fields, row, strict=True)
                )
            ):
                raise ValueError
        # The grammar guarantees simple, unquoted ASCII SQL identifiers.
        columns = [f'"{key}" {kind}' for key, kind in fields.items()]
        if pk:
            columns.append("PRIMARY KEY (" + ",".join(f'"{key}"' for key in pk) + ")")
        db.execute(f'CREATE TABLE "{name}" ({",".join(columns)})')
        db.executemany(f'INSERT INTO "{name}" VALUES ({",".join("?" for _ in fields)})', rows)
        available[name] = set(fields)
    if not available:
        raise ValueError
    return available


def _safe_example(column: str, value: Any) -> Any:
    if value is None:
        return None
    if type(value) in (int, float) and (
        _ADDITIVE.fullmatch(column)
        or column in {"atr_seen", "enabled", "flag", "bucket", "p95_net", "p95", "p99", "p50"}
    ):
        return value
    if column == "status" and value in ("kept", "new", "gone"):
        return value
    if (
        column == "model"
        and isinstance(value, str)
        and re.fullmatch(r"gpt-[0-9.]+(?:-(?:astra|sol|luna|codex))?", value)
    ):
        return value
    return "<redacted>"


def _run(
    db: sqlite3.Connection, available: dict[str, set[str]], call: ast.Call, bound: tuple[Any, ...]
) -> Data:
    literal = call.args[0]
    if not isinstance(literal, ast.Constant) or not isinstance(literal.value, str):
        raise ValueError
    sql = literal.value.strip().removesuffix(";")
    split = allowance_index(sql) if len(sql) <= 8000 else None
    inspected = sql
    if split is not None:
        if split > len(bound) or type(bound[split - 1]) is not int or bound[split - 1] < 0:
            raise ValueError
        inspected = re.sub(
            r"(?:^|\()\s*WITH\s+RECURSIVE\b", "WITH", sql, count=1, flags=re.I | re.ASCII
        )
    if (
        not re.match(r"^(?:SELECT|WITH)\b", sql, re.I | re.ASCII)
        or len(sql) > 8000
        or _BLOCK.search(inspected)
        # A derived session_id is a common grouping key. Source schemas
        # still reject private columns. Its value must never reach examples.
        or _sensitive(re.sub(r"\bsession_id\b", "group_key", sql, flags=re.ASCII | re.I))
    ):
        raise ValueError
    functions: set[str] = set()
    reads: set[str] = set()
    deadline = monotonic() + 0.35
    permits = 2048

    def authorize(
        action: int, a: str | None, b: str | None, schema: str | None, via: str | None
    ) -> int:
        nonlocal permits
        permits -= 1
        if permits <= 0 or monotonic() > deadline:
            return sqlite3.SQLITE_DENY
        if action == sqlite3.SQLITE_SELECT:
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_RECURSIVE and split is not None and via == "atr_parts":
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_READ and a and a in available and (not b or b in available[a]):
            reads.add(a)
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_FUNCTION and b and b.lower() in _FUNCTIONS:
            functions.add(b.lower())
            return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY

    remaining = 4000

    def interrupt() -> int:
        nonlocal remaining
        remaining -= 1
        return int(remaining <= 0 or monotonic() > deadline)

    db.set_authorizer(authorize)
    db.set_progress_handler(interrupt, 500)
    if split is None:
        cursor = db.execute(sql, bound)
    else:
        # A typo in a quoted column must fail, not turn into a SQLite string literal.
        previous = db.getconfig(sqlite3.SQLITE_DBCONFIG_DQS_DML)
        db.setconfig(sqlite3.SQLITE_DBCONFIG_DQS_DML, False)
        try:
            cursor = db.execute(sql, bound)
        finally:
            db.setconfig(sqlite3.SQLITE_DBCONFIG_DQS_DML, previous)
    columns = [desc[0] for desc in cursor.description]
    # SQLite also exposes min/max as scalar functions with two or more arguments.
    aggregate = _AGGREGATES.intersection(functions) or (
        functions.intersection({"min", "max"})
        and re.search(
            r"\b(?:GROUP\s+BY|(?:MIN|MAX)\s*\(\s*[\w.]+\s*\))",
            _QUOTED.sub("", sql),
            re.ASCII | re.I,
        )
    )
    if (
        not reads
        or not aggregate
        or len(columns) > 16
        or len({k.casefold() for k in columns}) != len(columns)
        or any(
            not re.fullmatch(_NAME, k) or (k.lower() != "session_id" and _sensitive(k))
            for k in columns
        )
    ):
        raise ValueError
    measures = columns if split is None else columns[2:]
    totals: Data = {k: None for k in measures if _ADDITIVE.fullmatch(k)}
    allocation_rows = []
    positions = {name.casefold(): columns.index(name) for name in measures}
    billing = {"net_tokens", "billed_tokens"}.issubset(positions)
    if billing:
        net, billed = positions["net_tokens"], positions["billed_tokens"]
        totals[columns[billed]] = None
    examples = []
    count = 0
    for count, row in enumerate(cursor, 1):
        if count > 1024 or monotonic() > deadline:
            raise ValueError
        # A product outside SQLite's integer range is promoted to REAL. Reject
        # this before redaction, even if its rounded display looks reasonable.
        if billing and (
            type(row[net]) is not int
            or type(row[billed]) is not int
            or not 0 <= row[billed] <= row[net]
        ):
            raise ValueError("invalid integer billing")
        for column, value in zip(columns, row, strict=True):
            if column in totals and value is not None:
                if type(value) not in (int, float):
                    raise ValueError
                totals[column] = (totals[column] or 0) + value
        if split is not None:
            allocation_rows.append(row)
        elif count <= 2:
            examples.append([_safe_example(k, v) for k, v in zip(columns, row, strict=True)])
    result: Data = dict(columns=columns, count=count, totals=totals, examples=examples)
    if split is not None:
        groups = reconcile(allocation_rows, bound[split - 1])
        result["allocation"] = dict(groups=groups, verified=True)
    elif billing:
        result["allocation"] = dict(verified=False)
    return result


def preview(files: dict[str, bytes], labels: list[str]) -> Data:
    """Read aggregate evidence from Python literals, never from a live data source."""
    try:
        if (
            not 1 <= len(files) <= 12
            or sum(map(len, files.values())) > 1024**2
            or not 1 <= len(labels) <= 4
            or len(set(labels)) != len(labels)
            or any(not re.fullmatch(_NAME, k) or _sensitive(k) for k in labels)
        ):
            return {}
        tables: Data = {}
        bindings: Data = {}
        queries: Data = {}
        for path, raw in files.items():
            _source(path, raw, labels, tables, bindings, queries)
        params = ast.literal_eval(bindings["PARAMS"])
        if len(params) > 16 or not all(map(_scalar, params)) or set(labels) != queries.keys():
            return {}
        with closing(sqlite3.connect(":memory:", cached_statements=0)) as db:
            db.setconfig(sqlite3.SQLITE_DBCONFIG_DEFENSIVE, True)
            db.setconfig(sqlite3.SQLITE_DBCONFIG_ENABLE_LOAD_EXTENSION, False)
            db.setconfig(sqlite3.SQLITE_DBCONFIG_ENABLE_VIEW, False)
            db.setconfig(sqlite3.SQLITE_DBCONFIG_TRUSTED_SCHEMA, False)
            db.setlimit(sqlite3.SQLITE_LIMIT_ATTACHED, 0)
            db.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 32)
            db.setlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH, 8192)
            db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 32768)
            db.setlimit(sqlite3.SQLITE_LIMIT_EXPR_DEPTH, 48)
            db.setlimit(sqlite3.SQLITE_LIMIT_VDBE_OP, 12000)
            db.setlimit(sqlite3.SQLITE_LIMIT_COMPOUND_SELECT, 8)
            db.setlimit(sqlite3.SQLITE_LIMIT_COLUMN, 48)
            # Fixed connection controls, before installing the SELECT-only authorizer.
            db.execute("PRAGMA temp_store=MEMORY")
            available = _populate(db, tables, bindings)
            db.execute("PRAGMA query_only=ON")
            result = {}
            for label in labels:
                call, scope = queries[label]
                result[label] = _run(db, available, call, _bind(call, scope, tuple(params)))
        return result if len(json.dumps(result, allow_nan=False)) <= 4800 else {}
    except (
        ValueError,
        TypeError,
        OverflowError,
        AttributeError,
        KeyError,
        SyntaxError,
        RecursionError,
        sqlite3.Error,
        MemoryError,
    ):
        return {}
