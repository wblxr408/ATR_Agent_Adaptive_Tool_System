"""Compare generated allocation bodies and file deliveries to frozen products in memory.

This is provenance evidence only. A successful independent grade is still
required. Equivalent hand-written queries can legitimately be unmatched.
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
from collections.abc import Sequence
from contextlib import suppress

from atr import adaptive

_TOKEN = re.compile(
    r"""--[^\n]*|/\*.*?\*/|'(?:[^']|'')*'|"(?:[^"]|"")*"|`(?:[^`]|``)*`|\[[^\]]*\]"""
    r"""|[\w$]+|\?\d+|<>|<=|>=|\S""",
    re.DOTALL,
)
_FIRST = ("atr_input", "atr_leaf")
_MAX_BYTES = 262_144


def _tokens(query: str) -> list[str]:
    if "\x00" in query or len(query) > _MAX_BYTES:
        raise ValueError
    parts = []
    for match in _TOKEN.finditer(query):
        token = match[0]
        if token.startswith(("--", "/*")):
            continue
        if token in ("'", '"', "`", "[") or (
            token == "/" and query.startswith("/*", match.start())
        ):
            raise ValueError
        parts.append(token.lower() if token[0].isalpha() and token.isascii() else token)
    if parts and parts[-1] == ";":
        parts.pop()
    if not parts or ";" in parts:
        raise ValueError
    return parts


def _skip_group(parts: list[str], i: int) -> int:
    depth = 0
    for j in range(i, len(parts)):
        depth += (parts[j] == "(") - (parts[j] == ")")
        if not depth:
            return j + 1
    raise ValueError


def _body(query: str, *, generated: bool = False) -> str | None:
    """Only accept the whole final operator or an unmodified SELECT * wrapper."""
    parts = _tokens(query)
    i = 0
    if generated and parts[0] == ",":
        i = 1
    elif parts[0] == "with":
        i = 2 if parts[1:2] == ["recursive"] else 1
        # Skip only complete top-level CTEs. Never search inside a different
        # projection, discarded subquery, SQL literal or comment.
        while i < len(parts) and parts[i] not in _FIRST:
            i += 1  # CTE name, possibly followed by column names
            if parts[i : i + 1] == ["("]:
                i = _skip_group(parts, i)
            if parts[i : i + 1] != ["as"]:
                return None
            i += 1
            if parts[i : i + 2] == ["not", "materialized"]:
                i += 2
            elif parts[i : i + 1] == ["materialized"]:
                i += 1
            if parts[i : i + 1] != ["("]:
                return None
            i = _skip_group(parts, i)
            if parts[i : i + 1] != [","]:
                break
            i += 1
    if parts[i : i + 6] == ["select", "*", "from", "(", "with", "recursive"]:
        if parts[-1] != ")":
            return None
        i += 6
        parts.pop()
    if i == 0 or i >= len(parts) or parts[i] not in _FIRST:
        return None
    return adaptive.key("split-body-v1", parts[i:])


def _exists(db: sqlite3.Connection, table: str = "split_bodies") -> bool:
    return bool(
        db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
    )


def record(db: sqlite3.Connection, thread: str, turn: str, query: str) -> None:
    """Store only an opaque identifier inside the transaction closing the run."""
    # The optional observation must never reject an otherwise valid delivery.
    # Missing evidence will be treated as unknown by the host.
    with suppress(ValueError, sqlite3.Error):
        body = _body(query, generated=True)
        if not body:
            return
        db.execute("""CREATE TABLE IF NOT EXISTS split_bodies(
            thread TEXT, turn TEXT, body TEXT NOT NULL, PRIMARY KEY(thread,turn))""")
        db.execute(
            """INSERT OR IGNORE INTO split_bodies(thread,turn,body)
            SELECT thread,turn,? FROM runs WHERE thread=? AND turn=?
              AND operation='split' AND outcome='computed' AND closed=1""",
            (body, thread, turn),
        )


def _output(name: str, data: bytes) -> str:
    return adaptive.key("workbench-file-v1", name, hashlib.sha256(data).hexdigest())


def record_output(
    db: sqlite3.Connection, thread: str, turn: str, name: str | None, data: bytes | None
) -> None:
    """Keep a marker for previews so a missing delivery receipt cannot look like one."""
    if (name is None) != (data is None):
        return
    with suppress(ValueError, sqlite3.Error):
        mark = _output(name, data) if name is not None and data is not None else "-"
        db.execute("""CREATE TABLE IF NOT EXISTS workbench_outputs(
            thread TEXT, turn TEXT, body TEXT NOT NULL, PRIMARY KEY(thread,turn))""")
        db.execute(
            """INSERT OR IGNORE INTO workbench_outputs(thread,turn,body)
            SELECT thread,turn,? FROM runs WHERE thread=? AND turn=?
              AND operation<>'split' AND outcome='computed' AND closed=1""",
            (mark, thread, turn),
        )


def prune(db: sqlite3.Connection) -> None:
    for table in ("split_bodies", "workbench_outputs"):
        with suppress(sqlite3.Error):
            if _exists(db, table):
                db.execute(f"""DELETE FROM {table} AS b WHERE NOT EXISTS
                    (SELECT 1 FROM runs WHERE thread=b.thread AND turn=b.turn)""")


def _bindings(db: sqlite3.Connection, thread: str, now: float, *, split: bool) -> list[str]:
    table = "split_bodies" if split else "workbench_outputs"
    predicate = "=" if split else "<>"
    try:
        if not _exists(db, table):
            return []
        records = db.execute(
            f"""SELECT r.started,r.expected,r.outcome,r.closed,b.body FROM runs r
            LEFT JOIN {table} b ON b.thread=r.thread AND b.turn=r.turn
            WHERE r.thread=? AND r.operation{predicate}'split' LIMIT 33""",
            (thread,),
        ).fetchall()
    except sqlite3.Error:
        return []
    if not 1 <= len(records) <= 32:
        return []
    bodies: list[str] = []
    folders = set()
    for started, expected, outcome, closed, body in records:
        if (
            closed != 1
            or outcome not in ("computed", "failed")
            or not isinstance(started, (float, int))
            or not now - adaptive.WINDOW <= started <= now
            or not isinstance(expected, str)
            or not re.fullmatch("wb3:[0-9a-f]{64}:[0-9a-f]{64}", expected)
        ):
            return []
        folders.add(expected.split(":")[1])
        if outcome == "computed":
            if not split and body == "-":
                continue
            if not isinstance(body, str) or not re.fullmatch("[0-9a-f]{64}", body):
                return []
            bodies.append(body)
    return bodies if len(folders) == 1 else []


def _match(bodies: list[str], delivered: set[str]) -> dict[str, int | str]:
    if not bodies:
        return dict(state="unknown", generated=0, distinct=0, matched=0)
    generated = set(bodies)
    matched = len(generated.intersection(delivered))
    return dict(
        state="adopted" if matched == len(generated) else "partial" if matched else "unmatched",
        generated=len(bodies),
        distinct=len(generated),
        matched=matched,
    )


def assess(
    db: sqlite3.Connection, thread: str, files: Sequence[bytes], now: float
) -> dict[str, int | str]:
    """Read only. Caller supplies a bound thread and independently frozen SQL bytes."""
    if not 1 <= len(files) <= 32 or any(
        not isinstance(f, bytes) or not f or len(f) > _MAX_BYTES for f in files
    ):
        return _match([], set())
    bodies = _bindings(db, thread, now, split=True)
    if not bodies:
        return _match([], set())
    try:
        delivered = {q for f in files if (q := _body(f.decode("utf-8-sig")))}
    except ValueError:
        return _match([], set())
    return _match(bodies, delivered)


def assess_outputs(
    db: sqlite3.Connection, thread: str, files: dict[str, bytes], now: float
) -> dict[str, int | str]:
    """Compare exact host-supplied final names and bytes without opening paths."""
    bodies = _bindings(db, thread, now, split=False)
    if (
        not bodies
        or len(files) > 32
        or any(
            not isinstance(name, str) or not isinstance(data, bytes) for name, data in files.items()
        )
    ):
        return _match([], set())
    result = _match(bodies, {_output(name, data) for name, data in files.items()})
    # An extra required delivery without a receipt was not produced by this
    # workflow, even if every recorded output made it into the final set.
    if result["state"] == "adopted" and result["matched"] != len(files):
        result["state"] = "partial"
    return result
