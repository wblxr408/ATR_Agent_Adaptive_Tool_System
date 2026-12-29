"""Project named, static Python exports without evaluating source or returning rows."""

from __future__ import annotations

import ast
import io
import json
from collections import Counter
from typing import Any

from atr.query_evidence import _SENSITIVE, _TABLE, _rows, _schema


def _complete_schema(sql: str) -> dict[str, Any]:
    """Don't discover tables inside comments, literals or unsupported statements."""
    if _SENSITIVE.search(sql):
        return {}
    tables: dict[str, Any] = {}
    seen: set[str] = set()
    end = 0
    for match in _TABLE.finditer(sql):
        name = match[1].casefold()
        if sql[end : match.start()].strip() or name in seen or len(seen) >= 8:
            return {}
        parsed = _schema(match[0])
        if not parsed:
            return {}
        tables.update(parsed)
        seen.add(name)
        end = match.end()
    return tables if not sql[end:].strip() else {}


def _documentation(tree: ast.Module, source: str) -> list[int] | None:
    if not ast.get_docstring(tree, clean=False):
        return None
    doc = tree.body[0]
    if not doc.end_lineno or doc.end_col_offset is None:
        return None
    # End columns use UTF-8 bytes. The caller will read whole lines, so a
    # semicolon or comment following the string can disclose unrelated data.
    with io.StringIO(source, newline=None) as stream:
        length = 0
        for i, line in enumerate(stream, start=1):
            if i < doc.lineno:
                continue
            length += len(line)
            if length > 4096 or len(line.removesuffix("\n")) > 1024:
                return None
            if i == doc.end_lineno:
                if line.encode()[doc.end_col_offset :].strip():
                    return None
                return [doc.lineno, i]
    return None


def project(files: dict[str, bytes], *, compact: bool = False) -> dict[str, Any]:
    """Only the schema and aggregate shape of literal, matching table bindings.

    Report a source span for module documentation. Comments, docstrings, SQL
    bodies, bound values and row data are never part of the response.
    """
    if len(files) != 1:
        return {}
    path, raw = next(iter(files.items()))
    if not path.endswith(".py") or _SENSITIVE.search(path) or len(raw) > 1_048_576:
        return {}
    try:
        source = raw.decode("utf-8-sig")
        tree = ast.parse(source)
        counts: Counter[str] = Counter()
        for i, node in enumerate(ast.walk(tree)):
            if i >= 40_000:
                return {}
            if isinstance(node, ast.Name):
                counts[node.id.casefold()] += 1
        literals = {
            n.targets[0].id.casefold(): n.value
            for n in tree.body
            if isinstance(n, ast.Assign)
            and len(n.targets) == 1
            and isinstance(n.targets[0], ast.Name)
            and counts[n.targets[0].id.casefold()] == 1
        }
        ddl = literals.get("schema")
        if not isinstance(ddl, ast.Constant) or not isinstance(ddl.value, str):
            return {}
        tables = _complete_schema(ddl.value)
        if not tables:
            return {}
        sizes: dict[str, int] = {}
        result: dict[str, Any] = {"tables": tables, "literal_rows": sizes}
        # A few lines at EOF can still expose the entire sample. Match Python's
        # physical line numbering, including CRLF, and return only positions.
        longest = position = line_count = 0
        with io.StringIO(source, newline=None) as stream:
            for line_count, line in enumerate(stream, start=1):
                length = len(line.removesuffix("\n"))
                if length > longest:
                    longest, position = length, line_count
        if longest > 1024:
            result.update(
                line_count=line_count, skip_longest_line={"line": position, "chars": longest}
            )
        if span := _documentation(tree, source):
            result["documentation_lines"] = span
        params = literals.get("params")
        if isinstance(params, (ast.List, ast.Tuple)) and all(
            isinstance(a, ast.Constant) for a in params.elts
        ):
            result["parameter_count"] = len(params.elts)
        for name, schema in tables.items():
            values = literals.get(name.casefold())
            if isinstance(values, (ast.List, ast.Tuple)):
                try:
                    rows = _rows(ast.literal_eval(values), schema)
                except (ValueError, TypeError):
                    continue
                sizes[name.upper()] = len(rows)
                if not compact:
                    nulls = Counter(k for row in rows for k, v in row.items() if v is None)
                    if nulls:
                        schema["null_counts"] = dict(nulls)
        if compact:
            result["compact"] = True
        return result if len(json.dumps(result, ensure_ascii=True)) <= 2304 else {}
    except (SyntaxError, ValueError, RecursionError, OverflowError):
        return {}
