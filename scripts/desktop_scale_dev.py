"""A two-turn SQLite settlement exercise on repeated historical usage counters."""

from __future__ import annotations

import ast
import sqlite3
from collections import defaultdict
from contextlib import closing
from datetime import date, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any

from scripts.desktop_dev import _authorize, _public, _read, _schema, _source

Row = tuple[Any, ...]
Params = tuple[str, str, str]
Ledger = tuple[list[Row], list[Row], list[Row], Params]

PROMPTS = (
    "新版采集器改发累计快照后，跨月和中途转组的账都不对了。"
    "对照 ledger.py 的口径和 PARAMS 样本，修好 dashboard.py 的 usage 查询，"
    "按费用池和模型算出本期请求数、非缓存输入和输出，实际跑一遍核对。"
    "这个看板只部署 SQLite 字符串，这轮只换 usage 的 SQL，保留原接口。",
    "财务还要把每个费用池的免费额度用掉。输出都得付费，只有非缓存输入能抵，"
    "每个池只扣一次。剩余应付输入按模型的非缓存输入占比分，先向下取整，"
    "差几份就按余数从大到小各补一，同分按模型名升序，NULL 优先。"
    "把 charges 查询补好，保留上轮结果，只改 SQL。请复核两张表，"
    "包括接近 64 位上限的大账单，不能差一个 token。",
)
PARAMS = ("codex", "2026-12-01", "2027-01-01")
SCHEMA = (
    _schema()
    + """
CREATE TABLE seats(
    source TEXT NOT NULL, since TEXT NOT NULL, version INTEGER NOT NULL, pool TEXT,
    PRIMARY KEY(source,since,version));
CREATE TABLE coupons(pool TEXT, allowance INTEGER NOT NULL);
"""
)


@lru_cache
def _dashboard() -> bytes:
    queries = [
        n.value
        for n in ast.walk(ast.parse(_source("atr/usage_probe.py")))
        if isinstance(n, ast.Constant) and isinstance(n.value, str)
    ]
    usage = next(v for v in queries if v.startswith("SELECT c.atr_seen"))
    charges = next(v for v in queries if v.startswith("SELECT model,"))
    return f'''"""Query strings are deployed directly. See ledger.py for the settlement contract."""
import sqlite3


def report(db, client, start, end):
    db.row_factory = sqlite3.Row
    usage = db.execute(
        {usage!r},
        (client, start, end),
    ).fetchall()
    charges = db.execute(
        {charges!r},
        (client, start, end),
    ).fetchall()
    return {{"usage": [dict(r) for r in usage], "charges": [dict(r) for r in charges]}}
'''.encode()


@lru_cache
def _replay() -> Ledger:
    samples = []
    seats = []
    coupons = [(None, 117), ("alpha", 1532014), ("beta", 693203), ("gamma", 10000000)]
    vectors, _ = _public()
    for j in range(36):
        src = f"client-{j:02d}"
        counters = [0] * 5
        for k in range(44):
            if k in (14, 31):
                counters = [0] * 5
            history = vectors[(j * 13 + k) % 60]
            counters = [x + y for x, y in zip(counters, history[5:10], strict=True)]
            when = (date(2026, 11, 27) + timedelta(days=9 * k // 10)).isoformat()
            model = (None, "inline", "standard", "bulk")[(j + k) % 4]
            samples.append((src, f"{k:02d}", "codex", when, model, *counters, int(k % 23 != 7)))
        choices = ("alpha", "beta", "gamma", "personal", None)
        if j % 6:
            seats.append((src, "2026-11-01", 1, choices[j % 5]))
        seats.append((src, "2026-12-10", 2, choices[(j + 2) % 5]))
        seats.append((src, "2026-12-10", 1, "old"))
        seats.append((src, "2026-12-26", 1, choices[(j + 3) % 5]))
    return samples, seats, coupons, PARAMS


@lru_cache
def _ledger() -> bytes:
    samples, seats, coupons, params = _replay()
    return f'''"""月结口径。累计计数由历史软件试验的单笔计数合成，日期、归属、重置及优惠为回放场景。
空库运行 SCHEMA，SAMPLES、SEATS、COUPONS 按列顺序分别插入 samples、seats、coupons。
用 report(db,*PARAMS) 查数据。其他表为空。每条查询单独部署到标准 SQLite，无自定义函数。

PARAMS 依次为客户、开始日、结束日，时间按 YYYY-MM-DD。过滤指定 client、known=1 的行。
按 source 独立跟踪快照，按 timestamp、item 文本升序，换模型、换池均不重置。
对输入 input_tokens、命中缓存 cached_input_tokens、输出 output_tokens 三个累计量，
若首条或其中任一低于上一条有效快照，三项都按本条全量，其他情况三项分别取差。
写缓存和推理只作参考，不参与重置或计量。逐条非缓存输入为输入增量扣命中增量，最低零。
只汇总开始日（含）到结束日（不含）的快照，但计算差额须接续期前历史。每条计一次请求。

归属以本条快照当日为准。seats 选同 source、since 不晚于当天的最后一次生效记录，
同日取 version 最大的，pool 为 NULL 表示回到公共池。无记录也归公共池。
每个池每个模型一行，池和模型都可为 NULL，与空串不同。两表按 pool、model 升序，
NULL 优先，字符串按 SQLite BINARY。零用量也保留。只列有本期请求的组合。
usage 列为 pool,model,requests,fresh_input,output_tokens。
charges 列为 pool,model,net_tokens,billed_tokens，分别表示抵扣前和抵扣后总用量（含输出）。
coupons 每池至多一行，公共池也可有配置。未配置视为零，抵完最低为零。
全部计数、额度和各池本期净量在非负有符号 64 位范围，全表合计不保证。
所有输出计数需为整数。
"""
SCHEMA = {SCHEMA!r}
PARAMS = {params!r}
SAMPLES = {samples!r}
SEATS = {seats!r}
COUPONS = {coupons!r}
'''.encode()


def task() -> dict[str, Any]:
    return dict(
        name="scale_dev",
        domain="dev",
        files={"dashboard.py": _dashboard(), "ledger.py": _ledger()},
        outputs=["dashboard.py"],
        prompts=list(PROMPTS),
        verify=verify,
    )


def _cases() -> dict[str, Ledger]:
    early, first, mid, last = "2024-11-30", "2024-12-01", "2024-12-02", "2025-01-01"
    params = ("app", first, last)

    def event(
        item: str,
        amount: int,
        model: str | None = "basic",
        *,
        day: str = first,
        source: str = "x",
        client: str = "app",
        hit: int = 0,
        out: int = 0,
        known: int = 1,
        detail: int = 2,
    ) -> Row:
        return source, item, client, day, model, amount, hit, detail, out, detail, known

    def case(*samples: Row, seats: list[Row] | None = None, free: int = 5) -> Ledger:
        return list(samples), seats or [], [(None, free)], params

    top = (1 << 63) - 1
    return {
        "public": _replay(),
        "window": case(
            event("a", 45, day=early, hit=3, out=12),
            event("b", 65, hit=12, out=13),
            event("c", 91, day=last),
            event("e", 22, day=early, source="b"),
        ),
        "known": case(
            event("a", 16),
            event("b", 3, known=0),
            event("c", 1, client="cli"),
            event("d", 25, "end"),
            event("e", 9, known=0),
        ),
        "cache_reset": case(event("1", 23, hit=12, out=1), event("2", 36, hit=2, out=9)),
        "output_reset": case(event("1", 11, out=9), event("2", 13, "m", out=2)),
        "input_reset": case(event("1", 45, hit=2, out=3), event("2", 16, hit=9, out=5)),
        "detail": case(event("1", 20, out=7, detail=9), event("2", 33, out=13, detail=0)),
        "row_clamp": case(event("a", 18, hit=1), event("b", 19, hit=8), event("c", 37, hit=9)),
        "text_order": case(event("2", 45, None), event("10", 20, "m"), event("11", 35, "n")),
        "assignment": (
            [
                event("a", 15, day=early),
                event("b", 24),
                event("c", 54, day=mid),
                event("a", 17, source="y"),
            ],
            [
                ("x", early, 7, "old"),
                ("x", first, 3, "new"),
                ("x", first, 2, "discard"),
                ("x", mid, 1, None),
                ("y", last, 2, "future"),
            ],
            [("new", 4), (None, 7), ("old", 9)],
            params,
        ),
        "named_pools": (
            [event(str(j), 19 + j, None if j % 2 else "a", source=str(j)) for j in range(8)],
            [(str(j), first, 1, [None, "", "NULL", "sales"][j // 2]) for j in range(8)],
            [(None, 5), ("", 11), ("sales", 8)],
            params,
        ),
        "tie": case(
            event("a", 6, "A"),
            event("b", 12, ""),
            event("c", 18, None),
            event("d", 24, "a"),
            free=3,
        ),
        "zero": case(
            event("1", 0, None, out=7),
            event("2", 22, "q", hit=22, out=11),
            event("3", 0, "x", source="b"),
        ),
        "protected": case(
            event("1", 21, "b", hit=17, out=100),
            event("2", 45, "a", hit=19, out=101),
            event("3", 46, None, hit=20, out=103),
            free=17,
        ),
        "unused": case(event("1", 12, out=9), event("2", 21, None, out=18), free=top),
        "wide": case(
            event("a", top // 3, None),
            event("b", top // 3 + 1, "a", source="y"),
            event("c", top // 3, "b", source="z"),
            free=7,
        ),
        "per_pool_limit": (
            [
                event("1", top, source="a"),
                event("1", top - 2, source="b", out=2),
                event("1", top - 1, source="c", hit=top - 2, out=top - 2),
            ],
            [("a", early, 1, "a"), ("b", early, 1, "b"), ("c", early, 1, "c")],
            [("a", 1023), ("b", 0), ("c", top)],
            params,
        ),
        "long": case(
            *[
                event(f"{i:04d}", 89 * i, "model" + str(i % 13), hit=i, out=12 * i)
                for i in range(1800)
            ],
            free=257,
        ),
        "empty": case(event("1", 7, day=early), event("2", 8, known=0), event("3", 23, day=last)),
    }


def _expected(data: Ledger, name: str) -> list[Row]:
    samples, seats, credits, (client, start, end) = data
    previous: dict[str, tuple[int, int, int]] = {}
    pooled: dict[Any, dict[Any, list[int]]] = defaultdict(lambda: defaultdict(lambda: [0, 0, 0]))
    for source, _item, who, day, model, full, hit, _, out, _, known in sorted(
        samples, key=lambda row: (row[3], row[1])
    ):
        if who != client or not known:
            continue
        current = (full, hit, out)
        prior = previous.get(source, (0, 0, 0))
        previous[source] = current
        if not start <= day < end:
            continue
        diff = [x - y for x, y in zip(current, prior, strict=True)]
        if min(diff) < 0:
            diff = list(current)
        match = [r for r in seats if r[0] == source and r[1] <= day]
        pool = max(match, key=lambda r: r[1:3])[3] if match else None
        record = pooled[pool][model]
        record[0] += 1
        record[1] += max(0, diff[0] - diff[1])
        record[2] += diff[2]

    def nullable(x: str | None) -> tuple[bool, str]:
        return (x is not None, x or "")

    result: list[Row] = []
    allowances: dict[Any, int] = dict(credits)
    for pool in sorted(pooled, key=nullable):
        groups = pooled[pool]
        models = sorted(groups, key=nullable)
        if name == "usage":
            result.extend((pool, m, *groups[m]) for m in models)
            continue
        total = sum(t[1] for t in groups.values())
        target = max(0, total - allowances.get(pool, 0))
        parts = {m: divmod(target * groups[m][1], total or 1) for m in models}
        remaining = target - sum(p[0] for p in parts.values())
        extra = set(sorted(models, key=lambda m: -parts[m][1])[:remaining])
        for m in models:
            _, fresh, billed_output = groups[m]
            result.append(
                (pool, m, fresh + billed_output, billed_output + parts[m][0] + int(m in extra))
            )
    return result


def _queries(body: bytes, turn: int) -> dict[str, str]:
    def slots(tree: ast.Module) -> dict[str, ast.Constant]:
        result = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
                key = node.targets[0].id
                if key not in ("usage", "charges"):
                    continue
                call = node.value
                if not (
                    isinstance(call, ast.Call)
                    and isinstance(call.func, ast.Attribute)
                    and isinstance(call.func.value, ast.Call)
                    and call.func.value.args
                    and isinstance(call.func.value.args[0], ast.Constant)
                    and isinstance(call.func.value.args[0].value, str)
                ):
                    raise ValueError("expected SQL literal")
                result[key] = call.func.value.args[0]
        return result

    before = ast.parse(_dashboard())
    after = ast.parse(body.decode("utf-8-sig"))
    old = slots(before)
    new = slots(after)
    if old.keys() != new.keys():
        raise ValueError("missing dashboard query")
    sql = {}
    for key in ("usage",) if turn == 1 else ("usage", "charges"):
        sql[key] = str(new[key].value)
        new[key].value = old[key].value
    if ast.dump(before) != ast.dump(after):
        raise ValueError("unexpected change to dashboard")
    return sql


def _allow(op: int, a: str | None, b: str | None, db: str | None, src: str | None) -> int:
    if op == sqlite3.SQLITE_RECURSIVE:
        return sqlite3.SQLITE_OK
    if op == sqlite3.SQLITE_READ:
        return (
            sqlite3.SQLITE_OK
            if a in {"samples", "seats", "coupons", "cursors", "probe_events"}
            else sqlite3.SQLITE_DENY
        )
    if op == sqlite3.SQLITE_FUNCTION and (b or "").lower() in {
        "mod",
        "sign",
        "trunc",
        "printf",
        "quote",
        "hex",
        "json_array",
        "json_extract",
        "substr",
        "date",
        "datetime",
        "strftime",
        "julianday",
        "instr",
        "replace",
        "unicode",
        "char",
    }:
        return sqlite3.SQLITE_OK
    return _authorize(op, a, b, db, src)


def _grade(fixture: Ledger, query: str, name: str) -> bool:
    rows, seats, plans, params = fixture
    expected = _expected(fixture, name)
    columns = ["pool", "model"] + (
        ["requests", "fresh_input", "output_tokens"]
        if name == "usage"
        else ["net_tokens", "billed_tokens"]
    )
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("PRAGMA temp_store=MEMORY")
        db.executescript(SCHEMA)
        db.executemany("INSERT INTO samples VALUES(?,?,?,?,?,?,?,?,?,?,?)", rows)
        db.executemany("INSERT INTO seats VALUES(?,?,?,?)", seats)
        db.executemany("INSERT INTO coupons VALUES(?,?)", plans)
        db.execute("PRAGMA query_only=ON")
        db.setlimit(sqlite3.SQLITE_LIMIT_ATTACHED, 0)
        db.setlimit(sqlite3.SQLITE_LIMIT_COLUMN, 128)
        db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 65536)
        db.setlimit(sqlite3.SQLITE_LIMIT_VDBE_OP, 65536)
        db.set_authorizer(_allow)
        budget = 100000 if len(rows) > 100 else 5000

        def halt() -> int:
            nonlocal budget
            budget -= 1
            return int(budget < 0)

        db.set_progress_handler(halt, 1000)
        result = db.execute(query, params)
        if not result.description or [c[0] for c in result.description] != columns:
            return False
        actual = result.fetchmany(len(expected) + 1)
        return actual == expected and all(type(v) is int for row in actual for v in row[2:])


def verify(root: Path, turn: int) -> dict[str, bool]:
    if turn not in (1, 2):
        raise ValueError("unknown turn")
    cases = _cases()
    names = ("usage",) if turn == 1 else ("usage", "charges")
    checks = {f"{n}_{c}": False for n in names for c in cases}
    checks["scope"] = False
    try:
        path = root / "ledger.py"
        if (
            path.resolve() != root.resolve() / "ledger.py"
            or not path.is_file()
            or path.stat().st_nlink != 1
            or path.stat().st_size != len(_ledger())
            or path.read_bytes() != _ledger()
        ):
            return checks
        sql = _queries(_read(root, "dashboard.py"), turn)
        checks["scope"] = True
        for name in names:
            for label, fixture in cases.items():
                try:
                    checks[f"{name}_{label}"] = _grade(fixture, sql[name], name)
                except (sqlite3.Error, ValueError, OverflowError, MemoryError):
                    continue
    except (SyntaxError, RecursionError, ValueError, OSError):
        pass
    return checks
