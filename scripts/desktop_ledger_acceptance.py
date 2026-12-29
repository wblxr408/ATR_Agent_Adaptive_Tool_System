"""Host-only scale checks on a pair of frozen frontier ledger deliveries."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory

from scripts.desktop_dev import _read
from scripts.desktop_frontier_dev import _expected, _export, _replay
from scripts.desktop_ledger_benchmark import _COPIES, Record, _duel, _layouts, benchmark
from scripts.desktop_ledger_capacity import capacity

_ARMS = ("off", "auto")
_REPORTS = ("projects", "models")
_LIMIT = 0.20


def _frozen(root: Path, case: str) -> dict[str, str]:
    from scripts.desktop_study import _folder, _resolve

    folder = _folder(root, _resolve(root, case), 2)
    names = {"export.py", "projects.sql", "models.sql"}
    for path in folder.iterdir():
        if path.name not in names:
            raise ValueError
        names.remove(path.name)
    source = folder / "export.py"
    if names or not source.is_file() or source.stat().st_nlink != 1 or source.is_symlink():
        raise ValueError
    expected = _export()
    with source.open("rb") as stream:
        if stream.read(len(expected) + 1) != expected:
            raise ValueError
    return {r: _read(folder, r + ".sql").decode("utf-8-sig") for r in _REPORTS}


def _screen(pair: dict[str, dict[str, str]]) -> Record:
    """AB/BA per cell. Retain the original large model query and all wide/conflict rows."""
    size = len(_replay()[0])
    runs: list[Record] = []
    for layout, (source, params) in _layouts():
        for report in _REPORTS:
            rows = source
            if (layout, report) != ("different_contracts", "models"):
                rows = source[: 4 * size] + source[_COPIES * size :]
            data = (rows, params)
            expected = _expected(data, report)
            queries: dict[str, str | None] = {arm: pair[arm][report] for arm in _ARMS}
            result = _duel(data, report, queries, 2, bool(len(runs) % 2))
            runs.append(
                dict(
                    layout=layout,
                    report=report,
                    rows=len(rows),
                    expected=len(expected),
                    due=sum(r[-1] for r in expected),
                    **result,
                )
            )
    return dict(
        sqlite=sqlite3.sqlite_version,
        repetitions=2,
        budget_vm_steps=100000000,
        progress_interval=1000,
        runs=runs,
        all_correct=all(r["saving"] is not None for r in runs),
        capacity=None,
    )


def _full(pair: dict[str, dict[str, str]]) -> Record:
    # Give both existing evaluators identical private inputs, even if the
    # archive changes between phases. Neither evaluator receives Python files.
    with TemporaryDirectory() as tmp:
        off, auto = (Path(tmp) / arm for arm in _ARMS)
        for folder in (off, auto):
            folder.mkdir()
            for report, query in pair[folder.name].items():
                (folder / (report + ".sql")).write_bytes(query.encode())
        result = benchmark(off, auto)
        result["capacity"] = capacity(off, auto)
        # The benchmark's single target alone cannot decide acceptance.
        del result["improved"]
        return result


def _findings(result: Record) -> list[Record]:
    findings: list[Record] = []
    for run in result["runs"]:
        cell = dict(layout=run["layout"], report=run["report"])
        if run["saving"] is None:
            code = "wrong_result" if run["off"]["median"] else "no_reference"
            findings.append(dict(**cell, code=code, metric="correct"))
            continue
        obs = run["observations"]
        for metric, saving in run["saving"].items():
            if saving is None or saving >= 0:
                continue
            # Compare matched trials, not pooled time or an order-biased minimum.
            a, b = ([r[metric] for r in obs if r["arm"] == arm] for arm in _ARMS)
            floor = 2000 if metric == "vm_steps_estimate" else 1
            losses = sum(y - x >= max(floor, x * _LIMIT) for x, y in zip(a, b, strict=True))
            slower = sum(y > x for x, y in zip(a, b, strict=True))
            code = "variation"
            if losses == len(a):
                if metric == "vm_steps_estimate":
                    code = "vm_regression"
                elif metric == "sql_ms" and len(a) >= 4:
                    code = "sql_regression"
            findings.append(
                dict(
                    **cell,
                    metric=metric,
                    code=code,
                    losses=losses,
                    saving=saving,
                    slower_trials=slower,
                    consistent_loss=slower == len(a),
                )
            )
    if result["capacity"] is not None:
        for tier in result["capacity"]["runs"]:
            left, right = (
                next(r for r in tier["observations"] if r["arm"] == arm) for arm in _ARMS
            )
            if left["correct"] and right["correct"]:
                continue
            if left["correct"]:
                code = "capacity_loss"
            elif left["issue"] != "SQLITE_INTERRUPT":
                code = "no_reference"
            elif right["correct"]:
                code = "capacity_gain"
            elif right["issue"] == "SQLITE_INTERRUPT":
                code = "shared_limit"
            else:
                code = "wrong_result"
            findings.append(
                dict(
                    layout="different_contracts",
                    report="models",
                    code=code,
                    metric="capacity",
                    rows=tier["rows"],
                )
            )
    return findings


def assess(
    root: Path,
    off: str,
    auto: str,
    *,
    full: bool = False,
    _captured: list[bytes] | None = None,
) -> Record:
    """Inspect a host-assigned pair. The private output is never part of the report."""
    try:
        if _captured is not None and (type(_captured) is not list or _captured):
            raise ValueError
        if type(full) is not bool or type(off) is not str or type(auto) is not str or off == auto:
            raise ValueError
        pair = {"off": _frozen(root, off), "auto": _frozen(root, auto)}
        screen = _screen(pair)
        result = _full(pair) if full else screen
    except (OSError, ValueError, RuntimeError):
        return dict(
            state="incomplete",
            blocking=True,
            runs=[],
            all_correct=False,
            capacity=None,
            findings=[dict(code="invalid_input", layout="ledger", report="both", metric="scope")],
        )
    findings = _findings(result)
    if full:
        # Extreme declarations can dominate in a small ledger and disappear
        # into the cost of a larger scan. Retain both populations separately.
        result["screen"] = screen
        result["all_correct"] = screen["all_correct"] and result["all_correct"]
        findings.extend(dict(f, screen=True) for f in _findings(screen))
    codes = {f["code"] for f in findings}
    if codes & {"wrong_result", "capacity_loss", "vm_regression", "sql_regression"}:
        state = "regression"
    elif "no_reference" in codes:
        state = "incomplete"
    elif codes & {"variation", "shared_limit"}:
        state = "observe"
    else:
        state = "clear"
    if _captured is not None:
        # Bind adoption to the actual evaluated bytes, even after archive replacement.
        _captured.extend(pair["auto"][report].encode() for report in _REPORTS)
    return dict(
        **result,
        state=state,
        blocking=state in ("regression", "incomplete"),
        findings=findings,
        minimum_relative_loss=_LIMIT,
    )
