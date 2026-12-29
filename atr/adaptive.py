"""Native decision and feedback store. Only the trusted host grades deliveries.

Short-lived bindings belong to one project/session. Policies can only select or
suppress existing, independently authorized operations. They never grant access.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from atr.delivery_metrics import diagnostics_valid, noncached

Row = dict[str, Any]
REVISION = "native-2"
LEASE = 8 * 3600
WINDOW = 30 * 86400
DB = "desktop-routing.sqlite3"


def key(*values: Any) -> str:
    value = (
        values[0]
        if len(values) == 1 and isinstance(values[0], str)
        else json.dumps(values, sort_keys=True, separators=(",", ":"), allow_nan=False)
    )
    return hashlib.sha256(value.encode()).hexdigest()


def _project(root: Path) -> str:
    for folder in (root, *root.parents[:6]):
        if (folder / ".git").is_dir():
            return key(os.path.normcase(str(folder)))
    return key(os.path.normcase(str(root)))


def route_key(root: Path, model: str, operation: str, size: int) -> str:
    return key(
        REVISION,
        _project(root),
        model,
        operation,
        -1 if size < 1024 else 0 if size < 16384 else 1 if size < 262144 else 2,
    )


@contextmanager
def connect(home: Path, *, create: bool = True) -> Iterator[sqlite3.Connection]:
    if not home.is_absolute() or home.resolve() != home or home.is_relative_to(Path.cwd()):
        raise ValueError("state must be outside the task workspace")
    path = home / DB
    if not create and not path.is_file():
        raise FileNotFoundError
    if create:
        home.mkdir(parents=True, exist_ok=True)
    for suffix in ("", "-journal", "-wal", "-shm"):
        p = home / (DB + suffix)
        if (
            p.is_symlink()
            or p.is_junction()
            or (p.exists() and (not p.is_file() or p.stat().st_nlink != 1))
        ):
            raise ValueError("invalid control path")
    db = sqlite3.connect(path, timeout=0.25)
    db.row_factory = sqlite3.Row
    try:
        if not db.execute("pragma user_version").fetchone()[0]:
            db.executescript("""
            CREATE TABLE IF NOT EXISTS plans(
              scope TEXT PRIMARY KEY, turn TEXT, touched REAL, plan TEXT);
            CREATE TABLE IF NOT EXISTS runs(
              thread TEXT, turn TEXT, scope TEXT, route TEXT, operation TEXT, started REAL,
              outcome TEXT, expected TEXT, tokens INTEGER DEFAULT 0, attempts INTEGER DEFAULT 0,
              incomplete INTEGER DEFAULT 0, closed INTEGER DEFAULT 0,
              PRIMARY KEY(thread,turn));
            CREATE INDEX IF NOT EXISTS by_scope ON runs(scope,started);
            CREATE INDEX IF NOT EXISTS by_route ON runs(route,started);
            CREATE TABLE IF NOT EXISTS reviews(
              route TEXT, control TEXT, candidate TEXT, at REAL, baseline INTEGER, cost INTEGER,
              usable INTEGER, passed INTEGER, PRIMARY KEY(route,control), UNIQUE(route,candidate));
            CREATE TABLE IF NOT EXISTS circuits(
              route TEXT PRIMARY KEY, until REAL NOT NULL, reason TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS designs(
              profile TEXT, design TEXT, sample TEXT, at REAL,
              PRIMARY KEY(profile,design,sample));
            PRAGMA user_version=1;
            """)
        with db:
            yield db
    finally:
        db.close()


def _maintain(db: sqlite3.Connection, now: float) -> None:
    db.execute("DELETE FROM plans WHERE touched<? OR touched>?", (now - LEASE, now))
    db.execute("DELETE FROM circuits WHERE until<=?", (now,))
    for table, col, cap in (
        ("plans", "touched", 128),
        ("runs", "started", 6000),
        ("reviews", "at", 2000),
        ("designs", "at", 512),
    ):
        db.execute(f"DELETE FROM {table} WHERE {col}<?", (now - WINDOW,))
        db.execute(
            f"DELETE FROM {table} WHERE rowid IN (SELECT rowid FROM {table} ORDER BY {col} DESC LIMIT -1 OFFSET ?)",
            (cap,),
        )


def policy(db: sqlite3.Connection, route: str, now: float) -> Row:
    cooldown = db.execute(
        "SELECT reason FROM circuits WHERE route=? AND until>?", (route, now)
    ).fetchone()
    if cooldown:
        return dict(state="direct", reason=cooldown[0])
    rows = db.execute(
        "SELECT * FROM reviews WHERE route=? AND at BETWEEN ? AND ? ORDER BY at DESC,rowid DESC LIMIT 8",
        (route, now - WINDOW, now),
    ).fetchall()
    if not rows:
        return dict(state="candidate", reason="no_verified_pair")
    native = sum(x["usable"] for x in rows)
    assisted = sum(x["passed"] for x in rows)
    direct_cost = sum(x["baseline"] for x in rows)
    auto_cost = sum(x["cost"] for x in rows)
    history = dict(
        direct_success=native / len(rows),
        atr_success=assisted / len(rows),
        direct_tokens=direct_cost / native if native else None,
        atr_tokens=auto_cost / assisted if assisted else None,
    )
    if not rows[0]["passed"] or any(r["usable"] and not r["passed"] for r in rows):
        return dict(state="direct", reason="delivery_regression", history=history)
    if not native:
        return dict(state="candidate", reason="no_native_success", history=history)
    from atr.local_routing import _has_benefit

    if not _has_benefit(history):
        return dict(state="direct", reason="noncached_cost", history=history)
    return dict(
        state="approved" if len(rows) >= 2 else "canary", reason="matched_delivery", history=history
    )


def _trip(db: sqlite3.Connection, route: str, now: float, reason: str) -> None:
    db.execute("INSERT OR REPLACE INTO circuits VALUES (?,?,?)", (route, now + 1800, reason))


def _identity(event: Row) -> tuple[str, str, str]:
    session, turn = event.get("session_id"), event.get("turn_id")
    if (
        not all(isinstance(v, str) and 0 < len(v) <= 180 for v in (session, turn))
        or Path(event["cwd"]) != Path.cwd()
    ):
        raise ValueError("unbound turn")
    return (
        key(session),
        key(turn),
        key(
            REVISION,
            os.path.normcase(str(Path.cwd())),
            session,
            event.get("agent_id"),
        ),
    )


def feedback(home: Path, event: Row) -> None:
    """No assistant text stored. Even an exact JSON match proves adoption, not task quality."""
    name = event["hook_event_name"]
    thread, turn, scope = _identity(
        {**event, "agent_id": None} if name == "SubagentStart" else event
    )
    with connect(home, create=False) as db:
        db.execute("BEGIN IMMEDIATE")
        if name == "Interrupt":
            db.execute("DELETE FROM plans WHERE scope=? AND turn=?", (scope, turn))
        row = db.execute(
            "SELECT * FROM runs WHERE thread=? AND turn=? AND closed=0", (thread, turn)
        ).fetchone()
        if not row or row["scope"] != scope or not 0 <= time.time() - row["started"] <= LEASE:
            return
        if name == "PostModelRequest":
            try:
                usage = noncached(event.get("token_usage", {}))
                if usage <= 0 or event.get("status") != "completed" or usage > 10**9:
                    raise ValueError
            except ValueError:
                db.execute("UPDATE runs SET incomplete=1 WHERE thread=? AND turn=?", (thread, turn))
            else:
                db.execute(
                    "UPDATE runs SET attempts=attempts+1,tokens=tokens+? WHERE thread=? AND turn=?",
                    (usage, thread, turn),
                )
        elif name == "SubagentStart":
            # The standalone hook has no proof of a complete child bill. Only desktop_meter does.
            db.execute("UPDATE runs SET incomplete=1 WHERE thread=? AND turn=?", (thread, turn))
        elif name in ("Stop", "Interrupt"):
            outcome = "ungraded"
            if name == "Interrupt":
                outcome = "interrupted"
            elif row["expected"]:
                try:
                    message = event.get("last_assistant_message")
                    if (
                        isinstance(message, str)
                        and len(message) <= 8192
                        and key(json.loads(message)) == row["expected"]
                    ):
                        outcome = "adopted"
                except (ValueError, RecursionError):
                    pass
            db.execute(
                "UPDATE runs SET closed=1,outcome=?,incomplete=MAX(incomplete,attempts=0 OR ?='interrupted') WHERE thread=? AND turn=?",
                (outcome, outcome, thread, turn),
            )
            if outcome == "adopted":
                _cost_guard(db, row["route"], time.time())


def _cost_guard(db: sqlite3.Connection, route: str, now: float) -> None:
    """A cost alarm can pause, never promote. Missing and delegated turns are ineligible."""
    choice = policy(db, route, now)
    if choice["state"] not in ("approved", "canary"):
        return
    recent = db.execute(
        "SELECT tokens,thread FROM runs WHERE route=? AND outcome='adopted' AND NOT incomplete "
        "AND attempts>0 AND closed AND started>=? AND NOT EXISTS "
        "(SELECT 1 FROM reviews WHERE candidate=runs.thread OR control=runs.thread) "
        "ORDER BY started DESC LIMIT 2",
        (route, now - LEASE),
    ).fetchall()
    if len({r["thread"] for r in recent}) == 2 and all(
        r["tokens"] > choice["history"]["direct_tokens"] for r in recent
    ):
        _trip(db, route, now, "observed_overrun")


def _correction(db: sqlite3.Connection, scope: str, turn: str, now: float) -> None:
    row = db.execute(
        "SELECT rowid,* FROM runs WHERE scope=? AND turn<>? AND started>? ORDER BY started DESC LIMIT 1",
        (scope, turn, now - LEASE),
    ).fetchone()
    if not row or row["outcome"] not in ("offered", "ungraded", "adopted"):
        return
    db.execute("UPDATE runs SET closed=1,outcome='corrected' WHERE rowid=?", (row["rowid"],))
    failures = db.execute(
        "SELECT COUNT(*) FROM runs WHERE route=? AND started>? AND outcome='corrected'",
        (row["route"], now - LEASE),
    ).fetchone()[0]
    if failures >= 2:
        _trip(db, row["route"], now, "user_corrections")


def _operation(text: str, files: dict[str, bytes], kind: str = "") -> str:
    if kind == "python" or all(n.endswith((".py", ".pyi")) for n in files):
        if len(files) > 1 and re.search("影响|牵连|impact", text, re.I):
            return "python.impact"
        return "sql" if re.search("sql|数据库|查询", text, re.I) else "python"
    if all(n.endswith((".csv", ".tsv")) for n in files):
        if re.search(r"删一|逐[一个](?:删除|剔除)|leave.one", text, re.I):
            return "panel.loo"
        if re.search(r"maxT|显著性(?:水平|阈值)|符号翻转", text, re.I):
            return "panel.maxT"
        return "panel.sum" if re.search(r"降幅|saving|reduction", text, re.I) else "stats"
    return "trace"


def submit(home: Path, event: Row, enabled: bool) -> tuple[Row, bool]:
    """Second return value vetoes even a generic tool hint after an explicit decline."""
    from atr import continuation as follow
    from atr import prompt_hook as hook

    text = event.get("prompt")
    if (
        not isinstance(text, str)
        or not text
        or len(text) > 16000
        or event.get("permission_mode") == "plan"
    ):
        enabled = False
        text = ""
    try:
        thread, turn, scope = _identity(event)
    except (KeyError, TypeError, ValueError):
        return (hook.automatic(event) if enabled else {}), not enabled
    if not enabled or event.get("agent_id") or hook._WAIT.search(text) or hook._unsafe(text):
        if (home / DB).is_file():
            with connect(home, create=False) as db:
                db.execute("DELETE FROM plans WHERE scope=?", (scope,))
        return {}, True
    named = bool(hook._FILE.search(text) or hook._repo_symbol(text))
    resume = not named and bool(follow.reference(text))
    now = time.time()
    correction = re.fullmatch(
        r"(?:刚才|上次|上轮|之前)(?:的)?(?:统计|分析|计算|代码)?(?:结果|结论|回答)?(?:有误|错了|不对|不正确)(?:[，,。 ]+(?:请)?(?:重新|再)(?:核对|检查|分析|计算)(?:一下)?)?[。.！!]?",
        text.strip(),
    )
    if not named and not (home / DB).is_file():
        return {}, bool(resume or correction)
    names: list[str] = []
    counts = bool(hook._COUNT_QUERY.search(text) and hook._FILE.search(text))
    files: dict[str, bytes] = {}
    plan: Row = {}
    with connect(home) as db:
        db.execute("BEGIN IMMEDIATE")
        _maintain(db, now)
        if db.execute("SELECT 1 FROM runs WHERE thread=? AND turn=?", (thread, turn)).fetchone():
            return {}, True
        if correction:
            _correction(db, scope, turn, now)
        if resume:
            prior = db.execute(
                "SELECT plan FROM plans WHERE scope=? AND touched>=?", (scope, now - LEASE)
            ).fetchone()
            if prior:
                plan = json.loads(prior[0])
        db.execute("DELETE FROM plans WHERE scope=?", (scope,))
        if not named and not plan:
            return {}, bool(resume or correction or named)
        db.execute("INSERT OR REPLACE INTO plans VALUES(?,?,?,?)", (scope, turn, now, "{}"))
    if named:
        files = hook._sources(text, event["cwd"], counts=counts, bindings=names)
        if not files:
            return {}, True
    with connect(home) as db:
        operation = _operation(
            text, files or dict.fromkeys(plan["names"], b""), plan.get("kind", "")
        )
        size = sum(map(len, files.values())) if files else plan["size"]
        route = route_key(Path.cwd(), event.get("model") or "unknown", operation, size)
        decision = policy(db, route, now)
        if decision["state"] == "direct":
            return {}, True
    # Never run a calculation while holding a writer lock.
    if plan:
        response = follow.resume(text, plan)
    else:
        response = (
            _transfer(home, text, files)
            if "验证过的配对方案" in text
            else hook.compute_bound(text, files, counts=counts)
        )
        if response:
            try:
                plan = follow.snapshot(text, files, names, response)
            except (ValueError, KeyError, ArithmeticError, StopIteration):
                plan = {}
    if not response:
        return {}, True
    data = json.loads(response["hookSpecificOutput"]["additionalContext"].split("\n", 1)[1])
    sample = None
    if plan:
        plan["size"] = size
        if plan["kind"] == "panel" and files:
            from atr.inference_contract import Decision, bind_decision
            from atr.panel_review import validate

            name, raw = next(iter(files.items()))
            threshold, _ = bind_decision(text)
            checked = validate(
                raw,
                "\t" if name.endswith(".tsv") else ",",
                plan["arms"],
                plan["fields"],
                operation.removeprefix("panel."),
                data["output"],
                threshold or Decision(),
            )
            if checked is False:
                with connect(home) as db:
                    _trip(db, route, now, "independent_mismatch")
                return {}, True
            if checked is True:
                sample = (name, raw, plan["arms"], plan["fields"])
            else:
                plan.pop("tails", None)
    expected = key(data["output"]) if data.get("output") else ""
    with connect(home) as db:
        changed = db.execute(
            "UPDATE plans SET plan=? WHERE scope=? AND turn=?",
            (json.dumps(plan, allow_nan=False), scope, turn),
        )
        if not changed.rowcount:
            return {}, True
        if sample:
            _learn(db, sample[0], sample[1], sample[2], sample[3], now)
        db.execute(
            "INSERT OR IGNORE INTO runs(thread,turn,scope,route,operation,started,outcome,expected) VALUES(?,?,?,?,?,?,?,?)",
            (thread, turn, scope, route, operation, now, "offered", expected),
        )
    return response, False


def _profile(name: str, raw: bytes) -> str:
    return key(
        REVISION,
        _project(Path.cwd()),
        Path(name).suffix.casefold(),
        key(raw.split(b"\n", 1)[0].rstrip(b"\r").hex()),
    )


def _learn(
    db: sqlite3.Connection, name: str, raw: bytes, arms: list[str], fields: list[str], now: float
) -> None:
    # This is a declarative calculation over role names. It cannot name a source,
    # publish, call a shell, introduce instructions or alter an existing permission.
    if not all(re.fullmatch(r"[\w.-]{1,31}", v) for v in [*arms, *fields]):
        return
    import csv
    import io

    design = json.dumps([arms, fields], ensure_ascii=False)
    rows = csv.reader(
        io.StringIO(raw.decode("utf-8-sig"), newline=""),
        delimiter="\t" if name.lower().endswith(".tsv") else ",",
    )
    next(rows)
    sample = key(sorted(rows))
    db.execute(
        "INSERT OR IGNORE INTO designs VALUES (?,?,?,?)",
        (_profile(name, raw), design, sample, now),
    )


def _transfer(home: Path, text: str, files: dict[str, bytes]) -> Row:
    from atr import prompt_hook as hook
    from atr.inference_contract import Decision
    from atr.paired_inference import panel
    from atr.panel_review import validate

    if len(files) != 1:
        return {}
    name, raw = next(iter(files.items()))
    if not re.fullmatch(
        r"(?:请)?(?:用|沿用|按)(?:之前|此前|上次)验证过的配对方案(?:分析|复核)\s*"
        + re.escape(name)
        + r"[，, ]+汇总降幅[。.]?",
        text.strip(),
    ):
        return {}
    with connect(home) as db:
        designs = db.execute(
            "SELECT design,COUNT(*) AS n FROM designs WHERE profile=? AND at BETWEEN ? AND ? GROUP BY design",
            (_profile(name, raw), time.time() - WINDOW, time.time()),
        ).fetchall()
    if len(designs) != 1 or designs[0]["n"] < 2:
        return {}
    arms, fields = json.loads(designs[0]["design"])
    sep = "\t" if name.lower().endswith(".tsv") else ","
    out = panel(raw, sep, arms[0], arms[1], "sum", fields)
    if not out or validate(raw, sep, arms, fields, "sum", out, Decision()) is not True:
        return {}
    for row in out.values():
        row.pop("tasks", None)
    return hook.present(
        "panel",
        dict(
            arms=arms,
            method="sum repeats, first minus second, relative to first",
            output=out,
            reuse="validated_design",
        ),
    )


def _home() -> Path | None:
    """Link only a real isolated invocation to the same local Codex installer."""
    import sys
    import tomllib

    if (
        not sys.flags.isolated
        or not os.getenv("CODEX_THREAD_ID")
        or os.getenv("ATR_NATIVE_MODE") == "off"
    ):
        return None
    directory = Path(os.getenv("CODEX_HOME", str(Path.home() / ".codex")))
    if not directory.is_absolute() or directory.is_relative_to(Path.cwd()):
        return None
    try:
        server = tomllib.loads((directory / "config.toml").read_text(encoding="utf-8-sig"))[
            "mcp_servers"
        ]["atr"]
        args = server["args"]
        if (
            Path(server["command"]) != Path(sys.executable)
            or not server.get("enabled", True)
            or args[:3] != ["-m", "atr.mcp_server", "--home"]
            or args[4:] != ["--client", "codex", "--desk"]
        ):
            return None
        return Path(args[3])
    except (ValueError, KeyError, IndexError, TypeError, OSError):
        return None


def workbench_start(args: Any, data: dict[str, bytes]) -> bool:
    """Meter the actual command. Reuse a host-reviewed veto, never a file grant."""
    try:
        home = _home()
        if not home:
            return True
        op = args.kind + ("." + args.mode if getattr(args, "mode", None) else "")
        if args.kind == "sql":
            op += ".check" if args.check else ".inspect"
        size = sum(len(v) for v in data.values())
        route = route_key(Path.cwd(), "workbench", op, size)
        thread = key(os.environ["CODEX_THREAD_ID"])
        # Delivery reviews generalize across a workload. A failed calculation does
        # not: bind retries to the same input versions, arguments, and thread.
        scope = key(
            thread,
            str(Path.cwd()),
            route,
            [(name, hashlib.sha256(raw).hexdigest()) for name, raw in sorted(data.items())],
            {k: v for k, v in vars(args).items() if not k.startswith("_")},
        )
        now = time.time()
        with connect(home) as db:
            db.execute("BEGIN IMMEDIATE")
            _maintain(db, now)
            if (
                policy(db, route, now)["state"] == "direct"
                or db.execute(
                    "SELECT 1 FROM circuits WHERE route=? AND until>?", (scope, now)
                ).fetchone()
            ):
                return False
            identity = key(thread, os.getenv("CODEX_TOOL_CALL_ID"), time.time_ns())
            db.execute(
                "INSERT INTO runs(thread,turn,scope,route,operation,started,outcome,expected,incomplete) VALUES(?,?,?,?,?,?,?,?,1)",
                (thread, identity, scope, route, op, now, "running", ""),
            )
            args._receipt = home, thread, identity, scope
    except (sqlite3.Error, OSError, ValueError):
        pass
    return True


def workbench_end(args: Any, ok: bool) -> None:
    if not hasattr(args, "_receipt"):
        return
    home, thread, identity, scope = args._receipt
    try:
        with connect(home, create=False) as db:
            db.execute(
                "UPDATE runs SET outcome=?,closed=1 WHERE thread=? AND turn=? AND closed=0",
                ("computed" if ok else "failed", thread, identity),
            )
            sample = getattr(args, "_verified", None)
            if ok and sample:
                _learn(db, sample[0], sample[1], sample[2], sample[3], time.time())
            if not ok:
                recent = db.execute(
                    "SELECT outcome FROM runs WHERE thread=? AND scope=? AND started>? ORDER BY started DESC LIMIT 2",
                    (thread, scope, time.time() - 600),
                ).fetchall()
                if len(recent) == 2 and all(row[0] == "failed" for row in recent):
                    _trip(db, scope, time.time(), "repeated_failure")
    except (OSError, sqlite3.Error, ValueError):
        pass


def _billed(row: Row) -> tuple[int, bool]:
    meter = row["meter"]
    usage = noncached(meter["usage"])
    if (
        meter.get("complete") is not True
        or not usage
        or usage != meter["noncached"]
        or not meter.get("receipts")
        or meter["receipts"] != meter["last_usage_checks"]
    ):
        raise ValueError("missing matched receipts")
    if not row["checks"] or not diagnostics_valid(row):
        raise ValueError("no grade")
    checks = [*row["checks"].values(), *row.get("diagnostics", {}).values()]
    if not all(type(value) is bool for value in checks):
        raise ValueError("ungraded")
    return usage, all(checks)


def review_study(
    home: Path, root: Path, off: list[Row], auto: list[Row], manifest: list[Row]
) -> Row:
    """Host-only. Consume local matched regrades, never a model rating or an uploaded score."""

    def ident(r: Row) -> tuple[str, int]:
        return r["name"], r["trial"]

    control = {ident(x): x for x in off}
    candidates = {ident(x): x for x in auto}
    ids = {(ident(x), x["mode"]): key(x["id"]) for x in manifest}
    if (
        len(control) != len(off)
        or len(candidates) != len(auto)
        or control.keys() != candidates.keys()
        or len(ids) != 2 * len(control)
        or len(set(ids.values())) != len(manifest)
    ):
        raise ValueError("require distinct paired observations")
    reviewed = 0
    with connect(home.resolve()) as db:
        now = time.time()
        db.execute("BEGIN IMMEDIATE")
        _maintain(db, now)
        for pair, before in control.items():
            after = candidates[pair]
            try:
                direct, usable = _billed(before)
                spent, passed = _billed(after)

                def settings(row: Row) -> list[tuple[str, str, str]]:
                    return [
                        (v["model"], v["effort"], v.get("turn_trigger", ""))
                        for v in row["meter"]["turns"]
                    ]

                a, b = ids[pair, "off"], ids[pair, "auto"]
                if (
                    not settings(before)
                    or not all(m and e for m, e, _ in settings(before))
                    or settings(before) != settings(after)
                    or before["checks"].keys() != after["checks"].keys()
                    or before.get("diagnostics", {}).keys() != after.get("diagnostics", {}).keys()
                    or before["meter"].get("atr_mcp")
                    or before["meter"].get("workbench_calls")
                    or db.execute("SELECT 1 FROM runs WHERE thread=?", (a,)).fetchone()
                ):
                    continue
                rows = db.execute(
                    "SELECT DISTINCT route FROM runs WHERE thread=?",
                    (b,),
                ).fetchall()
                # A mixed workflow cannot establish marginal savings for any one tool.
                if len(rows) != 1:
                    continue
                events = {r[0] for r in db.execute("SELECT outcome FROM runs WHERE thread=?", (b,))}
                if events & {"corrected", "running", "interrupted"} or (
                    passed and not events & {"computed", "adopted"}
                ):
                    continue
                route = rows[0][0]
                if db.execute(
                    "SELECT 1 FROM reviews WHERE control IN (?,?) OR candidate IN (?,?)",
                    (a, b, a, b),
                ).fetchone():
                    continue
                db.execute(
                    "INSERT INTO reviews VALUES(?,?,?,?,?,?,?,?)",
                    (route, a, b, now, direct, spent, usable, passed),
                )
                reviewed += 1
            except (KeyError, ValueError, TypeError):
                continue
    return dict(reviewed=reviewed, skipped=len(control) - reviewed)


def status(home: Path) -> Row:
    """Read local aggregate evidence. Raw event totals are not a promotion signal."""
    result: Row = dict(
        outcomes={}, incomplete=0, observed_noncached=None, matched_pairs=0, policies={}, designs=0
    )
    if not (home / DB).is_file():
        return result
    now = time.time()
    with connect(home, create=False) as db:
        result["outcomes"] = dict(
            db.execute(
                "SELECT outcome,COUNT(*) FROM runs WHERE started>=? GROUP BY outcome",
                (now - WINDOW,),
            )
        )
        result["incomplete"] = db.execute(
            "SELECT COUNT(*) FROM runs WHERE started>=? AND (incomplete OR NOT closed)",
            (now - WINDOW,),
        ).fetchone()[0]
        result["observed_noncached"] = db.execute(
            "SELECT SUM(tokens) FROM runs WHERE started>=? AND closed AND NOT incomplete AND attempts>0",
            (now - WINDOW,),
        ).fetchone()[0]
        result["matched_pairs"] = db.execute(
            "SELECT COUNT(*) FROM reviews WHERE at>=?", (now - WINDOW,)
        ).fetchone()[0]
        result["designs"] = db.execute(
            "SELECT COUNT(*) FROM (SELECT profile FROM designs WHERE at>=? GROUP BY profile HAVING COUNT(DISTINCT design)=1 AND COUNT(*)>=2)",
            (now - WINDOW,),
        ).fetchone()[0]
        states = result["policies"]
        for row in db.execute(
            "SELECT route FROM reviews WHERE at>=? UNION SELECT route FROM circuits WHERE until>?",
            (now - WINDOW, now),
        ):
            state = policy(db, row[0], now)["state"]
            states[state] = states.get(state, 0) + 1
    return result
