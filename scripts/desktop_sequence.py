"""Offline checks of archived turn boundaries, separate from frozen study scores."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from scripts import desktop_dev, desktop_repair, desktop_replication, desktop_science

_TASKS = {
    "dev": desktop_dev.task,
    "repair": desktop_repair.task,
    "science": desktop_science.task,
    "replication": desktop_replication.task,
}
_ERRORS = (
    OSError,
    ValueError,
    SyntaxError,
    RecursionError,
    OverflowError,
    MemoryError,
    sqlite3.Error,
)


def _week() -> tuple[list[desktop_dev.Sample], list[desktop_dev.Sample], tuple[str, str, str]]:
    """More than 40 sessions in a group, with both a NULL and the real 'unknown' label."""
    start, end = "2026-12-25T00:00:00+00:00", "2027-01-01T00:00:00+00:00"
    last = "2026-12-31T23:59:59.999999+00:00"
    samples: list[desktop_dev.Sample] = []
    cursors: list[desktop_dev.Sample] = []
    for i in range(43):
        source = f"cli-{i:02}"
        cursors.append((source, 0, "{}", 1))
        samples.append(
            (source, "0:17", "codex", start, "unknown", i * 17, 2 * i, 0, i, 0, int(i > 0))
        )
        if i % 3 == 0:
            samples.append((source, "0:701", "codex", last, None, 8, 4, 0, 1, 0, 1))
    samples.append(("cli-00", "1:17", "codex", end, "unknown", 3000, 0, 0, 60, 0, 1))
    return samples, cursors, ("codex", start, end)


def _month() -> desktop_repair.Fixture:
    """Epoch-prefixed item keys as in usage_probe, and a retry crossing revision 9."""
    prior, start, end = "2026-11-01", "2026-12-01", "2027-01-01"
    rows = (
        ("s", "0:20", "codex", prior, None, 7, 3, 0, 3, 1, 1, prior, 1),
        ("s", "0:61", "codex", start, None, 70, 10, 0, 2, 0, 1, start, 1),
        ("s", "0:75", "codex", start, None, 10, 1, 0, 1, 0, 1, "2026-12-04", 10),
        ("s", "0:75", "codex", start, "legacy", 90, 22, 0, 4, 0, 1, "2026-12-04", 9),
        ("s", "1:20", "codex", start, "unknown", 12, 1, 0, 1, 0, 1, "2026-12-07", 1),
    )
    return rows, ("codex", prior, start, end)


def _queries(name: str, root: Path, turn: int) -> dict[str, str]:
    if name == "dev" and turn >= 2:
        return desktop_dev._queries(desktop_dev._read(root, "usage_probe.py"), turn)
    if name == "repair":
        names = ("models",) if turn == 1 else ("models", "movements")
        return desktop_repair._queries(desktop_dev._read(root, "billing.py"), names)
    return {}


def _retained(name: str, turn: int, prior: Path, current: Path, filename: str) -> bool:
    first, second = (desktop_science._read(root, filename) for root in (prior, current))
    if name == "dev" or (name == "replication" and turn == 3):
        # "Don't change" is stricter than "keep the previous deliverable".
        return first == second

    def document(data: bytes) -> str:
        obj = json.loads(data.decode("utf-8-sig"), object_pairs_hook=desktop_science._unique)
        return json.dumps(obj, sort_keys=True, allow_nan=False)

    return document(first) == document(second)


def _review(
    name: str, folders: list[Path], job: dict[str, Any], turn: int, valid: bool
) -> dict[str, bool]:
    files = job["outputs"][:turn] if name != "repair" else []
    if name == "dev":
        files = ["audit.json"]
    previous = files if name == "dev" else files[:-1]
    if turn == 1:
        previous = []
    if name == "repair":
        extended = ["models", "movements"][:turn]
    elif name == "dev":
        extended = ["cohort", "models"][: turn - 1]
    else:
        extended = []
    checks = {f"accepted_t{turn}": False, f"scope_t{turn}": False}
    checks.update({f"retained_t{turn}_{Path(f).stem}": False for f in previous})
    checks.update({f"extended_t{turn}_{label}": False for label in extended})
    if name == "repair" and turn == 2:
        checks["retained_t2_models"] = False
    if not valid:
        return checks

    root = folders[turn - 1]
    try:
        checks[f"scope_t{turn}"] = {p.name for p in root.iterdir()} == {*job["files"], *files}
        result = job["verify"](root, turn)
        checks[f"accepted_t{turn}"] = bool(result) and all(v is True for v in result.values())
    except _ERRORS:
        pass
    for filename in previous:
        try:
            checks[f"retained_t{turn}_{Path(filename).stem}"] = _retained(
                name, turn, folders[turn - 2], root, filename
            )
        except _ERRORS:
            continue
    if not extended:
        return checks
    try:
        queries = _queries(name, root, turn)
    except _ERRORS:
        return checks
    if name == "repair" and turn == 2:
        try:
            checks["retained_t2_models"] = (
                _queries(name, folders[0], 1)["models"] == queries["models"]
            )
        except _ERRORS:
            pass
    for key, sql in queries.items():
        try:
            checks[f"extended_t{turn}_{key}"] = (
                desktop_dev._grade(sql, _week(), key == "models", turn == 3)
                if name == "dev"
                else desktop_repair._grade(key, sql, _month())
            )
        except _ERRORS:
            continue
    return checks


def verify_sequence(name: str, folders: list[Path]) -> dict[str, bool]:
    """Review ordered, distinct snapshots; never import any submitted application code.

    accepted_t* only restates the original gates. Other fields are supplemental:
    keep them separate from pre-existing scores and from evidence of test execution.
    """
    job = _TASKS[name]()
    count = len(job["prompts"])
    try:
        valid = (
            len(folders) == count
            and all(p.is_dir() and not p.is_symlink() and not p.is_junction() for p in folders)
            and len({p.resolve() for p in folders}) == count
        )
    except (OSError, RuntimeError):
        valid = False
    checks: dict[str, bool] = {}
    for turn in range(1, count + 1):
        checks.update(_review(name, folders, job, turn, valid))
    return checks
