"""Two desktop turns for a reporting migration using frozen repository usage vectors."""

from __future__ import annotations

import ast
import sqlite3
from collections import defaultdict
from contextlib import closing
from fractions import Fraction
from functools import lru_cache
from pathlib import Path
from typing import Any

from scripts.desktop_dev import _authorize, _public, _read, _schema, _source

PROMPTS = (
    "迁到新平台后，同一笔请求在两边都入了账。照 export.py 里的归并规则，先修 report.py 的 models 查询。保留原来的两列，再加请求数 samples、去重后的会话数 sessions 和净量 net_tokens。按净量降序，同分按模型名升序，空模型 NULL 也单列，同分排最前。拿导出样本核一下。",
    "财务还要把抵扣后的用量分到各模型。沿用上轮归并后的账，补好 charges 查询。每个会话的净量合计先减一次免费额度，最低算零，余额按该会话各模型的净量占比分。每份先向下取整，剩下的按小数部分从大到小依次各加一，同分按模型名升序，NULL 优先。零用量也保留，整组为零就都记零。按会话、模型升序给出 session_id、model、net_tokens、billed_tokens，复查一下上轮的周报。",
)
PARAMS = ("codex", "2026-12-01", "2026-12-08", 10000)
ROUTES_DDL = """
CREATE TABLE routes(
    client TEXT, source TEXT, valid_from TEXT, valid_to TEXT, revision INTEGER,
    canonical TEXT NOT NULL, PRIMARY KEY(client,source,valid_from,revision)
);
"""
Row = tuple[Any, ...]
Params = tuple[str, str, str, int]
Fixture = tuple[tuple[Row, ...], tuple[Row, ...], Params]


@lru_cache
def _report() -> bytes:
    sql = next(
        n.value
        for n in ast.walk(ast.parse(_source("atr/usage_probe.py")))
        if isinstance(n, ast.Constant)
        and isinstance(n.value, str)
        and n.value.startswith("SELECT model,")
    )
    return f'''"""SQLite 看板直接部署以下两条 SQL 字符串，Python 接口和绑定顺序固定。

把 export.py 的 SCHEMA 载入空库，将 SAMPLES 和 ROUTES 分别按列顺序插入
samples 和 routes。report(db, *PARAMS) 中 free_tokens 是本期每个会话的免费额度。
"""
import sqlite3


def report(db, client, start, end, free_tokens):
    db.row_factory = sqlite3.Row
    models = db.execute(
        {sql!r},
        (client, start, end),
    ).fetchall()
    charges = db.execute(
        """SELECT source AS session_id,model,SUM(input_tokens+output_tokens) AS net_tokens,
             MAX(0,SUM(input_tokens+output_tokens)-?4) AS billed_tokens
        FROM samples WHERE client=?1 AND timestamp>=?2 AND timestamp<?3
        GROUP BY source,model ORDER BY source,model""",
        (client, start, end, free_tokens),
    ).fetchall()
    return {{"models": [dict(r) for r in models], "charges": [dict(r) for r in charges]}}
'''.encode()


@lru_cache
def _history() -> Fixture:
    original, _ = _public()
    rows = list(original)
    routes: list[Row] = []
    # Keep the repository counters intact. Add simulated replays and handoffs.
    for i, r in enumerate(original[:9]):
        alternate = f"bridge-{i}"
        routes.append((r[2], alternate, PARAMS[1], None, 1, r[0]))
        rows.append((alternate, *r[1:]))
        if i % 2 == 0:
            rows.append((alternate, "extra", r[2], "2026-12-04", None, *original[18 + i][5:]))
    routes += [
        ("codex", "bridge-0", "2026-11-01", None, 5, "retired"),
        ("codex", "bridge-1", PARAMS[1], None, 0, "pre-migration"),
        ("codex", "bridge-2", "2026-12-03", "2026-12-04", 2, "trial"),
    ]
    return tuple(rows), tuple(routes), PARAMS


@lru_cache
def _export() -> bytes:
    rows, routes, params = _history()
    return f'''"""迁移对账约定。原始用量取自历史桌面和命令行记录，日期、路由及重放数据为模拟值。

先按客户、窗口 [start,end) 选 known=1 的样本。每行用自己的 timestamp 匹配
同客户、同 source 的 routes，生效区间 [valid_from,valid_to)，结束为空表示长期有效。
多条匹配取 valid_from 最晚的，再取 revision 最大的。canonical 就是最终会话号，
不继续转跳，没匹配到就用原 source。按这个会话号和 item 认定同一请求，
重复时取 timestamp 最新的整行，同刻选原 source 字典序最小的。字符串按 SQLite 默认顺序。
每条请求总量是输入加输出，净量是输入扣命中缓存后最低按零，再加输出。
"""
SCHEMA = {_schema() + ROUTES_DDL!r}
PARAMS = {params!r}
SAMPLES = {rows!r}
ROUTES = {routes!r}
'''.encode()


def _cases() -> dict[str, Fixture]:
    """Isolate migration errors in fresh histories outside the desktop workspaces."""
    customer, begin, end = "test", "2025-04-01", "2025-05-01"
    early, mid, late = "2025-03-10", "2025-04-07", "2025-04-27"

    def row(
        source: str,
        key: str,
        amount: int,
        model: str | None = "m",
        at: str = mid,
        *,
        client: str = customer,
        known: int = 1,
        hit: int = 0,
        out: int = 0,
    ) -> Row:
        return (source, key, client, at, model, amount, hit, 4, out, 2, known)

    def route(
        source: str,
        dest: str,
        start: str = begin,
        stop: str | None = None,
        rev: int = 1,
        client: str = customer,
    ) -> Row:
        return (client, source, start, stop, rev, dest)

    def history(samples: list[Row], routes: list[Row] | None = None, free: int = 5) -> Fixture:
        return tuple(samples), tuple(routes or ()), (customer, begin, end, free)

    return {
        "public": _history(),
        "bounds": history(
            [
                row("a", "1", 11, at=begin),
                row("b", "1", 42, at=end),
                row("c", "1", 3, at=early),
                row("d", "1", 2, client="other"),
                row("e", "1", 21, at=late),
            ],
            [route("b", "a")],
        ),
        "confirmed": history(
            [
                row("a", "i", 8),
                row("b", "i", 88, "ghost", late, known=0),
                row("c", "j", 29, known=0),
                row("d", "j", 3, known=2),
            ],
            [route("b", "a")],
        ),
        "routes": history(
            [
                row("a", "i", 17),
                row("b", "i", 5, at=late),
                row("c", "i", 9),
                row("d", "j", 2),
            ],
            [
                route("a", "b"),
                route("b", "c"),
                route("a", "c", mid, client="other"),
                route("d", "c", client="other"),
            ],
        ),
        "interval": history(
            [
                row("old", "i", 21),
                row("old", "j", 5, at=late),
                row("new", "i", 10, at=begin),
                row("old", "k", 2, at=begin),
            ],
            [route("old", "new", mid, late), route("old", "former", early, mid)],
        ),
        "overlap": history(
            [
                row("q", "1", 90),
                row("x", "1", 3),
                row("x", "2", 4, at=late),
                row("z", "3", 11),
            ],
            [
                route("x", "q", mid, late, 7),
                route("x", "retired", mid, late, 4),
                route("x", "old", early, None, 10),
            ],
        ),
        "winner": history(
            [
                row("z", "id", 21, "older", begin),
                row("b", "id", 17, "reject"),
                row("a", "id", 5, None, hit=2, out=1),
                row("a", "other", 14),
            ],
            [route("z", "target"), route("a", "target"), route("b", "target")],
        ),
        "collision": history(
            [
                row("s:a", "b", 9),
                row("s", "a:b", 7),
                row("s", "b", 15),
            ]
        ),
        "repeat": history(
            [
                row("b", "1", 9),
                row("b", "2", 9),
                row("old", "3", 9),
                row("b", "4", 12, "n"),
                row("other", "1", 9),
                row("old", "5", 2, "n"),
            ],
            [route("old", "b")],
        ),
        "floor": history(
            [
                row("a", "1", 2, hit=7, out=5),
                row("a", "2", 21, hit=2, out=3),
                row("b", "1", 8, hit=14, out=1),
            ]
        ),
        "ties": history(
            [
                row("x", "1", 8, "z"),
                row("x", "2", 8, ""),
                row("x", "3", 8, None),
                row("x", "4", 8, "A"),
            ],
            free=2,
        ),
        "remainders": history(
            [
                row("a", "1", 2, "z"),
                row("a", "2", 3, "y"),
                row("a", "3", 5, "x"),
                row("a", "4", 7, None),
                row("a", "5", 0, "silent"),
            ],
            free=4,
        ),
        "pools": history(
            [
                row("a", "i", 1, "z"),
                row("c", "i", 6, "A"),
                row("a", "j", 1, "A"),
                row("d", "k", 6, "z"),
                row("b", "k", 5, None),
            ],
            [route("d", "c")],
        ),
        "zero": history(
            [
                row("a", "a", 0, None),
                row("a", "b", 2, "", hit=2),
                row("b", "a", 3),
                row("b", "b", 2, "other"),
                row("c", "a", 0),
            ]
        ),
        # Both products fit in SQLite INTEGER. Binary float can turn two
        # distinct fractional remainders into a tie.
        "precision": history(
            [
                row("a", "x", 500000001, "a"),
                row("a", "y", 500000000, "b"),
            ],
            free=1,
        ),
        "empty": history([row("outside", "i", 8, at=end), row("invalid", "i", 3, known=0)]),
    }


def _winners(fixture: Fixture) -> dict[tuple[str, str], Row]:
    samples, routes, (client, start, end, _) = fixture
    result: dict[tuple[str, str], Row] = {}
    # Visit highest priority records last. This deliberately does not use SQL.
    for r in sorted(samples, key=lambda s: s[0], reverse=True):
        if not (r[2] == client and start <= r[3] < end and r[10] == 1):
            continue
        matches = [
            x
            for x in routes
            if x[:2] == (client, r[0]) and x[2] <= r[3] and (x[3] is None or r[3] < x[3])
        ]
        session = max(matches, key=lambda x: (x[2], x[4]))[5] if matches else r[0]
        key = session, r[1]
        if key not in result or result[key][3] <= r[3]:
            result[key] = r
    return result


def _model_key(model: str | None) -> tuple[bool, str]:
    return model is not None, model or ""


def _expected(fixture: Fixture, query: str) -> list[Row]:
    winners = _winners(fixture)
    totals: dict[str, dict[str | None, int]] = defaultdict(lambda: defaultdict(int))
    grouped: dict[str | None, list[Row]] = defaultdict(list)
    for (session, _), r in winners.items():
        totals[session][r[4]] += max(0, r[5] - r[6]) + r[8]
        grouped[r[4]].append(r)
    result: list[Row] = []
    if query == "models":
        for model, items in grouped.items():
            amounts = [v[model] for v in totals.values() if model in v]
            result.append(
                (model, sum(r[5] + r[8] for r in items), len(items), len(amounts), sum(amounts))
            )
        return sorted(result, key=lambda x: (-x[4], _model_key(x[0])))
    free = fixture[2][3]
    for session, parts in sorted(totals.items()):
        net = sum(parts.values())
        billed = max(0, net - free)
        ideal = {model: Fraction(billed * value, net or 1) for model, value in parts.items()}
        left = billed - sum(map(int, ideal.values()))
        priority = sorted(ideal, key=lambda m: (-(ideal[m] % 1), _model_key(m)))
        for model in sorted(parts, key=_model_key):
            result.append(
                (session, model, parts[model], int(ideal[model]) + (model in priority[:left]))
            )
    return result


def _queries(body: bytes) -> dict[str, str]:
    """Only extract the SQL that the original dashboard would actually run."""

    def slots(tree: ast.Module) -> dict[str, ast.Constant]:
        found = {}
        for n in ast.walk(tree):
            if (
                not isinstance(n, ast.Assign)
                or len(n.targets) != 1
                or not isinstance(n.targets[0], ast.Name)
                or n.targets[0].id not in _COLUMNS
            ):
                continue
            calls = [
                c
                for c in ast.walk(n.value)
                if isinstance(c, ast.Call)
                and isinstance(c.func, ast.Attribute)
                and c.func.attr == "execute"
                and c.args
            ]
            if len(calls) != 1:
                raise ValueError
            literal = calls[0].args[0]
            if not isinstance(literal, ast.Constant) or not isinstance(literal.value, str):
                raise ValueError
            found[n.targets[0].id] = literal
        if found.keys() != _COLUMNS.keys():
            raise ValueError
        return found

    original = ast.parse(_report().decode("utf8"))
    submitted = ast.parse(body.decode("utf-8-sig"))
    before, after = slots(original), slots(submitted)
    sql: dict[str, str] = {}
    for label, node in after.items():
        if not isinstance(node.value, str):
            raise ValueError
        sql[label] = node.value
        node.value = before[label].value
    if ast.dump(original) != ast.dump(submitted):
        raise ValueError
    return sql


_COLUMNS = {
    "models": ("model", "total_tokens", "samples", "sessions", "net_tokens"),
    "charges": ("session_id", "model", "net_tokens", "billed_tokens"),
}


def _allow(op: int, a: str | None, b: str | None, db: str | None, via: str | None) -> int:
    # Recursive expressions share the same read-only, in-memory VM budget.
    # Their table reads, functions and any attempted writes are checked separately.
    if op == sqlite3.SQLITE_RECURSIVE:
        return sqlite3.SQLITE_OK
    if op == sqlite3.SQLITE_READ:
        return sqlite3.SQLITE_OK if a in ("samples", "routes") else sqlite3.SQLITE_DENY
    if op == sqlite3.SQLITE_FUNCTION and (b or "").lower() in {"mod", "trunc", "sign"}:
        return sqlite3.SQLITE_OK
    return _authorize(op, a, b, db, via)


def _grade(query: str, sql: str, fixture: Fixture) -> bool:
    samples, routes, params = fixture
    expected = _expected(fixture, query)
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("PRAGMA temp_store=MEMORY")
        db.executescript(_schema() + ROUTES_DDL)
        db.executemany("INSERT INTO samples VALUES (?,?,?,?,?,?,?,?,?,?,?)", samples)
        db.executemany("INSERT INTO routes VALUES (?,?,?,?,?,?)", routes)
        db.execute("PRAGMA query_only=ON")
        db.setlimit(sqlite3.SQLITE_LIMIT_ATTACHED, 0)
        db.setlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH, 16384)
        db.setlimit(sqlite3.SQLITE_LIMIT_COLUMN, 96)
        db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 65536)
        db.setlimit(sqlite3.SQLITE_LIMIT_VDBE_OP, 20000)
        db.set_authorizer(_allow)
        budget = 3000

        def interrupt() -> int:
            nonlocal budget
            budget -= 1
            return int(budget < 0)

        db.set_progress_handler(interrupt, 1000)
        result = db.execute(sql, params[:3] if query == "models" else params)
        return (
            result.description is not None
            and tuple(c[0] for c in result.description) == _COLUMNS[query]
            and result.fetchmany(len(expected) + 1) == expected
        )


def verify(root: Path, turn: int) -> dict[str, bool]:
    if turn not in (1, 2):
        raise ValueError("unknown turn")
    names = ("models",) if turn == 1 else ("models", "charges")
    cases = _cases()
    checks = {"scope": False, "export": False}
    checks.update({f"{name}_{case}": False for name in names for case in cases})
    try:
        checks["export"] = _read(root, "export.py") == _export()
        queries = _queries(_read(root, "report.py"))
        checks["scope"] = True
        for name in names:
            for case, fixture in cases.items():
                try:
                    checks[f"{name}_{case}"] = _grade(name, queries[name], fixture)
                except (sqlite3.Error, MemoryError, ValueError, OverflowError):
                    continue
    except (OSError, SyntaxError, ValueError, RecursionError):
        pass
    return checks


def task() -> dict[str, Any]:
    return dict(
        name="migration",
        domain="dev",
        files={"report.py": _report(), "export.py": _export()},
        prompts=list(PROMPTS),
        outputs=["report.py"],
        verify=verify,
    )
