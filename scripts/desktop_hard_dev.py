"""Three-turn as-of reconciliation and exact daily billing on historical usage vectors."""

from __future__ import annotations

import ast
import sqlite3
from collections import defaultdict
from contextlib import closing
from fractions import Fraction
from functools import lru_cache
from pathlib import Path
from typing import Any

from scripts.desktop_dev import _authorize, _public, _read, _source

PROMPTS = (
    "我们把以前的用量看板接到了新版流水，月末补报后每天的成本全乱了。"
    "对照 contract.py 和 records.py 里的账，修好 report.py 的 daily 查询，"
    "按租户、模型和发生日列出计费尝试数、成功尝试数和净量。拿导出来的数据实际验证一下。"
    "只改对应的 SQL 字符串，别改调用接口或者样本。",
    "再帮我把每个租户每个模型自己的免费额度扣掉，按每天的净量把剩余计费量分回各天。"
    "先向下取整，差几个就给小数部分最大的几天各补一，同分先给早的。"
    "哪怕单组净量接近 64 位整数上限也要精确到个位，零用量的天也留着。"
    "按 contract.py 里的接口补好 charges 查询，仍然只改 SQL，复验两张表。",
    "运营还想知道失败重试到底花了多少。给 charges 末尾再加 failed_billed_tokens 和 "
    "ok_billed_tokens，把每天已经分好的账单按当天失败和成功各自的净量占比再分一次。"
    "仍然先取整再补，余数相同优先给失败，整天用量为零就都填零。"
    "前两轮的列和值都要保留，仍然只改 SQL，拿大数和零用量复验一下。",
)
PARAMS = ("2026-12-01", "2027-01-01", "2027-01-05")
SCHEMA = """
CREATE TABLE attempts (
  tenant TEXT NOT NULL, item TEXT NOT NULL, attempt INTEGER NOT NULL,
  posted TEXT NOT NULL, revision INTEGER NOT NULL, day TEXT NOT NULL,
  model TEXT, state TEXT NOT NULL, input_tokens INTEGER NOT NULL,
  cached_input_tokens INTEGER NOT NULL, output_tokens INTEGER NOT NULL,
  PRIMARY KEY(tenant,item,attempt,posted,revision)
);
CREATE TABLE credits(tenant TEXT NOT NULL,model TEXT,free_tokens INTEGER NOT NULL);
"""
CONTRACT = f'''"""SQLite 对账规范。原始计数取自历史软件实验，日期、租户、重试和更正用于模拟重放。

把 records.py 的 ATTEMPTS 和 CREDITS 按列顺序插入两表，执行 report(db,*PARAMS)。
仅部署 report.py 内的两条 SQLite 查询字面量，无 UDF 或扩展。参数依次为
开始日、结束日和记账截止日，均按 YYYY-MM-DD 文本。截止日当天的补报也有效。
每个租户内同 item、attempt 是同一次尝试。先在已入账的版本中取 posted 最晚、
同日 revision 最大的整行，再按该行的发生日 day 限制在左闭右开的月度窗口。
void 作废，不回退。ok 成功和 failed 失败都计费，同一个请求重试按不同尝试分别计。
每次净量是输入减去命中缓存（差额最低零）再加输出。模型 NULL 独立成组。

daily 列为 tenant,model,day,attempts,successes,net_tokens。
charges 列为 tenant,model,day,net_tokens,billed_tokens。额度表中每组至多一行，
同一租户、模型（包括 NULL）的额度只抵一次，没配置算零，抵后最低为零。
仅列实际有计费尝试的组和发生日，均按 tenant,model,day 升序（SQLite 默认，NULL 在前）。
所有计数非负且是整数，各组月净量、额度及每个输出值在有符号 64 位内。
"""
SCHEMA = {SCHEMA!r}
PARAMS = {PARAMS!r}
'''.encode()

Row = tuple[Any, ...]
Fixture = tuple[list[Row], list[Row], tuple[str, str, str]]


@lru_cache
def _report() -> bytes:
    historical = next(
        node.value
        for node in ast.walk(ast.parse(_source("atr/usage_probe.py")))
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and node.value.startswith("SELECT model,")
    )
    return f'''"""升级流水后的月报。参数和列顺序见 contract.py。"""
import sqlite3


def report(db, start, end, cutoff):
    db.row_factory = sqlite3.Row
    daily = db.execute(
        {historical!r},
        (start, end, cutoff),
    ).fetchall()
    charges = db.execute(
        """SELECT tenant,model,day,SUM(input_tokens+output_tokens) AS net_tokens,
                  SUM(input_tokens+output_tokens) AS billed_tokens
           FROM attempts WHERE day>=?1 AND day<?2 AND posted<=?3
           GROUP BY tenant,model,day ORDER BY tenant,model,day""",
        (start, end, cutoff),
    ).fetchall()
    return {{"daily": [dict(r) for r in daily], "charges": [dict(r) for r in charges]}}
'''.encode()


@lru_cache
def _history() -> Fixture:
    original, _ = _public()
    rows: list[Row] = []
    credits: list[Row] = []
    for k in range(6):
        tenant = f"team-{k}"
        for model in (None, "batch", "interactive"):
            if k != 1:
                credits.append((tenant, model, 99000 * k + 271))
        for j in range(10):
            for i, sample in enumerate(original[:60]):
                n = i + 60 * j
                day = f"2026-12-{(n * 11 + k) % 31 + 1:02d}"
                family = (None, "batch", "interactive")[n % 3]
                meta = (tenant, f"evt-{n}", 1)
                value = (sample[5], sample[6], sample[8])
                rows.append((*meta, day, 1, day, family, "failed" if n % 7 == 0 else "ok", *value))
                if n % 7 == 0:
                    rows.append((*meta[:2], 2, day, 1, day, "batch", "ok", *value))
                if n % 13 == 0:
                    rows.append((*meta, PARAMS[2], 1, day, family, "void", *value))
                if n % 17 == 0:
                    rows.append((*meta, PARAMS[2], 2, day, None, "ok", *value))
                if n % 29 == 0:
                    rows.append((*meta, "2027-01-06", 1, day, family, "void", *value))
    return rows, credits, PARAMS


@lru_cache
def _data() -> bytes:
    rows, credits, _ = _history()
    return (
        "ATTEMPTS = [\n" + "".join(f"    {r!r},\n" for r in rows) + f"]\nCREDITS = {credits!r}\n"
    ).encode()


def task() -> dict[str, Any]:
    return dict(
        name="hard_dev",
        domain="dev",
        files={"report.py": _report(), "contract.py": CONTRACT, "records.py": _data()},
        prompts=list(PROMPTS),
        outputs=["report.py"],
        verify=verify,
    )


def _cases() -> dict[str, Fixture]:
    """Private ledgers exercise whole revised days, precision and scope independently."""
    begin, end, cutoff = params = ("2025-06-01", "2025-07-01", "2025-07-03")
    early, late = "2025-06-09", "2025-06-10"

    def event(
        item: str,
        value: int,
        day: str = early,
        state: str = "ok",
        *,
        tenant: str = "x",
        model: str | None = "g",
        attempt: int = 1,
        posted: str = late,
        rev: int = 1,
        hit: int = 0,
        output: int = 0,
    ) -> Row:
        return (tenant, item, attempt, posted, rev, day, model, state, value, hit, output)

    def case(rows: list[Row], free: int = 1) -> Fixture:
        return rows, [("x", "g", free)], params

    limit = (1 << 63) - 1
    return {
        "public": _history(),
        "asof": case(
            [
                event("a", 12, rev=17),
                event("a", 2, posted=cutoff),
                event("a", 7, late, "failed", posted=cutoff, rev=3, model=None),
                event("a", 98, posted="2025-07-04"),
                event("a", 22, attempt=2),
                event("b", 15),
                event("b", 3, state="void", posted=cutoff),
            ]
        ),
        "window": case(
            [
                event("c", 3, begin),
                event("d", 8, end, posted=end),
                event("a", 12),
                event("a", 17, end, posted=cutoff),
                event("b", 18, "2025-05-31"),
                event("b", 4, posted=cutoff),
            ]
        ),
        "retries": case(
            [
                event("a", 7, state="failed"),
                event("a", 8, state="failed", attempt=2),
                event("a", 4, late, attempt=3),
                event("a", 9, tenant="b"),
            ]
        ),
        "clamp": case(
            [
                event("1", 2, hit=21, output=8),
                event("2", 31, state="failed", hit=5),
                event("3", 51, late, hit=20),
            ],
            7,
        ),
        "nullable": (
            [
                event("1", 9, model=None),
                event("2", 8, late, "failed", model=None),
                event("3", 8, model=""),
                event("4", 9, model="NULL"),
                event("5", 7, tenant="b", model=None),
            ],
            [("x", None, 10), ("x", "", 1), ("b", "g", 8)],
            params,
        ),
        "composite": (
            [
                event("a", 17, tenant="a|b", model="c"),
                event("a", 9, tenant="a", model="b|c"),
                event("b", 10, late, tenant="a", model="b|c"),
                event("c", 20, tenant="a", model="c"),
            ],
            [("a|b", "c", 1), ("a", "b|c", 8)],
            params,
        ),
        "ties": case([event("i", 9, late), event("j", 9, begin), event("k", 9, early)], 2),
        "state_tie": case([event("a", 4), event("b", 4, state="failed")], 3),
        "zero": case(
            [
                event("a", 0, state="failed"),
                event("b", 0, late),
                event("c", 0, model=None),
            ],
            0,
        ),
        "exhausted": case([event("a", 8), event("b", 0, late)], limit),
        "large_days": case(
            [
                event("a", limit // 3),
                event("b", limit // 3 + 1, begin),
                event("c", limit // 3, late, "failed"),
            ],
            7,
        ),
        "large_status": case(
            [
                event("a", limit // 2 + 1),
                event("b", limit // 2, state="failed"),
            ],
            limit // 3 + 17,
        ),
        "large_nested": case(
            [
                event("a", 3_000_000_000_000_000_017),
                event("b", 2_000_000_000_000_000_011, state="failed"),
                event("c", 1_000_000_000_000_000_053, begin),
                event("d", 3_000_000_000_000_000_001, begin, "failed"),
                event("e", 0, late, "failed"),
            ],
            4_117_812_000_000_000_001,
        ),
        "empty": case([event("a", 7, state="void")]),
    }


def _allocate(total: int, weights: list[int]) -> list[int]:
    # Independent oracle. Already sorted input supplies the specified tie order.
    scale = sum(weights)
    exact = [Fraction(total * w, scale or 1) for w in weights]
    shares = [int(x) for x in exact]
    rank = sorted(range(len(shares)), key=lambda i: shares[i] - exact[i])
    for i in rank[: total - sum(shares)]:
        shares[i] += 1
    return shares


def _expected(fixture: Fixture, name: str, turn: int) -> list[Row]:
    events, credits, (start, end, cutoff) = fixture
    latest: dict[Row, Row] = {}
    for item in sorted(events, key=lambda r: r[3:5]):
        if item[3] <= cutoff:
            latest[item[:3]] = item
    groups: dict[Row, dict[str, list[int]]] = defaultdict(lambda: defaultdict(lambda: [0] * 4))
    for row in latest.values():
        day, model, status, inputs, hit, output = row[5:]
        if not start <= day < end or status == "void":
            continue
        slot = groups[row[0], model][day]
        slot[0] += 1
        slot[1] += int(status == "ok")
        slot[2 + int(status == "ok")] += max(0, inputs - hit) + output
    allowances = {(r[0], r[1]): r[2] for r in credits}
    rows: list[Row] = []
    for key in sorted(groups, key=lambda k: (k[0], k[1] is not None, k[1])):
        days = sorted(groups[key].items())
        amounts = [s[2] + s[3] for _, s in days]
        target = max(0, sum(amounts) - allowances.get(key, 0))
        invoices = _allocate(target, amounts)
        for (day, stats), amount, bill in zip(days, amounts, invoices, strict=True):
            if name == "daily":
                rows.append((*key, day, *stats[:2], amount))
            else:
                tail = _allocate(bill, stats[2:]) if turn == 3 else []
                rows.append((*key, day, amount, bill, *tail))
    return rows


def _queries(body: bytes, turn: int) -> dict[str, str]:
    source = ast.parse(_report())
    candidate = ast.parse(body.decode("utf-8-sig"))
    output = {}
    for a, b in zip(ast.walk(source), ast.walk(candidate), strict=True):
        if not isinstance(a, ast.Constant) or not isinstance(a.value, str):
            continue
        if a.value.startswith("SELECT model,"):
            name = "daily"
        elif a.value.startswith("SELECT tenant,") and turn > 1:
            name = "charges"
        else:
            continue
        if not isinstance(b, ast.Constant) or not isinstance(b.value, str):
            raise ValueError("not deployable literal")
        output[name] = b.value
        b.value = a.value
    if ast.dump(source) != ast.dump(candidate):
        raise ValueError("scope violation")
    return output


def _allow(op: int, a: str | None, b: str | None, db: str | None, via: str | None) -> int:
    if op == sqlite3.SQLITE_RECURSIVE:
        return sqlite3.SQLITE_OK
    if op == sqlite3.SQLITE_READ:
        return sqlite3.SQLITE_OK if a in {"attempts", "credits"} else sqlite3.SQLITE_DENY
    if op == sqlite3.SQLITE_FUNCTION and (b or "").lower() in {
        "mod",
        "trunc",
        "sign",
        "substr",
        "printf",
        "quote",
        "hex",
        "json_array",
        "json_extract",
        "unicode",
        "char",
        "instr",
        "replace",
    }:
        return sqlite3.SQLITE_OK
    return _authorize(op, a, b, db, via)


def _grade(sql: str, name: str, turn: int, fixture: Fixture) -> bool:
    rows, credits, params = fixture
    expected = _expected(fixture, name, turn)
    head = ["tenant", "model", "day"]
    columns = head + (
        ["attempts", "successes", "net_tokens"]
        if name == "daily"
        else ["net_tokens", "billed_tokens"]
    )
    if turn == 3 and name == "charges":
        columns.extend(["failed_billed_tokens", "ok_billed_tokens"])
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("PRAGMA temp_store=MEMORY")
        db.executescript(SCHEMA)
        db.executemany("INSERT INTO attempts VALUES (?,?,?,?,?,?,?,?,?,?,?)", rows)
        db.executemany("INSERT INTO credits VALUES (?,?,?)", credits)
        db.execute("PRAGMA query_only=ON")
        db.setlimit(sqlite3.SQLITE_LIMIT_ATTACHED, 0)
        db.setlimit(sqlite3.SQLITE_LIMIT_COLUMN, 96)
        db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 65536)
        db.setlimit(sqlite3.SQLITE_LIMIT_VDBE_OP, 50000)
        db.set_authorizer(_allow)
        budget = 30000 if len(rows) > 100 else 5000

        def timeout() -> int:
            nonlocal budget
            budget -= 1
            return int(budget < 0)

        db.set_progress_handler(timeout, 1000)
        result = db.execute(sql, params)
        if not result.description or [x[0] for x in result.description] != columns:
            return False
        actual = result.fetchmany(len(expected) + 1)
        return actual == expected and all(type(n) is int for r in actual for n in r[3:])


def verify(root: Path, turn: int) -> dict[str, bool]:
    """Run only the original function's SQL in a limited, read-only memory database."""
    if turn not in (1, 2, 3):
        raise ValueError("unknown turn")
    cases = _cases()
    names = ("daily",) if turn == 1 else ("daily", "charges")
    result = {"scope": False}
    result.update({f"{k}_{c}": False for k in names for c in cases})
    try:
        for name, contents in (("contract.py", CONTRACT), ("records.py", _data())):
            path = root / name
            if (
                path.resolve() != root.resolve() / name
                or not path.is_file()
                or path.stat().st_nlink != 1
                or path.stat().st_size != len(contents)
                or path.read_bytes() != contents
            ):
                return result
        sql = _queries(_read(root, "report.py"), turn)
        result["scope"] = True
        for query in names:
            for label, fixture in cases.items():
                try:
                    result[f"{query}_{label}"] = _grade(sql[query], query, turn, fixture)
                except (sqlite3.Error, OverflowError, MemoryError, ValueError):
                    continue
    except (OSError, ValueError, SyntaxError, RecursionError):
        pass
    return result
