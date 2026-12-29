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
from typing import TYPE_CHECKING, Any

from atr.delivery_metrics import diagnostics_valid, noncached

if TYPE_CHECKING:
    from atr.acceptance import Evidence, Pair

Row = dict[str, Any]
REVISION = "native-2"
# The exact overflow algorithm is part of a generated workflow contract.
# Do not reuse approvals (or failures) across different implementations.
ALLOCATION_VERSION = "combined-bit-1"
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
    if db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='receipt_choices'"
    ).fetchone():
        db.execute("""DELETE FROM receipt_choices AS c WHERE NOT EXISTS
          (SELECT 1 FROM runs WHERE thread=c.thread AND turn=c.turn)""")
    from atr import acceptance, adoption, live_cost

    acceptance.prune(db)
    adoption.prune(db)
    live_cost.prune(db)
    from atr import recipe_store

    recipe_store.prune(db, now)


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
    from atr import acceptance
    from atr.local_routing import _has_benefit

    history = acceptance.history(rows)
    if not rows[0]["passed"] or any(r["usable"] and not r["passed"] for r in rows):
        return dict(state="direct", reason="delivery_regression", history=history)
    choice = dict(
        state="approved" if len(rows) >= 2 else "canary", reason="matched_delivery", history=history
    )
    if not history["direct_success"]:
        choice.update(state="candidate", reason="no_native_success")
    elif not _has_benefit(history):
        choice.update(state="direct", reason="noncached_cost")
    return acceptance.guard(db, rows, choice)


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
                if row["operation"] == "infer":
                    from atr.formula_store import retract_vote

                    retract_vote(db, thread, turn, time.time())
                if row["operation"].startswith("derive."):
                    from atr.recipe_store import retract

                    retract(db, thread, turn)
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
            from atr import live_cost

            live_cost.bind(db, thread, turn)
            if outcome == "adopted" and not row["incomplete"] and row["attempts"]:
                _cost_guard(db, row["route"], time.time(), (thread, turn))


def _cost_guard(db: sqlite3.Connection, route: str, now: float, current: tuple[str, str]) -> None:
    """A cost alarm can pause, never promote. Missing and delegated turns are ineligible."""
    choice = policy(db, route, now)
    if choice["state"] not in ("approved", "canary"):
        return
    from atr import live_cost

    if live_cost.overrun(db, route, now, choice["history"]["direct_tokens"], current):
        _trip(db, route, now, "observed_overrun")


def _correction(db: sqlite3.Connection, scope: str, turn: str, now: float, thread: str) -> None:
    row = db.execute(
        "SELECT rowid,* FROM runs WHERE scope=? AND turn<>? AND started>? ORDER BY started DESC LIMIT 1",
        (scope, turn, now - LEASE),
    ).fetchone()
    recent = db.execute(
        "SELECT rowid,* FROM runs WHERE thread=? AND started>? ORDER BY started DESC LIMIT 1",
        (thread, now - LEASE),
    ).fetchone()
    if (
        recent
        and recent["operation"].startswith("derive.")
        and recent["outcome"] == "computed"
        and recent["expected"].startswith("wb3:" + key(os.path.normcase(str(Path.cwd()))) + ":")
    ):
        row = recent
    elif not row or row["outcome"] not in ("offered", "ungraded", "adopted"):
        return
    db.execute("UPDATE runs SET closed=1,outcome='corrected' WHERE rowid=?", (row["rowid"],))
    if row["operation"] == "infer":
        from atr.formula_store import retract_vote

        retract_vote(db, row["thread"], row["turn"], now)
    if row["operation"].startswith("derive."):
        from atr.recipe_store import retract

        retract(db, row["thread"], row["turn"])
    failures = db.execute(
        "SELECT COUNT(*) FROM runs WHERE route=? AND started>? AND outcome='corrected'",
        (row["route"], now - LEASE),
    ).fetchone()[0]
    if failures >= 2:
        _trip(db, row["route"], now, "user_corrections")


def _operation(text: str, files: dict[str, bytes], kind: str = "") -> str:
    from atr import recipe_flow

    if not kind and recipe_flow.requested(text):
        return "derive." + recipe_flow.domain(files, text)
    if kind == "python" or all(n.endswith((".py", ".pyi")) for n in files):
        if len(files) > 1 and re.search("影响|牵连|impact", text, re.I):
            return "python.impact"
        return "sql" if re.search("sql|数据库|查询", text, re.I) else "python"
    if all(n.endswith((".csv", ".tsv")) for n in files):
        from atr.formula_flow import requested

        if requested(text):
            return "infer"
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
            _correction(db, scope, turn, now, thread)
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
    trial = None
    recipe = None
    if plan:
        response = follow.resume(text, plan)
    elif operation.startswith("derive."):
        from atr import recipe_flow

        recipe = recipe_flow.evaluate(home, files, text=text)
        if not recipe or list(hook._named_files(Path.cwd(), names).values()) != list(
            files.values()
        ):
            return {}, True
        response = hook.present("derive", recipe.report(True))
        if recipe.evidence.rejected:
            with connect(home, create=False) as db:
                db.execute("BEGIN IMMEDIATE")
                if db.execute(
                    "SELECT 1 FROM plans WHERE scope=? AND turn=?", (scope, turn)
                ).fetchone():
                    recipe.commit(db, time.time(), thread=thread, turn=turn)
            return {}, True
    elif operation == "infer":
        from atr.formula_flow import evaluate

        trial = evaluate(home, files, event.get("model") or "unknown", text=text)
        if not trial or list(hook._named_files(Path.cwd(), names).values()) != list(files.values()):
            return {}, True
        response = hook.present("formula", trial.output)
        if not response:
            # A demonstrated contradiction must still retire the old version,
            # even if the new examples cannot identify a replacement yet.
            if trial.invalid and trial.program is None:
                with connect(home, create=False) as db:
                    db.execute("BEGIN IMMEDIATE")
                    if db.execute(
                        "SELECT 1 FROM plans WHERE scope=? AND turn=?", (scope, turn)
                    ).fetchone():
                        trial.commit(db, time.time(), thread=thread, turn=turn)
            return {}, True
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
        if trial and not trial.commit(db, time.time(), thread=thread, turn=turn):
            return {}, True
        if recipe and not recipe.commit(db, time.time(), thread=thread, turn=turn):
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


def _workbench_marker(
    cwd: Path, data: dict[str, bytes], args: Any, *, preview: bool = False
) -> str:
    """Versioned local binding, never persist arguments, paths, or input values."""
    # Renaming a destination does not change the calculation.
    inputs = [hashlib.sha256(raw).hexdigest() for raw in data.values()]
    if args.kind != "derive":
        inputs.sort()
    params = {
        k: v
        for k, v in vars(args).items()
        if not k.startswith("_")
        and k not in ("file", "sources", "q", "o", "brief")
        and not (k in ("nulls_last", "sparse_credit", "layout") and v is False)
        and not (k == "subsplit" and v is None)
    }
    # Inspection uses the request to select queries and window details. The
    # separate --check path uses its explicit labels and ignores the request.
    if args.kind == "sql" and not args.check:
        params["q"] = key(args.q)
    if args.kind == "split" and getattr(args, "sparse_credit", False):
        params["allocation_version"] = ALLOCATION_VERSION
    return (
        "wb3:"
        + key(os.path.normcase(str(cwd)))
        + ":"
        + key(inputs, params, not preview and bool(getattr(args, "o", None)))
    )


def _combination(
    db: sqlite3.Connection, thread: str, cwd: Path, candidate: tuple[str, str] | None = None
) -> tuple[str, list[str]] | None:
    """Exact observed path within one delivery, including attempts and retries.

    Paths from earlier installations have no directory binding and cannot
    participate. A later workflow must use the same ordered inputs and settings.
    """
    rows = db.execute(
        "SELECT route,operation,started,closed,outcome,expected FROM runs "
        "WHERE thread=? ORDER BY started,rowid LIMIT 33",
        (thread,),
    ).fetchall()
    if not rows or len(rows) + int(candidate is not None) > 32:
        return None
    prefix = "wb3:" + key(os.path.normcase(str(cwd))) + ":"
    if any(
        not r["closed"]
        or r["outcome"] not in ("computed", "failed")
        or not r["expected"].startswith(prefix)
        for r in rows
    ):
        return None
    stop = time.time() if candidate else rows[-1]["started"]
    if not 0 <= stop - rows[0]["started"] <= LEASE:
        return None
    # The contract already includes layout=True. Preserve the identity of
    # reviewed combinations when splitting the single-operation policy below.
    steps = [(r["route"].removeprefix("layout:"), r["expected"][len(prefix) :]) for r in rows]
    if candidate:
        steps.append((candidate[0].removeprefix("layout:"), candidate[1][len(prefix) :]))
    if len(steps) < 2:
        return None
    # At execution time the terminal outcome is still unknown. Separate
    # recovery paths from clean runs without conditioning on that outcome.
    history = rows if candidate else rows[:-1]
    failed = [i for i, r in enumerate(history) if r["outcome"] == "failed"]
    identity = key(REVISION, steps, failed) if failed else key(REVISION, steps)
    return "flow:" + identity, [r["operation"] for r in rows]


def _workflow_decision(db: sqlite3.Connection, route: str, now: float) -> Row:
    choice = policy(db, route, now)
    if choice["reason"] == "noncached_cost":
        # A single cache fluctuation must not disable a useful calculation.
        recent = db.execute(
            "SELECT baseline,cost FROM reviews WHERE route=? AND at BETWEEN ? AND ? "
            "ORDER BY at DESC,rowid DESC LIMIT 2",
            (route, now - WINDOW, now),
        ).fetchall()
        if len(recent) < 2 or any(r["cost"] <= r["baseline"] for r in recent):
            return dict(choice, state="observe")
    return choice


def workbench_start(args: Any, data: dict[str, bytes]) -> bool:
    """Meter the actual command. Reuse a host-reviewed veto, never a file grant."""
    try:
        home = _home()
        if not home:
            return True
        op = args.kind + ("." + args.mode if getattr(args, "mode", None) else "")
        if args.kind == "derive":
            from atr.recipe_flow import domain

            op += "." + domain(data)
        if args.kind == "sql":
            op += ".check" if args.check else ".inspect"
        from atr.desktop_trial import withheld

        ablated = withheld(home, Path.cwd(), op)
        marker = _workbench_marker(Path.cwd(), data, args)
        size = sum(len(v) for v in data.values())
        route = route_key(
            Path.cwd(),
            "workbench",
            op + (".common" if getattr(args, "common", False) else ""),
            size,
        )
        if args.kind == "sql" and getattr(args, "layout", False):
            route = "layout:" + route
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
            flow = _combination(db, thread, Path.cwd(), (route, marker))
            retry_key = key("workflow-retry", thread, route, marker)
            state = "candidate"
            if flow:
                from atr.marginal import advice

                whole = _workflow_decision(db, flow[0], now)
                state = whole["state"]
                marginal = advice(db, flow[0], op, now)
                # The prefix is already paid. A matched alternative can resolve
                # a cost conflict here, never override a delivery or tool veto.
                if marginal == "direct" or (
                    marginal == "prefer" and whole["reason"] == "noncached_cost"
                ):
                    state = marginal
            direct = (
                state == "direct"
                or policy(db, route, now)["state"] == "direct"
                or db.execute(
                    "SELECT 1 FROM circuits WHERE route IN (?,?) AND until>?",
                    (scope, retry_key, now),
                ).fetchone()
            )
            identity = key(thread, os.getenv("CODEX_TOOL_CALL_ID"), time.time_ns())
            if ablated or direct:
                if not ablated and state == "direct":
                    _trip(db, retry_key, now, "workflow_retry")
                db.execute(
                    "INSERT INTO runs(thread,turn,scope,route,operation,started,outcome,expected,incomplete,closed) VALUES(?,?,?,?,?,?,?,?,1,1)",
                    (
                        thread,
                        identity,
                        scope,
                        route,
                        op,
                        now,
                        "withheld" if ablated else "direct",
                        marker,
                    ),
                )
                return False
            # A derive preview can precede its file delivery in this same turn.
            # An open workbench call still prevents independent attribution.
            if db.execute(
                """SELECT 1 FROM runs WHERE thread=? AND closed=0 AND
                   (?<>'derive' OR operation<>? OR outcome<>'offered')""",
                (thread, args.kind, op),
            ).fetchone():
                marker = "concurrent"
            elif args.kind == "sql" and getattr(args, "layout", False):
                from atr import first_turn

                args._sample_compact = first_turn.sample_advice(db, Path.cwd(), now)
            elif args.kind == "delivery" and args.o and not getattr(args, "brief", False):
                from atr import first_turn

                args._first_choice = first_turn.advice(
                    db,
                    thread,
                    route,
                    marker,
                    now,
                    preview=_workbench_marker(Path.cwd(), data, args, preview=True)
                    if flow
                    else None,
                )
                args._prefer_compact = args._first_choice == "prefer_compact"
            db.execute(
                "INSERT INTO runs(thread,turn,scope,route,operation,started,outcome,expected,incomplete) VALUES(?,?,?,?,?,?,?,?,1)",
                (thread, identity, scope, route, op, now, "running", marker),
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
            closed = db.execute(
                "UPDATE runs SET outcome=?,closed=1 WHERE thread=? AND turn=? AND closed=0",
                ("computed" if ok else "failed", thread, identity),
            )
            if closed.rowcount == 1:
                from atr import live_cost

                live_cost.bind(db, thread, identity)
            if closed.rowcount == 1 and ok:
                from atr import adoption

                if getattr(args, "_split_query", None):
                    adoption.record(db, thread, identity, args._split_query)
                elif getattr(args, "kind", None) != "split":
                    adoption.record_output(
                        db,
                        thread,
                        identity,
                        getattr(args, "o", None),
                        getattr(args, "_output_bytes", None),
                    )
            choice = getattr(args, "_first_choice", None)
            if ok and choice in ("retain", "prefer_compact"):
                db.execute("""CREATE TABLE IF NOT EXISTS receipt_choices(
                    thread TEXT, turn TEXT, choice TEXT, PRIMARY KEY(thread,turn))""")
                db.execute(
                    "INSERT OR IGNORE INTO receipt_choices VALUES (?,?,?)",
                    (thread, identity, choice),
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
    home: Path,
    root: Path,
    off: list[Row],
    auto: list[Row],
    manifest: list[Row],
    *,
    evidence: dict[Pair, Evidence] | None = None,
) -> Row:
    """Host-only. Consume local matched regrades, never a model rating or an uploaded score."""
    from atr import acceptance

    def ident(r: Row) -> tuple[str, int]:
        return r["name"], r["trial"]

    def host_trace(before: Row, after: Row, thread: str, cwd: Path, now: float) -> bool:
        # A launcher may expose no direct command. Accept only an unbroken,
        # turn-bound host trace, with neither inferred calls nor a new bill.
        from atr.desktop_trial import OPERATIONS
        from atr.first_turn import _first
        from atr.marginal import _grade, _trace

        for row, enabled in ((before, False), (after, True)):
            meter = row["meter"]
            turns = meter["turns"]
            absent = [row["submit_receipts"], row["delegated_operations"]]
            for part in (meter, *turns):
                absent.extend(
                    (
                        part["workbench_calls"],
                        part["atr_mcp"],
                        part.get("workbench_unknown", 0),
                        part.get("workbench_failures", 0),
                    )
                )
                help_count = part.get("workbench_help", 0)
                if type(help_count) is not int or help_count < 0 or (not enabled and help_count):
                    return False
            if (
                any(type(x) is not int or x != 0 for x in absent)
                or meter.get("workbench_help", 0) != sum(t.get("workbench_help", 0) for t in turns)
                or meter["receipts"] != sum(t["receipts"] for t in turns)
                or not isinstance(row["local_operations"], list)
                or not all(isinstance(e, dict) for e in row["local_operations"])
            ):
                return False
            cost, _, cold, _ = _grade(row, enabled)
            # Verify every receipt and per-turn grade against the complete bill.
            # No individual turn's difference contributes to this decision.
            _first(row, cost, cold)
        steps = _trace(db, thread, cwd, after, "", False, now)
        return all(s.operation in OPERATIONS for s in steps)

    control = {ident(x): x for x in off}
    candidates = {ident(x): x for x in auto}
    ids = {(ident(x), x["mode"]): key(x["id"]) for x in manifest}
    locations = {(ident(x), x["mode"]): root / x["dir"] for x in manifest}
    if (
        len(control) != len(off)
        or len(candidates) != len(auto)
        or control.keys() != candidates.keys()
        or len(ids) != 2 * len(control)
        or len(set(ids.values())) != len(manifest)
    ):
        raise ValueError("require distinct paired observations")
    reviewed = 0
    workflows = []
    findings = []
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
                    or before["meter"].get("workbench_help")
                    or before.get("delegated_operations")
                    or after.get("delegated_operations")
                    or db.execute("SELECT 1 FROM runs WHERE thread=?", (a,)).fetchone()
                ):
                    continue
                rows = db.execute(
                    "SELECT route,expected FROM runs WHERE thread=? ORDER BY started,rowid",
                    (b,),
                ).fetchall()
                calls = after["meter"].get("workbench_calls", 0)
                if not rows or type(calls) is not int or not 0 <= calls <= len(rows):
                    continue
                if not calls and len(rows) == 1 and str(rows[0]["expected"]).startswith("wb3:"):
                    continue
                events = {r[0] for r in db.execute("SELECT outcome FROM runs WHERE thread=?", (b,))}
                if events & {"corrected", "running", "interrupted", "withheld", "direct"} or (
                    passed and not events & {"computed", "adopted"}
                ):
                    continue
                route = rows[0][0]
                trace = None
                if len(rows) > 1:
                    if not all(
                        row.get("assignment", {}).get("isolated") is True
                        and row["assignment"].get("prompts_matched") is True
                        and row["assignment"].get("guide_events")
                        and all(g is on for g in row["assignment"]["guide_events"])
                        and not row["meter"].get("atr_mcp")
                        for row, on in ((before, False), (after, True))
                    ):
                        continue
                    cwd = locations[pair, "auto"]
                    if (
                        cwd == locations[pair, "off"]
                        or not cwd.is_relative_to(root)
                        or cwd.resolve() != cwd
                    ):
                        continue
                    trace = _combination(db, b, cwd)
                    if not trace or (not calls and not host_trace(before, after, b, cwd, now)):
                        continue
                    route = trace[0]
                old = db.execute(
                    "SELECT * FROM reviews WHERE control IN (?,?) OR candidate IN (?,?)",
                    (a, b, a, b),
                ).fetchone()
                if old and (
                    old["route"],
                    old["control"],
                    old["candidate"],
                    old["baseline"],
                    old["cost"],
                    old["usable"],
                    old["passed"],
                ) != (route, a, b, direct, spent, usable, passed):
                    continue
                signal = None
                if evidence is not None or "uncached_input" in after["meter"]:
                    signal = acceptance.evaluate(
                        db,
                        locations[pair, "auto"],
                        a,
                        b,
                        before,
                        after,
                        evidence.get(pair) if evidence else None,
                        now,
                    )
                    if not signal["trusted"]:
                        findings.append(dict(name=pair[0], trial=pair[1], **signal))
                        continue
                if not old:
                    db.execute(
                        "INSERT INTO reviews VALUES(?,?,?,?,?,?,?,?)",
                        (route, a, b, now, direct, spent, usable, passed),
                    )
                if signal is not None:
                    acceptance.record(db, root, route, a, b, old["at"] if old else now, signal)
                    findings.append(dict(name=pair[0], trial=pair[1], **signal))
                if old:
                    continue
                if trace:
                    workflows.append(
                        dict(
                            name=pair[0],
                            trial=pair[1],
                            operations=trace[1],
                            baseline=direct,
                            assisted=spent,
                            baseline_passed=usable,
                            passed=passed,
                            acceptance=signal,
                            decision=_workflow_decision(db, route, now),
                            **(
                                dict(attribution="host_trace", local_calls=len(rows))
                                if not calls
                                else {}
                            ),
                        )
                    )
                reviewed += 1
            except (KeyError, ValueError, TypeError):
                continue
    return dict(
        reviewed=reviewed, skipped=len(control) - reviewed, workflows=workflows, findings=findings
    )


def status(home: Path) -> Row:
    """Read local aggregate evidence. Raw event totals are not a promotion signal."""
    workflows: Row = dict(
        pairs=0,
        paths=0,
        control=0,
        assisted=0,
        control_passed=0,
        assisted_passed=0,
        interventions=0,
        advice={},
    )
    result: Row = dict(
        outcomes={},
        incomplete=0,
        observed_noncached=None,
        matched_pairs=0,
        policies={},
        designs=0,
        workflows=workflows,
        first_turn=dict(pairs=0, contracts=0, advice={}),
        sample_status=dict(compact=False, reason="unreviewed"),
        live_cost={},
        formula={},
        recipes={},
        acceptance=dict(pairs=0, counts={}, actions=[]),
    )
    if not (home / DB).is_file():
        return result
    now = time.time()
    with connect(home, create=False) as db:
        from atr import first_turn

        result["first_turn"] = first_turn.status(db, now)
        from atr import acceptance, live_cost

        result["acceptance"] = acceptance.summary(db, now)
        result["live_cost"] = live_cost.summary(db, now)
        from atr import formula_store

        result["formula"] = formula_store.summary(db, _project(Path.cwd()), now)
        from atr import recipe_store

        result["recipes"] = recipe_store.summary(db, _project(Path.cwd()), now)
        result["sample_status"] = first_turn.sample_status(db, Path.cwd(), now)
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
        totals = db.execute(
            """SELECT COUNT(*) AS pairs, COUNT(DISTINCT route) AS paths,
            SUM(baseline) AS control,SUM(cost) AS assisted,SUM(usable) AS control_passed,
            SUM(passed) AS assisted_passed FROM reviews WHERE route LIKE 'flow:%' AND at BETWEEN ? AND ?""",
            (now - WINDOW, now),
        ).fetchone()
        workflows.update({field: totals[field] or 0 for field in totals.keys()})
        if db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='marginals'"
        ).fetchone():
            from atr.marginal import advice

            for flow, operation, n in db.execute(
                """SELECT m.flow,m.operation,COUNT(*) FROM marginals m JOIN reviews r
                ON m.candidate=r.candidate AND m.control=r.control AND m.at=r.at AND m.flow=r.route
                WHERE m.at BETWEEN ? AND ? GROUP BY m.flow,m.operation""",
                (now - WINDOW, now),
            ):
                workflows["interventions"] += n
                recommendation = advice(db, flow, operation, now)
                counts = workflows["advice"]
                counts[recommendation] = counts.get(recommendation, 0) + 1
        result["designs"] = db.execute(
            "SELECT COUNT(*) FROM (SELECT profile FROM designs WHERE at>=? GROUP BY profile HAVING COUNT(DISTINCT design)=1 AND COUNT(*)>=2)",
            (now - WINDOW,),
        ).fetchone()[0]
        states = result["policies"]
        for row in db.execute(
            "SELECT route FROM reviews WHERE at>=? UNION SELECT route FROM circuits WHERE until>?",
            (now - WINDOW, now),
        ):
            state = (_workflow_decision if row[0].startswith("flow:") else policy)(db, row[0], now)[
                "state"
            ]
            states[state] = states.get(state, 0) + 1
    return result
