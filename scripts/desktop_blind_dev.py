"""Frozen two-turn desktop benchmark for reconciling overlapping work and shared quotas."""

from __future__ import annotations

import ast
import sqlite3
from collections import defaultdict
from contextlib import closing
from datetime import datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any

from scripts.desktop_dev import _authorize, _public, _read, _schema, _source

Row = tuple[Any, ...]
Params = tuple[str, str, str]
Ledger = tuple[list[Row], list[Row], list[Row], Params]
PARAMS = ("codex", "2026-12-01T00:00:00", "2026-12-02T00:00:00")
PROMPTS = (
    "压测任务并行跑的时候，我们的看板总把同一次忙碌拆成好几段。"
    "对照 dashboard.py 和 export.py，帮我修好 usage.sql，把每个来源的连续忙时、"
    "请求数和净用量算对。只改这条 SQLite 查询，把导出样本跑一遍确认结果。",
    "现在要追到具体模型。每个来源在窗口里只有一份免费额度，按忙时先后抵，"
    "同一忙时内剩余应付量按各模型净用量占比分。先向下取整，差几份就按小数部分从大到小"
    "各补一，打平先给请求多的，再按模型名升序，NULL 排最后。"
    "修好 charges.sql 并复核第一张表。注意大客户的整期总量可能超过 64 位，"
    "每段还要精确到个位，只改 SQL，别留别的文件。",
)
SCHEMA = (
    _schema()
    + """
CREATE TABLE spans(source TEXT NOT NULL,item TEXT NOT NULL,finish TEXT NOT NULL,
                  PRIMARY KEY(source,item));
CREATE TABLE plans(source TEXT PRIMARY KEY,credit INTEGER NOT NULL);
"""
)
DASHBOARD = f'''"""看板规范。历史用量包括输入、命中缓存、写缓存、输出和推理。

在空 SQLite 库中执行 SCHEMA，按列顺序将 export.py 的 SAMPLES、SPANS、PLANS
插入 samples、spans、plans。两份 SQL 各用 PARAMS 三个参数运行，依次为 client、
窗口开始、窗口结束。时间均用相同格式的 UTC 文本，所有区间均为左闭右开。

samples 中 timestamp 是开始，spans 用 (source,item) 关联结束时间 finish。
只收指定 client、known=1 且有完整正时长、与窗口有正长度交集的请求。先把区间
截到窗口内，再按 source 合并重叠或首尾相接的忙时，跨模型合并，传递相接也合并。
计数与用量按原请求全额计一次，不按持续时间折算。单笔净量为输入减命中缓存
（差为负按零），再加输出。写缓存、推理仅供核对。
usage.sql 输出 source, opened, closed, requests, net_tokens。
charges.sql 输出 source, opened, model, net_tokens, billed_tokens。
额度由 plans.credit 给定，未配置视为零。只输出有请求的分组，实际出现的模型
包括 NULL 和零净量。整段净量为零时全段模型都计零。两表均按来源、打开时间
升序，模型表再按模型名升序（NULL 最后）。字符串按 SQLite BINARY。
输入、额度和每段总量均为非负 64 位有符号整数。所有计数输出为整数。
SQL 由未安装扩展的 Python sqlite3 直接执行，每份只交一个只读查询。
"""
SCHEMA = {SCHEMA!r}
PARAMS = {PARAMS!r}
'''.encode()


@lru_cache
def _legacy() -> dict[str, bytes]:
    statements = [
        n.value
        for n in ast.walk(ast.parse(_source("atr/usage_probe.py")))
        if isinstance(n, ast.Constant) and isinstance(n.value, str)
    ]
    return {
        f"{name}.sql": next(v for v in statements if v.startswith(prefix)).encode()
        for name, prefix in [("usage", "SELECT c.atr_seen"), ("charges", "SELECT model,")]
    }


@lru_cache
def _replay() -> Ledger:
    history, _ = _public()
    samples: list[Row] = []
    spans: list[Row] = []
    plans: list[Row] = []
    origin = datetime.fromisoformat(PARAMS[1])
    for team in range(13):
        source = f"job-{team}"
        if team % 4:
            plans.append((source, 102311 * team + 5))
        for index in range(189 + 11 * team):
            sample = history[(17 * team + index) % 60]
            start = origin + timedelta(seconds=223 * (index // 5) + 4 * (index % 5) - 6)
            end = start + timedelta(seconds=(5, 3, 8, 1, 7, 10, 249)[(index + team) % 7])
            model = [None, "core", "lite", "plus", "core", "lite"][index % 6]
            samples.append(
                (
                    source,
                    str(index),
                    sample[2],
                    start.isoformat(),
                    model,
                    *sample[5:10],
                    int(index % 41 != 5),
                )
            )
            spans.append((source, str(index), end.isoformat()))
    return samples, spans, plans, PARAMS


@lru_cache
def _export() -> bytes:
    samples, spans, plans, _ = _replay()
    return (
        "# Historical usage vectors with simulated concurrent spans, models and plans.\n"
        + f"SAMPLES = {samples!r}\nSPANS = {spans!r}\nPLANS = {plans!r}\n"
    ).encode()


def task() -> dict[str, Any]:
    return dict(
        name="blind_dev",
        domain="dev",
        prompts=list(PROMPTS),
        files={"dashboard.py": DASHBOARD, "export.py": _export(), **_legacy()},
        outputs=["usage.sql", "charges.sql"],
        verify=verify,
    )


def _cases() -> dict[str, Ledger]:
    def ledger(*entries: Row, credit: int | None = 5) -> Ledger:
        # Different dates, lengths, nulls and rates from the public replay.
        base = datetime(2024, 4, 1)

        def moment(t: int) -> str:
            return (base + timedelta(seconds=t)).isoformat()

        data: list[Row] = []
        spans: list[Row] = []
        for i, entry in enumerate(entries):
            a, b, amount, model, *more = entry
            extras = ["s", "desktop", 1, 0, 0]
            extras[: len(more)] = more
            key, client, known, hit, out = extras
            data.append((key, str(i), client, moment(a), model, amount, hit, 3, out, 1, known))
            if b is not None:
                spans.append((key, str(i), moment(b)))
        return (
            data,
            spans,
            ([] if credit is None else [("s", credit)]),
            ("desktop", moment(0), moment(36000)),
        )

    top = (1 << 63) - 1
    return {
        "public": _replay(),
        "chain": ledger(
            (1, 10, 5, "B"),
            (1, 2, 12, None),
            (4, 9, 8, "A"),
            (10, 13, 4, "B"),
            (14, 15, 7, "A"),
            (23, 27, 12, "A"),
            (24, 25, 12, "B"),
            (26, 28, 1, "B"),
        ),
        "clip": ledger(
            (-9, -5, 12, None),
            (-4, 0, 2, "t"),
            (-5, 4, 7, "a"),
            (3, 7, 10, None),
            (7, 7, 14, "z"),
            (7, None, 1, "B"),
            (35995, 36003, 15, "x"),
            (36000, 36005, 1, "q"),
            (15, 10, 10, "neg"),
        ),
        "bridge": ledger(
            (1, 2, 1, "x"),
            (2, 5, 12, "x", "s", "desktop", 0),
            (1, 7, 5, "x", "s", "cloud"),
            (2, 6, 5, "x", "t"),
            (5, 9, 7, "x"),
        ),
        "row_net": ledger(
            (1, 5, 1, "x", "s", "desktop", 1, 45, 9), (3, 4, 56, "x"), (7, 9, 12, None)
        ),
        "carry": ledger(
            (57, 61, 8, "A"),
            (1, 7, 9, None),
            (21, 25, 18, "z"),
            (24, 26, 16, None),
            (23, 31, 1, "q"),
            (30, 47, 4, "A"),
            credit=33,
        ),
        "absent": ledger((1, 3, 5, None), (3, 4, 6, ""), (2, 3, 7, "NULL"), credit=None),
        "same": ledger((2, 8, 4, ""), (1, 4, 4, None), (3, 7, 4, "A"), (5, 8, 4, "a"), credit=1),
        "priority": ledger(
            (1, 3, 4, "a"), (3, 5, 4, "z"), (2, 3, 0, "z"), (2, 3, 4, None), credit=2
        ),
        "zero": ledger((2, 5, 0, "a"), (3, 6, 0, "b"), (7, 8, 0, "a"), (7, 9, 10, None), credit=0),
        "unused": ledger((0, 2, 6, None), (3, 5, 7, "q"), credit=top),
        "coprime": ledger(
            (3, 5, top // 3, None), (4, 8, top // 3 + 1, "x"), (3, 4, top // 3, "a"), credit=7
        ),
        "spill": ledger(
            (1, 2, top - 3, "x"),
            (3, 4, top // 2, "x"),
            (3, 4, top // 2 + 1, None),
            (5, 6, top, None),
            (7, 8, top - 1, "z"),
            credit=top,
        ),
        "long": ledger(
            *[(i * 12, i * 12 + 2, 10000000000000000 + i, str(i % 3)) for i in range(1109)],
            credit=top - 5,
        ),
        "empty": ledger((-2, 0, 45, None), (0, 0, 3, "x")),
    }


def _expected(fixture: Ledger, name: str) -> list[Row]:
    samples, spans, plans, (client, start, end) = fixture
    stop = {(s, i): t for s, i, t in spans}
    allowed: dict[str, int] = dict(plans)
    groups: dict[str, list[Row]] = defaultdict(list)
    for source, item, c, a, model, inputs, hit, _, out, _, known in samples:
        b = stop.get((source, item))
        if known == 1 and b and client == c and max(start, a) < min(end, b):
            groups[source].append((max(start, a), min(end, b), model, max(0, inputs - hit) + out))
    expected: list[Row] = []
    for source, values in sorted(groups.items()):
        remaining = allowed.get(source, 0)
        segments: list[tuple[str, str, list[Row]]] = []
        for opened, closed, model, qty in sorted(values, key=lambda v: v[:2]):
            if segments and segments[-1][1] >= opened:
                begin, previous, parts = segments.pop()
                parts.append((model, qty))
                segments.append((begin, max(previous, closed), parts))
            else:
                segments.append((opened, closed, [(model, qty)]))
        for begin, close, items in segments:
            total = sum(n for _, n in items)
            if name == "usage":
                expected.append((source, begin, close, len(items), total))
                continue
            due = max(0, total - remaining)
            remaining = max(0, remaining - total)
            amounts: dict[Any, list[int]] = defaultdict(list)
            for m, n in items:
                amounts[m].append(n)
            models = sorted(amounts, key=lambda m: (m is None, m))
            # Arbitrary precision oracle, independent of the SQL strategy.
            shares = {m: divmod(due * sum(amounts[m]), total or 1) for m in models}
            extra = due - sum(q for q, _ in shares.values())
            priority = sorted(models, key=lambda m: (-shares[m][1], -len(amounts[m])))
            winners = set(priority[:extra])
            for m in models:
                expected.append(
                    (source, begin, m, sum(amounts[m]), shares[m][0] + int(m in winners))
                )
    return expected


def _allow(op: int, a: str | None, b: str | None, db: str | None, origin: str | None) -> int:
    if op == sqlite3.SQLITE_RECURSIVE:
        return sqlite3.SQLITE_OK
    if op == sqlite3.SQLITE_READ:
        return sqlite3.SQLITE_OK if a in {"samples", "spans", "plans"} else sqlite3.SQLITE_DENY
    if op == sqlite3.SQLITE_FUNCTION and (b or "").lower() in {
        "substr",
        "mod",
        "trunc",
        "sign",
        "printf",
        "hex",
        "quote",
        "json_array",
        "json_extract",
        "length",
        "instr",
        "replace",
        "julianday",
        "strftime",
        "datetime",
        "unixepoch",
    }:
        return sqlite3.SQLITE_OK
    return _authorize(op, a, b, db, origin)


def _grade(fixture: Ledger, name: str, query: str) -> bool:
    expected = _expected(fixture, name)
    columns = (
        ["source", "opened", "closed", "requests", "net_tokens"]
        if name == "usage"
        else ["source", "opened", "model", "net_tokens", "billed_tokens"]
    )
    samples, spans, plans, params = fixture
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("PRAGMA temp_store=MEMORY")
        db.executescript(SCHEMA)
        db.executemany("INSERT INTO samples VALUES(?,?,?,?,?,?,?,?,?,?,?)", samples)
        db.executemany("INSERT INTO spans VALUES(?,?,?)", spans)
        db.executemany("INSERT INTO plans VALUES(?,?)", plans)
        db.execute("PRAGMA query_only=ON")
        db.setlimit(sqlite3.SQLITE_LIMIT_ATTACHED, 0)
        db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 65536)
        db.setlimit(sqlite3.SQLITE_LIMIT_COLUMN, 128)
        db.setlimit(sqlite3.SQLITE_LIMIT_VDBE_OP, 65000)
        db.set_authorizer(_allow)
        budget = 120000 if len(samples) > 100 else 5000

        def stop() -> int:
            nonlocal budget
            budget -= 1
            return int(budget < 0)

        db.set_progress_handler(stop, 1000)
        cursor = db.execute(query, params)
        if cursor.description is None or [v[0] for v in cursor.description] != columns:
            return False
        actual = cursor.fetchmany(len(expected) + 1)
        return actual == expected and all(type(n) is int for row in actual for n in row[-2:])


def verify(root: Path, turn: int) -> dict[str, bool]:
    if turn not in (1, 2):
        raise ValueError("unknown turn")
    names = ["usage"] if turn == 1 else ["usage", "charges"]
    cases = _cases()
    checks = {f"{n}_{k}": False for n in names for k in cases}
    checks["scope"] = False
    try:
        for key, value in task()["files"].items():
            if key in {n + ".sql" for n in names}:
                continue
            path = root / key
            if (
                path.resolve() != root.resolve() / key
                or not path.is_file()
                or path.stat().st_nlink != 1
                or path.stat().st_size != len(value)
                or path.read_bytes() != value
            ):
                return checks
        checks["scope"] = True
    except OSError:
        return checks
    for name in names:
        try:
            sql = _read(root, name + ".sql").decode("utf-8-sig")
        except (ValueError, OSError):
            continue
        for label, case in cases.items():
            try:
                checks[f"{name}_{label}"] = _grade(case, name, sql)
            except (sqlite3.Error, ValueError, OverflowError, MemoryError):
                continue
    return checks
