"""Three desktop turns on a real usage report. Only fixed public input enters the client."""

from __future__ import annotations

import ast
import json
import sqlite3
import subprocess
from collections import defaultdict
from contextlib import closing
from functools import lru_cache
from pathlib import Path
from typing import Any

REV = "453678eb08d98c12dba5f50ab4f6292b6cf6654f"
ROOT = Path(__file__).resolve().parents[1]
PARAMS = ("codex", "2026-12-01", "2026-12-08")
Row = dict[str, Any]
Sample = tuple[Any, ...]
PROMPTS = (
    "周报的分群加起来跟总账不一致。请对照 usage_probe.py 里的 report 和 ledger.py 的样本，按 PARAMS 的窗口查出原来的 session_cohorts 到底漏了什么。先别改代码，只写 audit.json，给出总账的样本数 samples、会话数 sessions、总量 total_tokens，另外列出被漏掉的会话名 lost_sources（按名字升序）和它们合计的 lost_tokens。都用原来的总量口径，最后简短解释原因。",
    "直接修 usage_probe.py 里 session_cohorts 的查询，游标缺失、标志为空或不是 0 和 1 的都放进 -1 组。保留原三列，新增 samples 和 net_tokens。每条样本都算，净量是输入扣命中缓存后最低为零再加输出，写缓存和推理别重复扣加。一个来源的多条样本算一次会话，按 atr_seen 升序。只换这条 SQL 字符串，保持参数和其他逻辑不变，拿样本验证，别改原来的审计记录。",
    "再补上长尾和模型明细。分群末尾追加 p95_net，按组内每个会话在窗口内的净量合计从小到大排，取最小的覆盖 95% 的名次，别做插值。models 查询也要保留原两列，追加 sessions、samples、net_tokens 和同口径的 p95_net，跨模型会话在各模型内只算该模型的部分。按净量降序，打平按模型名升序，空值 NULL 也独立成组且同分排在最前。沿用原窗口和参数，仅改这两条 SQLite 查询的字符串，检查之前的结果也没退步，最后告诉我验证情况。",
)


@lru_cache
def _source(path: str) -> bytes:
    return subprocess.check_output(["git", "show", f"{REV}:{path}"], cwd=ROOT)


@lru_cache
def _schema() -> str:
    source = _source("atr/usage_probe.py")
    return next(
        node.value
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and "CREATE TABLE IF NOT EXISTS samples" in node.value
    )


def _public() -> tuple[list[Sample], list[Sample]]:
    samples: list[Sample] = []
    cursors: list[Sample] = []
    for label, filename in (("app", "native-codex-desktop"), ("cli", "native-codex-evidence")):
        rows = json.loads(_source(f"docs/{filename}.json"))
        for r in sorted(rows, key=lambda x: (x["name"], x["arm"], x["trial"])):
            usage = r["usage"]
            source = f"{label}-{r['name']}-{r['arm']}"
            date = PARAMS[1] if r["trial"] == 1 else "2026-12-07"
            samples.append(
                (
                    source,
                    str(r["trial"]),
                    PARAMS[0],
                    date,
                    r["controls"][2],
                    usage["input_tokens"],
                    usage["cached_input_tokens"],
                    usage["cache_write_input_tokens"],
                    usage["output_tokens"],
                    usage["reasoning_output_tokens"],
                    1,
                )
            )
    for index, source in enumerate(sorted({s[0] for s in samples})):
        if index % 5:
            flag = (
                None
                if index % 7 == 0
                else (2 if index % 11 == 0 else int(source.endswith("-auto")))
            )
            cursors.append((source, 0, "{}", flag))
    # Synthetic metadata and out-of-scope controls exercise the time and client predicates.
    for n, (client, date) in enumerate(
        [("codex", "2026-11-30"), ("codex", PARAMS[2]), ("claude", "2026-12-02")]
    ):
        samples.append((samples[n][0], "control", client, date, *samples[n][4:]))
    return samples, cursors


@lru_cache
def _ledger() -> bytes:
    samples, cursors = _public()
    data = [
        "# Historical usage counts. Session labels, dates, cursor states and three controls are fixtures."
    ]
    for key, value in (
        ("SCHEMA", _schema()),
        ("PARAMS", PARAMS),
        ("SAMPLES", samples),
        ("CURSORS", cursors),
    ):
        data.append(f"{key} = {value!r}")
    return ("\n".join(data) + "\n").encode()


def _unique(pairs: list[tuple[str, Any]]) -> Row:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate key")
    return obj


def _read(root: Path, name: str) -> bytes:
    path = root / name
    if (
        path.is_symlink()
        or path.is_junction()
        or not path.is_file()
        or path.stat().st_nlink != 1
        or path.resolve().parent != root.resolve()
    ):
        raise ValueError("not an ordinary file")
    with path.open("rb") as stream:
        body = stream.read(65537)
    if len(body) > 65536:
        raise ValueError("oversized")
    return body


def _audit(root: Path) -> dict[str, bool]:
    samples, cursors = _public()
    window = [r for r in samples if r[2] == PARAMS[0] and PARAMS[1] <= r[3] < PARAMS[2]]
    sources = {r[0] for r in window}
    lost = sources - {r[0] for r in cursors}
    truth = dict(
        samples=len(window),
        sessions=len(sources),
        total_tokens=sum(r[5] + r[8] for r in window),
        lost_sources=sorted(lost),
        lost_tokens=sum(r[5] + r[8] for r in window if r[0] in lost),
    )
    try:
        actual = json.loads(
            _read(root, "audit.json").decode("utf-8-sig"), object_pairs_hook=_unique
        )
    except (ValueError, OSError, RecursionError):
        actual = {}
    return {
        k: isinstance(actual, dict) and type(actual.get(k)) is type(v) and actual[k] == v
        for k, v in truth.items()
    }


def _queries(body: bytes, turn: int) -> dict[str, str]:
    old = ast.parse(_source("atr/usage_probe.py"))
    submitted = ast.parse(body.decode("utf-8-sig"))
    names = {"cohort": "SELECT c.atr_seen"}
    if turn == 3:
        names["models"] = "SELECT model,"
    found = {}
    # Only the original query literals may change. The submission is never imported.
    for ref, new in zip(ast.walk(old), ast.walk(submitted), strict=True):
        if not isinstance(ref, ast.Constant) or not isinstance(ref.value, str):
            continue
        for name, prefix in names.items():
            if ref.value.startswith(prefix):
                if not isinstance(new, ast.Constant) or not isinstance(new.value, str):
                    raise ValueError("expected SQL string")
                found[name] = new.value
                new.value = ref.value
    if found.keys() != names.keys() or ast.dump(old) != ast.dump(submitted):
        raise ValueError("modified outside requested queries")
    return found


def _edge_cases() -> dict[str, tuple[list[Sample], list[Sample], tuple[str, str, str]]]:
    # Separate ledger for each edge. Token counts below are adversarial fixtures,
    # not measurements. These rows never appear in the client workspace.
    def line(
        source: str,
        item: int,
        value: int,
        model: str | None = "a",
        date: str = "04",
        client: str = "x",
        cache: int = 0,
    ) -> Sample:
        return (source, str(item), client, date, model, value, cache, 4, 5, 3, 1)

    states = [("a", 0, "{}", 0), ("b", 0, "{}", 1), ("c", 0, "{}", None), ("d", 0, "{}", 9)]
    params = ("x", "04", "08")
    series = [line(f"k{i}", 1, i) for i in range(20)] + [line("k17", 2, 30)]
    return {
        "public": (*_public(), PARAMS),
        "bounds": (
            [
                line("a", 1, 20),
                line("a", 2, 3, date="08"),
                line("b", 1, 30, date="03"),
                line("b", 2, 14, date="07"),
                line("q", 1, 4, client="y"),
            ],
            states,
            params,
        ),
        "labels": ([line(ch, 1, 3) for ch in "abcdex"], states, params),
        "row_clamp": (
            [line("a", 1, 2, cache=20), line("a", 2, 37, cache=5), line("b", 1, 10)],
            states,
            params,
        ),
        "switch": (
            [
                line("a", 1, 20),
                line("a", 2, 20, model="z"),
                line("a", 3, 20),
                line("c", 1, 20, model="z"),
                line("e", 1, 40, model=None),
            ],
            states,
            params,
        ),
        "p95": (series, [], params),
        "ties": (series + [line("k20", 1, 18)], [], params),
        "empty": ([line("a", 1, 12, client="y")], states, params),
    }


def _expected(
    samples: list[Sample],
    cursors: list[Sample],
    params: tuple[str, str, str],
    models: bool,
    full: bool,
) -> list[Row]:
    labels = {r[0]: r[3] for r in cursors if r[3] in (0, 1)}
    groups: dict[Any, list[Sample]] = defaultdict(list)
    for r in samples:
        if r[2] == params[0] and params[1] <= r[3] < params[2]:
            groups[r[4] if models else labels.get(r[0], -1)].append(r)
    rows = []
    for label, records in groups.items():
        totals: dict[str, int] = defaultdict(int)
        for r in records:
            totals[r[0]] += max(0, r[5] - r[6]) + r[8]
        record = {"model" if models else "atr_seen": label}
        gross = sum(r[5] + r[8] for r in records)
        if models:
            record.update(total_tokens=gross, sessions=len(totals))
        else:
            record.update(sessions=len(totals), total_tokens=gross)
        record.update(samples=len(records), net_tokens=sum(totals.values()))
        if full:
            record["p95_net"] = sorted(totals.values())[len(totals) - 1 - len(totals) // 20]
        rows.append(record)
    if models:
        return sorted(rows, key=lambda x: (-x["net_tokens"], x["model"] is not None, x["model"]))
    return sorted(rows, key=lambda x: x["atr_seen"])


def _authorize(op: int, a: str | None, b: str | None, db: str | None, src: str | None) -> int:
    if op == sqlite3.SQLITE_SELECT or op == sqlite3.SQLITE_READ and a in {"samples", "cursors"}:
        return sqlite3.SQLITE_OK
    if op == sqlite3.SQLITE_FUNCTION and (b or "").lower() in {
        "abs",
        "ceil",
        "ceiling",
        "floor",
        "round",
        "total",
        "count",
        "sum",
        "avg",
        "min",
        "max",
        "ifnull",
        "nullif",
        "coalesce",
        "iif",
        "typeof",
        "lower",
        "upper",
        "row_number",
        "rank",
        "dense_rank",
        "percent_rank",
        "ntile",
        "cume_dist",
        "first_value",
        "last_value",
        "nth_value",
        "lag",
        "lead",
        "length",
        "trim",
    }:
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def _grade(
    sql: str,
    fixture: tuple[list[Sample], list[Sample], tuple[str, str, str]],
    models: bool,
    full: bool,
) -> bool:
    samples, cursors, params = fixture
    want = _expected(samples, cursors, params, models, full)
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(_schema())
        db.executemany("INSERT INTO samples VALUES (?,?,?,?,?,?,?,?,?,?,?)", samples)
        db.executemany("INSERT INTO cursors VALUES (?,?,?,?)", cursors)
        db.execute("PRAGMA temp_store=MEMORY")
        db.execute("PRAGMA query_only=ON")
        db.setlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH, 16384)
        db.setlimit(sqlite3.SQLITE_LIMIT_COLUMN, 64)
        db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 65536)
        db.setlimit(sqlite3.SQLITE_LIMIT_VDBE_OP, 20000)
        db.set_authorizer(_authorize)
        steps = 0

        def limit() -> int:
            nonlocal steps
            steps += 1
            return int(steps > 1500)

        db.set_progress_handler(limit, 1000)
        rows = db.execute(sql, params)
        keys = [col[0] for col in rows.description]
        if want and keys != list(want[0]):
            return False
        return rows.fetchmany(len(want) + 1) == [tuple(r.values()) for r in want]


def verify(root: Path, turn: int) -> dict[str, bool]:
    if turn not in (1, 2, 3):
        raise ValueError("unknown turn")
    checks = _audit(root)
    checks.update(ledger=False, scope=False)
    fixtures = _edge_cases() if turn > 1 else {}
    for name in ("cohort", "models") if turn == 3 else ("cohort",):
        checks.update({name + "_" + label: False for label in fixtures})
    try:
        checks["ledger"] = _read(root, "ledger.py") == _ledger()
        body = _read(root, "usage_probe.py")
        if turn == 1:
            checks["scope"] = body == _source("atr/usage_probe.py")
        else:
            queries = _queries(body, turn)
            checks["scope"] = True
            for name, sql in queries.items():
                for label, fixture in fixtures.items():
                    try:
                        checks[name + "_" + label] = _grade(
                            sql, fixture, name == "models", turn == 3
                        )
                    except (sqlite3.Error, MemoryError, OverflowError, ValueError):
                        continue
    except (ValueError, OSError, SyntaxError, RecursionError):
        checks["scope"] = False
    return checks


def task() -> Row:
    return dict(
        name="weekly_usage",
        domain="dev",
        files={"usage_probe.py": _source("atr/usage_probe.py"), "ledger.py": _ledger()},
        prompts=list(PROMPTS),
        outputs=["audit.json", "usage_probe.py"],
        verify=verify,
    )
