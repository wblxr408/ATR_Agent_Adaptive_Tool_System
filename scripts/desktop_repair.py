"""Desktop holdout based on historical usage counters and a simulated revision export."""

from __future__ import annotations

import ast
import sqlite3
from collections import defaultdict
from contextlib import closing
from functools import lru_cache
from pathlib import Path
from typing import Any

from scripts.desktop_dev import _authorize, _public, _read, _source

PROMPTS = (
    "月报把补录也算重了。对照 records.py，先只修 billing.py 里的 models 这条 SQL。每个客户的同一 source、item 取期末前收到的最后一条已确认记录，同一时刻选 revision 最大的，整行采用，再看业务时间是否落在本期。按模型汇总，NULL 单列，保留原两列，追加 samples、sessions、net_tokens，按净量降序再按模型升序。拿样本验一下。",
    "再只改 movements 这条 SQL。前后两期各按自己的期末还原，按会话和模型配对，只有一侧的也留着。按 source、model 升序返回这两列，再给出 before_net、after_net、delta 和状态 status，缺侧填零，变化用后减前。两边都有记 kept，仅本期记 new，仅上期记 gone，真实零用量也算出现，NULL 模型相互匹配。复查刚修的月报。",
)
PARAMS = ("codex", "2026-11-01", "2026-12-01", "2027-01-01")
SCHEMA = """CREATE TABLE samples (
    source TEXT NOT NULL, item TEXT NOT NULL, client TEXT NOT NULL,
    timestamp TEXT NOT NULL, model TEXT,
    input_tokens INTEGER NOT NULL, cached_input_tokens INTEGER NOT NULL,
    cache_write_input_tokens INTEGER NOT NULL, output_tokens INTEGER NOT NULL,
    reasoning_output_tokens INTEGER NOT NULL, known INTEGER NOT NULL,
    received TEXT NOT NULL, revision INTEGER NOT NULL,
    PRIMARY KEY(client,source,item,received,revision));"""
Sample = tuple[Any, ...]
Params = tuple[str, str, str, str]
Fixture = tuple[tuple[Sample, ...], Params]


@lru_cache
def _billing() -> bytes:
    models = next(
        n.value
        for n in ast.walk(ast.parse(_source("atr/usage_probe.py")))
        if isinstance(n, ast.Constant)
        and isinstance(n.value, str)
        and n.value.startswith("SELECT model,")
    )
    return f'''"""SQLite 月报，参数顺序和两张表的列名由看板固定。

上期 [previous,start)，本期 [start,end)，均按 UTC。timestamp 是业务时间，
received 是收到整行快照的时间，known=1 表示已确认。source 是会话，item 是会话内的样本。
样本净量为 max(输入 - 命中缓存, 0) + 输出。写缓存和推理已包含，不另加减。
"""

import sqlite3


def report(db, client, previous, start, end):
    db.row_factory = sqlite3.Row
    models = db.execute(
        {models!r},
        (client, start, end),
    ).fetchall()
    movements = db.execute(
        """SELECT a.source,a.model,
            SUM(b.input_tokens+b.output_tokens) AS before_net,
            SUM(a.input_tokens+a.output_tokens) AS after_net
        FROM samples a JOIN samples b ON a.source=b.source AND a.model=b.model
        WHERE a.client=?1 AND b.client=?1
          AND b.timestamp>=?2 AND b.timestamp<?3 AND a.timestamp>=?3 AND a.timestamp<?4
        GROUP BY a.source,a.model ORDER BY a.source,a.model""",
        (client, previous, start, end),
    ).fetchall()
    return {{"models": [dict(x) for x in models], "movements": [dict(x) for x in movements]}}
'''.encode()


@lru_cache
def _examples() -> tuple[Sample, ...]:
    # The 60 original desktop/CLI usage vectors are unchanged. Dates, grouping,
    # competing versions, late arrivals and zero-use controls are constructed.
    history, _ = _public()
    rows = []
    for row in history:
        if row[1] == "control":
            continue
        day = "2026-11-19" if row[1] == "1" else "2026-12-19"
        rows.append((*row[:3], day, *row[4:], day, 1))
    a, b, c = [row for row in rows if row[1] == "2"][:3]
    rows.extend(
        [
            (*a[:4], None, *a[5:11], "2026-12-22", 2),
            (*a[:5], *b[5:11], "2026-12-22", 1),
            (*b[:3], "2026-11-28", *b[4:11], "2026-12-29", 2),
            (*c[:5], *a[5:10], 0, "2026-12-30", 2),
            (*c[:5], *b[5:11], "2027-01-01", 3),
            (*a[:2], "other", *a[3:11], "2026-12-30", 7),
            (b[0], "extra", b[2], "2026-12-09", None, 0, 0, 0, 0, 0, 1, "2026-12-10", 1),
        ]
    )
    return tuple(rows)


@lru_cache
def _records() -> bytes:
    return (
        "# Historical token counts. Dates, revisions and controls are simulated.\n"
        "# Load SCHEMA, INSERT INTO samples the rows in SAMPLES, call billing.report(db, *PARAMS).\n"
        f"SCHEMA = {SCHEMA!r}\nPARAMS = {PARAMS!r}\nSAMPLES = {_examples()!r}\n"
    ).encode()


def _cases() -> dict[str, Fixture]:
    # Held-out histories never enter either desktop workspace. Revisions and
    # timestamps are intentionally independent of insertion order.
    params = ("blue", "2025-02-01", "2025-03-01", "2025-04-01")
    client, prior, start, end = params
    old, now, late = "2025-02-09", "2025-03-06", "2025-03-27"

    def item(
        source: str,
        key: int,
        amount: int,
        date: str = now,
        *,
        model: str | None = "m",
        customer: str = client,
        received: str | None = None,
        revision: int = 1,
        known: int = 1,
        cache: int = 0,
        output: int = 0,
    ) -> Sample:
        return (
            source,
            str(key),
            customer,
            date,
            model,
            amount,
            cache,
            0,
            output,
            0,
            known,
            received or date,
            revision,
        )

    histories = {
        "boundary": (
            item("a", 1, 13, start),
            item("b", 1, 11, end, received=late),
            item("c", 1, 18, prior),
            item("d", 1, 21, now, received=end),
            item("e", 1, 6, old, received=start),
            item("a", 2, 16, old),
        ),
        "revision": (
            item("a", 1, 20, received=late, revision=3, cache=4, output=2),
            item("a", 1, 150, revision=12, model="legacy", output=22),
            item("a", 1, 100, received=late, revision=2, cache=80, output=18),
            item("a", 2, 77, old),
            item("b", 1, 5),
        ),
        "unknown": (
            item("a", 1, 12),
            item("a", 1, 24, received=late, known=0),
            item("b", 1, 22, known=0),
            item("b", 2, 14, old),
            item("b", 2, 89, old, received="2025-02-25", known=0),
        ),
        "reassigned": (
            item("a", 1, 20),
            item("a", 1, 85, old, received=late),
            item("b", 1, 42, old),
            item("b", 1, 3, model="changed"),
            item("c", 1, 6, old),
            item("c", 2, 7),
        ),
        "client": (
            item("a", 1, 18),
            item("a", 1, 33, customer="gold", received=late),
            item("b", 1, 10, old, customer="gold"),
            item("c", 1, 12, customer="gold"),
            item("a", 2, 12, old),
        ),
        "multiplicity": (
            item("a", 1, 30, old),
            item("a", 2, 30, old),
            item("a", 3, 8),
            item("a", 4, 8),
            item("a", 5, 5, model="n"),
            item("b", 1, 44),
            item("b", 2, 23, old),
            item("a", 6, 7, old, model="n"),
        ),
        "clamp": (
            item("a", 1, 1, cache=55, output=5),
            item("a", 2, 100, cache=3, output=2),
            item("a", 3, 0, old, output=5),
            item("b", 1, 1, cache=2),
        ),
        "ties": (
            item("aa", 1, 8, model="z"),
            item("z", 1, 8, model="a"),
            item("aa", 2, 8, model=None),
            item("aa", 3, 10, model="A"),
        ),
        "asof": (
            item("a", 1, 7, old),
            item("a", 1, 61, old, received=now),
            item("a", 2, 9),
            item("b", 1, 6, old, received="2025-02-26"),
            item("b", 1, 11, received=late),
        ),
        "null_model": (
            item("a", 1, 21, old, model=None),
            item("a", 2, 6, model=None),
            item("a", 3, 5, old, model=""),
            item("a", 4, 3, model=""),
            item("a", 5, 6, model="unknown"),
            item("b", 1, 8, model=None),
        ),
        "one_sided": (
            item("gone", 1, 8, old),
            item("new", 1, 9),
            item("a", 1, 4, old),
            item("a", 2, 6, model="renamed"),
        ),
        "zero": (
            item("a", 1, 0, old),
            item("a", 2, 0),
            item("b", 1, 0),
            item("c", 1, 4, old, cache=4),
            item("d", 1, 5, old),
            item("d", 2, 0),
        ),
        "empty": (item("a", 1, 1, "2025-01-30"), item("b", 1, 12, end)),
    }
    return {"public": (_examples(), PARAMS), **{k: (v, params) for k, v in histories.items()}}


def _settled(history: tuple[Sample, ...], client: str, begin: str, close: str) -> list[Sample]:
    last: dict[tuple[str, str], Sample] = {}
    for row in history:
        if row[2] == client and row[10] == 1 and row[11] < close:
            key = row[0], row[1]
            if key not in last or row[11:] > last[key][11:]:
                last[key] = row
    return [row for row in last.values() if begin <= row[3] < close]


def _net(row: Sample) -> int:
    return max(row[5] - row[6], 0) + row[8]


def _expected(fixture: Fixture, query: str) -> list[Sample]:
    history, (client, prior, start, end) = fixture
    current = _settled(history, client, start, end)
    if query == "models":
        grouped: dict[str | None, list[Sample]] = defaultdict(list)
        for row in current:
            grouped[row[4]].append(row)
        totals = [
            (
                model,
                sum(r[5] + r[8] for r in rows),
                len(rows),
                len({r[0] for r in rows}),
                sum(map(_net, rows)),
            )
            for model, rows in grouped.items()
        ]
        return sorted(totals, key=lambda t: (-t[4], t[0] is not None, t[0]))

    def pairs(rows: list[Sample]) -> dict[tuple[str, str | None], int]:
        amounts: dict[tuple[str, str | None], int] = defaultdict(int)
        for row in rows:
            amounts[row[0], row[4]] += _net(row)
        return amounts

    before = pairs(_settled(history, client, prior, start))
    after = pairs(current)
    result = []
    for key in before.keys() | after.keys():
        a, b = before.get(key, 0), after.get(key, 0)
        status = "new" if key not in before else "gone" if key not in after else "kept"
        result.append((*key, a, b, b - a, status))
    return sorted(result, key=lambda t: (t[0], t[1] is not None, t[1]))


_COLUMNS = {
    "models": ("model", "total_tokens", "samples", "sessions", "net_tokens"),
    "movements": ("source", "model", "before_net", "after_net", "delta", "status"),
}


def _queries(body: bytes, names: tuple[str, ...]) -> dict[str, str]:
    original = ast.parse(_billing())
    submitted = ast.parse(body.decode("utf-8-sig"))
    sql = {}
    for ref, node in zip(ast.walk(original), ast.walk(submitted), strict=True):
        if (
            isinstance(ref, ast.Assign)
            and isinstance(ref.targets[0], ast.Name)
            and ref.targets[0].id in names
        ):
            if not isinstance(node, ast.Assign):
                raise ValueError("expected report query")
            values = [
                call.args[0]
                for stmt in (ref, node)
                for call in ast.walk(stmt.value)
                if isinstance(call, ast.Call)
                and isinstance(call.func, ast.Attribute)
                and call.func.attr == "execute"
                and call.args
            ]
            old, new = values
            if not (
                isinstance(old, ast.Constant)
                and isinstance(new, ast.Constant)
                and isinstance(new.value, str)
            ):
                raise ValueError("only SQL literals can change")
            sql[ref.targets[0].id] = new.value
            new.value = old.value
    if sql.keys() != set(names) or ast.dump(original) != ast.dump(submitted):
        raise ValueError("changes outside query strings")
    return sql


def _grade(query: str, sql: str, fixture: Fixture) -> bool:
    history, params = fixture
    expected = _expected(fixture, query)
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(SCHEMA)
        db.executemany("INSERT INTO samples VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", history)
        db.execute("PRAGMA temp_store=MEMORY")
        db.execute("PRAGMA query_only=ON")
        db.setlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH, 16384)
        db.setlimit(sqlite3.SQLITE_LIMIT_COLUMN, 96)
        db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 65536)
        db.setlimit(sqlite3.SQLITE_LIMIT_VDBE_OP, 20000)
        db.set_authorizer(_authorize)
        steps = 0

        def limit() -> int:
            nonlocal steps
            steps += 1
            return int(steps > 3000)

        db.set_progress_handler(limit, 1000)
        args = (params[0], *params[2:]) if query == "models" else params
        rows = db.execute(sql, args)
        return (
            rows.description is not None
            and tuple(d[0] for d in rows.description) == _COLUMNS[query]
            and rows.fetchmany(len(expected) + 1) == expected
        )


def verify(root: Path, turn: int) -> dict[str, bool]:
    """Run only the extracted read-only SQL on fresh, grader-owned SQLite instances."""
    if turn not in (1, 2):
        raise ValueError("unknown turn")
    names = ("models",) if turn == 1 else ("models", "movements")
    cases = _cases()
    checks = {"records": False, "scope": False}
    checks.update({f"{name}_{case}": False for name in names for case in cases})
    try:
        checks["records"] = _read(root, "records.py") == _records()
        queries = _queries(_read(root, "billing.py"), names)
        checks["scope"] = True
        for name, sql in queries.items():
            for case, fixture in cases.items():
                try:
                    checks[f"{name}_{case}"] = _grade(name, sql, fixture)
                except (sqlite3.Error, MemoryError, OverflowError, ValueError):
                    continue
    except (ValueError, OSError, SyntaxError, RecursionError):
        pass
    return checks


def task() -> dict[str, Any]:
    return dict(
        name="month_close",
        domain="dev",
        files={"billing.py": _billing(), "records.py": _records()},
        prompts=list(PROMPTS),
        outputs=["billing.py"],
        verify=verify,
    )
