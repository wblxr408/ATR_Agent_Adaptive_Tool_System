"""Separate post-hoc diagnostics. Never included in the frozen migration score."""

import sqlite3
from pathlib import Path

from scripts.desktop_dev import _read
from scripts.desktop_migration import Fixture, _grade, _queries


def _fixtures() -> dict[str, Fixture]:
    """Inputs and totals fit signed 64 bits. Some proportional products do not."""
    amounts = (
        ("three_models", (4_200_000_001, 4_000_000_000, 1), 3_200_000_000),
        ("asymmetric", (8_000_000_000, 5_000_000_001), 4_700_000_000),
        ("large_ratio", (10_000_000_000, 20_000_000_000), 7_000_000_000),
    )
    fixtures: dict[str, Fixture] = {}
    for label, net, free in amounts:
        rows = tuple(
            ("enterprise", str(i), "tenant", "2026-12-18", f"model-{i}", n, 0, 0, 0, 0, 1)
            for i, n in enumerate(net)
        )
        fixtures[label] = (rows, (), ("tenant", "2026-12-01", "2027-01-01", free))
    return fixtures


def verify(root: Path) -> dict[str, bool]:
    """Compare the static charges SQL to the existing exact Fraction oracle."""
    fixtures = _fixtures()
    checks: dict[str, bool] = dict.fromkeys(fixtures, False)
    try:
        sql = _queries(_read(root, "report.py"))["charges"]
    except (OSError, SyntaxError, ValueError, RecursionError):
        return checks
    for name, fixture in fixtures.items():
        try:
            checks[name] = _grade("charges", sql, fixture)
        except (sqlite3.Error, MemoryError, ValueError, OverflowError):
            continue
    return checks
