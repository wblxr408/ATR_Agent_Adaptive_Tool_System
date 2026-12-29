"""Pair-level regression detection and expiring, host-only routing guards.

The host grades outputs. This module never asks a model to grade itself and
does not launch a control, read a project file or create another spend record.
"""

from __future__ import annotations

import json
import sqlite3
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from atr import adaptive, adoption
from atr.bottlenecks import diagnose

Row = dict[str, Any]
Pair = tuple[str, int]


@dataclass(frozen=True)
class Evidence:
    """Produced by the local grader outside the routing transaction."""

    control: str
    candidate: str
    files: tuple[bytes, ...] = ()
    scale: str | None = None
    codes: tuple[str, ...] = ()
    full: bool = False
    outputs: dict[str, bytes] | None = None


_ACTIONS = {
    "evidence_gap": "repair_receipts",
    "quality_regression": "repair_correctness",
    "incomplete_delivery": "repair_delivery",
    "scale_regression": "repair_scale",
    "scale_incomplete": "check_scale_inputs",
    "scale_variation": "repeat_interleaved",
    "shared_limit": "expand_capacity",
    "first_overrun": "reduce_first_turn",
    "delivery_overrun": "review_delivery_cost",
    "followup_overrun": "reduce_followup",
    "turn_overrun": "reduce_followup",
    "cache_reversal": "balance_first_cache",
    "agent_reversal": "review_delegation",
    "repeated_operations": "check_repeated_inputs",
    "repeated_contract": "reuse_calculation",
    "command_failures": "inspect_failed_commands",
    "no_operation": "check_coverage",
    "adoption_unknown": "verify_artifact",
    "adoption_unmatched": "inspect_rewrite",
    "adoption_partial": "inspect_rewrite",
    "quality_ceiling": "expand_coverage",
    "elapsed_overrun": "measure_latency",
}
_COST = {"first_overrun", "delivery_overrun", "followup_overrun", "turn_overrun"}
_HARD = {"completion_regression", "quality_regression", "scale_regression"}
_GAPS = {"evidence_gap", "adoption_unknown", "scale_incomplete"}
_NO_CREDIT = _GAPS | {"adoption_unmatched", "adoption_partial", "no_operation"}
_HOLD = (
    _COST
    | _NO_CREDIT
    | {
        "incomplete_delivery",
        "cache_reversal",
        "agent_reversal",
        "workbench_failures",
    }
)


def _overview(entries: list[Row]) -> Row:
    counts = Counter(flag for item in entries for flag in item["flags"])
    actions = list(dict.fromkeys(action for flag, action in _ACTIONS.items() if counts[flag]))
    return dict(counts=dict(sorted(counts.items())), actions=actions)


def audit(off: list[Row], auto: list[Row], verdict: str) -> Row:
    """Do not let one trial hide another, even on the same task."""
    groups: dict[Pair, list[list[Row]]] = {}
    for i, arm in enumerate((off, auto)):
        for row in arm:
            groups.setdefault((row["name"], row["trial"]), [[], []])[i].append(row)
    entries = []
    for (name, trial), (left, right) in sorted(groups.items()):
        info = (
            diagnose(left[0], right[0])
            if len(left) == len(right) == 1
            else dict(trusted=False, flags=["evidence_gap"])
        )
        entries.append(dict(name=name, trial=trial, **info))
    result = dict(pairs=entries)
    return finalize(result, verdict)


def _scale_flags(state: str, codes: tuple[str, ...]) -> list[str]:
    flags = ["scale_" + state] if state in ("incomplete", "regression") else []
    if "variation" in codes:
        flags.append("scale_variation")
    flags.extend(
        k
        for k in (
            "capacity_gain",
            "shared_limit",
            "capacity_loss",
            "vm_regression",
            "sql_regression",
            "wrong_result",
        )
        if k in codes
    )
    return flags


def finalize(report: Row, verdict: str) -> Row:
    entries = report["pairs"]
    # Even a self-solved delivery without a local execution to credit is a
    # measured comparison. Its scale regressions belong in the release gate.
    by_pair = {(r["name"], r["trial"]): r for r in entries}
    for scale in report.get("scale", []):
        item = by_pair[scale["name"], scale["trial"]]
        markers = _scale_flags(scale["state"], tuple(r["code"] for r in scale["findings"]))
        item["flags"] = list(dict.fromkeys([*item["flags"], *markers]))
    report.update(_overview(entries))
    flags = set(report["counts"])
    if flags & _HARD:
        state = "regression"
    elif not entries or flags & _GAPS or verdict == "incomplete":
        state = "incomplete"
    elif flags & _HOLD or verdict != "sample_improved":
        state = "hold"
    else:
        state = "sample_improved"
    report["state"] = state
    return report


def _exists(db: sqlite3.Connection) -> bool:
    return bool(
        db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='review_signals'"
        ).fetchone()
    )


def prune(db: sqlite3.Connection) -> None:
    if _exists(db):
        db.execute("""DELETE FROM review_signals AS s WHERE NOT EXISTS
            (SELECT 1 FROM reviews r WHERE r.route=s.route AND r.control=s.control
             AND r.candidate=s.candidate AND r.at=s.at)""")


def evaluate(
    db: sqlite3.Connection,
    cwd: Path,
    a: str,
    b: str,
    before: Row,
    after: Row,
    evidence: Evidence | None,
    now: float,
) -> Row:
    from atr.marginal import _trace

    result = diagnose(before, after)
    if not result["trusted"]:
        return result
    try:
        steps = _trace(db, b, cwd, after, "", False, now)
    except (ValueError, KeyError, TypeError):
        return dict(trusted=False, flags=["evidence_gap"])
    repeated = len(steps) - len({(s.turn, s.route, s.contract) for s in steps})
    flags = result["flags"]
    result["repeated_contracts"] = repeated
    if repeated:
        flags.append("repeated_contract")
    if evidence is not None and (a, b) != (evidence.control, evidence.candidate):
        return dict(trusted=False, flags=["evidence_gap"])
    if any(s.operation == "split" for s in steps):
        check = adoption.assess(db, b, evidence.files if evidence else (), now)
        result["adoption"] = check
        if check["state"] != "adopted":
            flags.append("adoption_" + str(check["state"]))
    elif evidence is not None and evidence.outputs is not None:
        check = adoption.assess_outputs(db, b, evidence.outputs, now)
        result["adoption"] = check
        if check["state"] != "adopted":
            flags.append("adoption_" + str(check["state"]))
    if evidence and evidence.scale is not None:
        result.update(scale=evidence.scale, full_scale=evidence.full)
        flags.extend(_scale_flags(evidence.scale, evidence.codes))
    return result


def record(
    db: sqlite3.Connection, root: Path, route: str, a: str, b: str, at: float, result: Row
) -> None:
    """Only host-generated numbers and enumerations, anchored to one paid pair."""
    db.execute("""CREATE TABLE IF NOT EXISTS review_signals(
        route TEXT, control TEXT, candidate TEXT PRIMARY KEY, at REAL, project TEXT,
        flags TEXT, strong INTEGER, full INTEGER)""")
    db.execute("CREATE INDEX IF NOT EXISTS signals_by_route ON review_signals(route,at)")
    strong = (
        result["trusted"]
        and result["off_passed"]
        and result["auto_passed"]
        and max(
            result[k]
            for k in ("delivery_delta", "delivery_cold_delta", "parent_delta", "parent_cold_delta")
        )
        < 0
    )
    old = db.execute(
        "SELECT full,flags,strong FROM review_signals WHERE candidate=?", (b,)
    ).fetchone()
    full = result.get("full_scale", False) and result.get("scale") != "incomplete"
    flags = set(result["flags"])
    if old:
        # Merge independent signals even on a quick replay. Only completed
        # checks can fill an evidence gap. A demonstrated loss stays a loss.
        prior = set(json.loads(old[1]))
        if full:
            prior.discard("scale_incomplete")
        if result.get("adoption", {}).get("state") == "adopted":
            prior.discard("adoption_unknown")
        flags.update(prior)
        result["flags"] = sorted(flags)
        full = bool(full or old[0])
        strong = bool(strong or old[2])
        if full == old[0] and flags == set(json.loads(old[1])) and strong == old[2]:
            return
    db.execute(
        """INSERT OR REPLACE INTO review_signals
        SELECT route,control,candidate,at,?,?,?,? FROM reviews
        WHERE route=? AND control=? AND candidate=? AND at=?""",
        (
            adaptive._project(root),
            json.dumps(sorted(flags)),
            int(strong),
            int(full),
            route,
            a,
            b,
            at,
        ),
    )


def history(rows: list[sqlite3.Row]) -> Row:
    """Count the cost of failed attempts in each arm's cost per success."""
    native = sum(x["usable"] for x in rows)
    assisted = sum(x["passed"] for x in rows)
    return dict(
        direct_success=native / len(rows),
        atr_success=assisted / len(rows),
        direct_tokens=sum(x["baseline"] for x in rows) / native if native else None,
        atr_tokens=sum(x["cost"] for x in rows) / assisted if assisted else None,
    )


def guard(db: sqlite3.Connection, rows: list[sqlite3.Row], choice: Row) -> Row:
    """Distinguish repeatable cost losses from cache and delegation effects."""
    if not _exists(db) or not rows:
        return choice
    recent = []
    for row in rows:
        item = db.execute(
            """SELECT flags,strong FROM review_signals
          WHERE route=? AND control=? AND candidate=? AND at=?""",
            (row["route"], row["control"], row["candidate"], row["at"]),
        ).fetchone()
        recent.append(
            (set(json.loads(item["flags"])), bool(item["strong"])) if item else (set(), False)
        )
    if any(f & _HARD for f, _ in recent):
        return dict(choice, state="direct", reason="verified_regression")
    if len(recent) >= 2 and all(bad for _, bad in recent[:2]):
        return dict(choice, state="direct", reason="consecutive_overruns")
    if (
        choice["reason"] == "noncached_cost"
        and rows[0]["route"].startswith("flow:")
        and any("delivery_overrun" in flags and not strong for flags, strong in recent[:2])
    ):
        return dict(choice, state="observe", reason="unconfirmed_cost")
    if choice["state"] in ("approved", "canary"):
        if recent[0][0] & _HOLD:
            return dict(choice, state="observe", reason="pair_needs_review")
        # All attempts still contribute to costs and hard vetoes. A prior
        # unverified delivery cannot supply the savings or the second vote.
        eligible = [
            row for row, (flags, _) in zip(rows, recent, strict=True) if not flags & _NO_CREDIT
        ]
        if len(eligible) < len(rows):
            from atr.local_routing import _has_benefit

            if not eligible or not _has_benefit(history(eligible)):
                return dict(choice, state="observe", reason="pair_needs_review")
            if len(eligible) == 1:
                return dict(choice, state="canary")
    return choice


def summary(db: sqlite3.Connection, now: float) -> Row:
    rows = []
    if _exists(db):
        for r in db.execute(
            """SELECT s.flags FROM review_signals s JOIN reviews r
            ON s.route=r.route AND s.control=r.control AND s.candidate=r.candidate AND s.at=r.at
            WHERE s.project=? AND r.at BETWEEN ? AND ? ORDER BY r.at DESC,r.rowid DESC""",
            (adaptive._project(Path.cwd()), now - adaptive.WINDOW, now),
        ):
            rows.append(dict(flags=json.loads(r[0])))
    return dict(pairs=len(rows), **_overview(rows))
