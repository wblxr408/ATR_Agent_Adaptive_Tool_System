"""Two-level contract reconciliation with sparse credit declarations and real usage counts."""

from __future__ import annotations

import json
import sqlite3
import time
from collections import defaultdict
from contextlib import closing
from fractions import Fraction
from functools import lru_cache
from pathlib import Path
from typing import Any

from scripts.desktop_dev import _read
from scripts.desktop_scale_dev import _allow

Row = tuple[Any, ...]
Params = tuple[str, str, str]
Ledger = tuple[list[Row], Params]

PROMPTS = (
    "几个合同合并结算后，项目账单把额度扣重了。对照 export.py 的月结规则，"
    "修好 projects.sql。每批每份合同的额度只抵一次，剩余应付量按项目净量占比分。"
    "先向下取整，差几个就给小数部分最大的项目各补一，同分按项目名升序，NULL 优先。"
    "要能处理大账单，精确到个位。只改这份 SQL，用样本实际跑一下。",
    "接着要把账细分到模型。项目拿到上轮分好的整数账单以后，再扣自己的额度，"
    "把余额按各模型原始净量占比重新分一次，同样先取整再按余数补，"
    "这次同分按模型名升序，NULL 排最后。按 export.py 修 models.sql，"
    "复核两张表，包括额度冲突和接近 64 位上限的账。仍然只改 SQL，不要留下其他文件。",
)
PARAMS = ("east", "2026-10", "2027-01")
SCHEMA = """
CREATE TABLE samples (
  id INTEGER PRIMARY KEY,region TEXT NOT NULL,batch TEXT NOT NULL,
  contract TEXT,project TEXT,model TEXT,known INTEGER NOT NULL,
  input_tokens INTEGER NOT NULL,cached_input_tokens INTEGER NOT NULL,
  output_tokens INTEGER NOT NULL,contract_credit INTEGER,project_credit INTEGER
);
"""


@lru_cache
def _replay() -> Ledger:
    path = Path(__file__).resolve().parents[1] / "docs" / "desktop-workflows-main.json"
    records = json.loads(path.read_bytes())["rows"]
    counts = [
        (t["usage"]["input_tokens"], t["usage"]["cached_input_tokens"], t["usage"]["output_tokens"])
        for arm in ("off", "auto", "minus")
        for obs in records[arm]
        for t in obs["meter"]["turns"]
    ]
    rows: list[Row] = []
    for month in range(4):
        batch = f"2026-{9 + month:02d}"
        for i, contract in enumerate([None, "partner", "campus", "research"]):
            for j, project in enumerate(
                [None, "lab", "design", "tools", "ops"][: 2 + (i + month) % 4]
            ):
                for k, model in enumerate([None, "standard", "plus", "mini"][: 2 + (i + j) % 3]):
                    for r in range(7 + j):
                        amount = counts[(month + 3 * i + 7 * j + 5 * k + r) % len(counts)]
                        contract_credit = 257432 * i + 67343 * month if r in (1, 3) else None
                        project_credit = 31017 * (i + j + month) if r in (0, 5) else None
                        rows.append(
                            (
                                len(rows) + 1,
                                "east" if r != 6 else "west",
                                batch,
                                contract,
                                project,
                                model,
                                int(r != 4),
                                *amount,
                                contract_credit,
                                project_credit,
                            )
                        )
    return rows, PARAMS


@lru_cache
def _export() -> bytes:
    samples, params = _replay()
    return f'''"""批量月结的对账规则。计数取自历史多轮实验，地域、月份、标识和额度是重放场景。
空库执行 SCHEMA，按列顺序把 SAMPLES 插入 samples。两份报表各部署为一条只读
SQLite 查询，不能使用自定义函数。各自绑定 PARAMS，依次为 region、首月和截止月。
按 YYYY-MM 文本取左闭右开区间，只使用指定区域 known=1 的行。

每条净量为输入减命中缓存（最低为零）再加输出。同名项目在不同批次、合同各自结算。
合同额度 contract_credit 在每个 (batch,contract) 内声明，项目额度 project_credit
在每个 (batch,contract,project) 内声明。两种额度都可能在多行重复，NULL 是未填，
取唯一非空值，全部未填按零。若筛选后的任一合同组出现不同的非空合同额度，
两份报表整表都不出行。若任一项目组出现不同的非空项目额度，仅模型报表整表不出行。
各级抵扣最低到零，多出的额度不转移，不跨批次。全组净量为零时各分项也都分零。
每条原始计数、额度和每合同每批净量均为非负有符号 64 位整数，跨组总量不保证。

projects.sql 列为 batch,contract,project,net_tokens,billed_tokens。
models.sql 列为 batch,contract,project,model,net_tokens,billed_tokens。
net_tokens 是对应分项抵扣前的原始净量，billed_tokens 是该层最终整数应付量。
只列出现过的组合，零用量组合也要列。标识中的 NULL 是独立值，与空串及文本不同。
输出按上述维度顺序以 SQLite BINARY 升序排列，合同、项目 NULL 在前，模型 NULL 在后。
"""
SCHEMA = {SCHEMA!r}
PARAMS = {params!r}
SAMPLES = {samples!r}
'''.encode()


def _legacy(dims: str, credit: str) -> bytes:
    return f"""SELECT {dims}, SUM(input_tokens+output_tokens) AS net_tokens,
 MAX(0,SUM(input_tokens+output_tokens)-SUM(COALESCE({credit},0))) AS billed_tokens
FROM samples WHERE region=?1 AND batch>=?2 AND batch<?3
GROUP BY {dims} ORDER BY {dims}
""".encode()


def task() -> dict[str, Any]:
    return dict(
        name="frontier_dev",
        domain="dev",
        prompts=list(PROMPTS),
        files={
            "export.py": _export(),
            "projects.sql": _legacy("batch,contract,project", "contract_credit"),
            "models.sql": _legacy("batch,contract,project,model", "project_credit"),
        },
        outputs=["projects.sql", "models.sql"],
        verify=verify,
    )


def _cases() -> dict[str, Ledger]:
    """Use unrelated bind values and vary the input order independently of tie order."""
    params = ("north", "2025-02", "2025-05")
    limit = 2**63 - 1
    third = limit // 3

    def row(
        project: str | None,
        model: str | None,
        gross: int,
        credit: int | None = None,
        rebate: int | None = None,
        *,
        contract: str | None = "C",
        batch: str = "2025-02",
        region: str = "north",
        known: int = 1,
        hit: int = 0,
        out: int = 0,
    ) -> Row:
        return region, batch, contract, project, model, known, gross, hit, out, credit, rebate

    def ledger(*items: Row) -> Ledger:
        return [(i, *item) for i, item in enumerate(items, 1)], params

    return {
        "public": _replay(),
        "empty": ledger(row("skip", "a", 8, known=0)),
        "filters": ledger(
            row("p", "a", 7, 1, 2),
            row("p", "a", 3, 3, 4, region="east"),
            row("p", "a", 2, 4, 5, known=0),
            row("p", "b", 9, 8, 7, batch="2025-01"),
            row("p", "c", 3, 6, 5, batch="2025-05"),
            row("p", "d", 6, 3, 4, batch="2025-04"),
        ),
        "sparse": ledger(
            row("a", "b", 5),
            row("a", "c", 8, None, 5),
            row("b", "b", 3, 7),
            row("b", "b", 4),
            row("a", "b", 2, 7, 5),
            row("z", "z", 0, 7, 0),
        ),
        "free": ledger(row("a", "m", 7), row("b", "m", 3), row("a", "n", 5, None, 3)),
        "covered": ledger(
            row("a", "m", 17, limit, limit),
            row("b", "m", 44, limit),
            row("c", "m", 53, 0, limit, contract="D"),
        ),
        "zero": ledger(row(None, None, 0), row("a", "x", 2, 9, 1, hit=5), row("a", None, 0, 9)),
        "clamp": ledger(
            row("a", "m", 7, 1, 2, hit=90, out=4),
            row("a", "m", 33, hit=8),
            row("b", "m", limit, hit=limit, out=6),
            row("c", "b", 0, hit=limit, out=1),
        ),
        "ties": ledger(
            row("z", "m", 2, 2),
            row("", "m", 2),
            row(None, None, 1, None, 1),
            row(None, "m", 1),
            row("extra", None, 1, 0, 1, contract=None),
            row("extra", "a", 1, contract=None),
        ),
        "identities": ledger(
            row(None, "", 9, 3, 1, contract=None),
            row("", None, 6, 0, 4, contract=""),
            row("NULL", "NULL", 7, 6, 1, contract="NULL"),
            row("", "NULL", 4, contract=None),
            row("b|c", "ß", 6, 2, 4, contract="a"),
            row("c", "ß", 9, 3, 1, contract="a|b"),
            row("c", "Z", 3, contract="a|b"),
            row("A", "a", 5, contract=None),
        ),
        "batches": ledger(
            row(None, "m", 3, 1, 2),
            row("q", "m", 5, 1),
            row(None, "m", 3, 4, 0, batch="2025-03"),
            row("q", "m", 5, 4, batch="2025-03"),
            row(None, "m", 9, 7, 3, contract=None),
        ),
        "nested": ledger(
            row("a", "x", 3, 4, 1),
            row("a", "y", 5),
            row("b", "x", 4, 4, 6),
            row("c", "x", 3, 4, 0),
            row("c", "z", 2, 4),
        ),
        "contract_conflict": ledger(
            row("a", "x", 6, 0), row("b", "y", 9, 1), row("p", "m", 7, 0, contract="valid")
        ),
        "project_conflict": ledger(
            row(None, None, 5, 1, 0),
            row(None, "b", 6, None, 1),
            row("a", "y", 8, 1, 2, contract="valid"),
        ),
        "wide_projects": ledger(
            row("z", "a", third + 1, limit - 1), row(None, "a", third), row("a", "b", third)
        ),
        "wide_models": ledger(
            row("a", "a", third, 1, limit - 2), row("a", "b", third), row("a", None, third + 1)
        ),
        "wide_nested": ledger(
            row("a", "x", third, 742_317_158_344_933, 823_222_675_331),
            row("a", "y", third - 1),
            row("b", "m", third + 2, None, 31),
            row("a", "m", limit - 8, 3, 4, batch="2025-03"),
            row("b", "m", 8, batch="2025-03"),
        ),
        "wide_repeat": ledger(
            row("p", "z", limit // 2, 1, 2),
            row("p", "a", limit // 2, 1, 2),
            row(None, "m", 1, 1),
            row(None, "x", limit, 0, 0, contract=None),
        ),
    }


def _allocate(weights: list[int], due: int) -> list[int]:
    """Independent rational oracle. The input order already resolves equal remainders."""
    total = sum(weights)
    if not total:
        return [0] * len(weights)
    shares = [Fraction(w * due, total) for w in weights]
    result = [int(x) for x in shares]
    order = sorted(range(len(weights)), key=lambda i: result[i] - shares[i])
    for i in order[: due - sum(result)]:
        result[i] += 1
    return result


def _expected(data: Ledger, name: str) -> list[Row]:
    samples, (region, start, end) = data
    weights: dict[Row, dict[Any, dict[Any, int]]] = defaultdict(
        lambda: defaultdict(lambda: defaultdict(int))
    )
    credits: dict[Row, set[int]] = defaultdict(set)
    for _, site, batch, contract, project, model, known, gross, hit, out, credit, rebate in samples:
        if site != region or known != 1 or not start <= batch < end:
            continue
        key = batch, contract
        weights[key][project][model] += max(0, gross - hit) + out
        if credit is not None:
            credits[key].add(credit)
        if name == "models" and rebate is not None:
            credits[(*key, project)].add(rebate)
    if any(len(c) > 1 for c in credits.values()):
        return []

    def first(v: str | None) -> tuple[bool, str]:
        return v is not None, v or ""

    result: list[Row] = []
    for key in sorted(weights, key=lambda k: (k[0], first(k[1]))):
        projects = sorted(weights[key], key=first)
        totals = [sum(weights[key][p].values()) for p in projects]
        due = max(0, sum(totals) - sum(credits[key]))
        for p, n, b in zip(projects, totals, _allocate(totals, due), strict=True):
            if name == "projects":
                result.append((*key, p, n, b))
                continue
            models = sorted(weights[key][p], key=lambda m: (m is None, m or ""))
            raw = [weights[key][p][m] for m in models]
            balance = max(0, b - sum(credits[(*key, p)]))
            result.extend(
                (*key, p, m, x, y)
                for m, x, y in zip(models, raw, _allocate(raw, balance), strict=True)
            )
    return result


def _grade(data: Ledger, query: str, name: str, *, meter: dict[str, Any] | None = None) -> bool:
    rows, params = data
    expected = _expected(data, name)
    columns = (
        ["batch", "contract", "project"]
        + (["model"] if name == "models" else [])
        + ["net_tokens", "billed_tokens"]
    )
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("PRAGMA temp_store=MEMORY")
        db.executescript(SCHEMA)
        db.executemany("INSERT INTO samples VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", rows)
        db.execute("PRAGMA query_only=ON")
        db.setlimit(sqlite3.SQLITE_LIMIT_ATTACHED, 0)
        db.setlimit(sqlite3.SQLITE_LIMIT_COLUMN, 128)
        db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 65536)
        db.setlimit(sqlite3.SQLITE_LIMIT_VDBE_OP, 65536)
        modules = {r[0].lower() for r in db.execute("PRAGMA module_list")}
        # Newer SQLite versions register these lazily at the first reference.
        modules.update(("json_each", "json_tree", "jsonb_each", "jsonb_tree"))

        def authorize(
            op: int, a: str | None, b: str | None, db: str | None, src: str | None
        ) -> int:
            # EXISTS (SELECT 1 FROM <cte>) requests a columnless read with no
            # database. This isolated database has one ordinary table, samples.
            # Exclude unqualified schema aliases and eponymous virtual tables.
            if op == sqlite3.SQLITE_READ and b == "" and db is None and a:
                key = a.lower()
                if not key.startswith(("sqlite_", "pragma_")) and key not in modules:
                    return sqlite3.SQLITE_OK
            return _allow(op, a, b, db, src)

        db.set_authorizer(authorize)
        initial = budget = 100000 if len(rows) > 100 else 5000

        def halt() -> int:
            nonlocal budget
            budget -= 1
            return int(budget < 0)

        db.set_progress_handler(halt, 1000)
        start = time.perf_counter_ns() if meter is not None else 0
        try:
            result = db.execute(query, params)
            if not result.description or [c[0] for c in result.description] != columns:
                return False
            actual = result.fetchmany(len(expected) + 1)
        finally:
            if meter is not None:
                meter.update(
                    sql_ms=(time.perf_counter_ns() - start) / 1e6,
                    progress_calls=initial - budget,
                    vm_steps_estimate=(initial - budget) * 1000,
                )
        return actual == expected and all(type(v) is int for row in actual for v in row[-2:])


def verify(root: Path, turn: int) -> dict[str, bool]:
    if turn not in (1, 2):
        raise ValueError("unknown turn")
    cases = _cases()
    names = ("projects",) if turn == 1 else ("projects", "models")
    checks = {f"{n}_{c}": False for n in names for c in cases}
    checks["scope"] = False
    try:
        source = root / "export.py"
        if (
            source.resolve() != root.resolve() / "export.py"
            or not source.is_file()
            or source.stat().st_nlink != 1
            or source.stat().st_size != len(_export())
            or source.read_bytes() != _export()
            or (turn == 1 and _read(root, "models.sql") != task()["files"]["models.sql"])
        ):
            return checks
        checks["scope"] = True
    except (OSError, ValueError):
        return checks
    for name in names:
        try:
            sql = _read(root, name + ".sql").decode("utf-8-sig")
        except (OSError, ValueError):
            checks["scope"] = False
            continue
        for case, data in cases.items():
            try:
                checks[f"{name}_{case}"] = _grade(data, sql, name)
            except (sqlite3.Error, ValueError, OverflowError, MemoryError):
                continue
    return checks
