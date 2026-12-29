"""Independent checks on delivered contrasts, including unavailable and corrupt cases."""

from __future__ import annotations

import csv
import io
from typing import Any

import pytest

from atr.delivery_review import validate
from atr.delivery_study import analyze
from atr.inference_contract import Decision

_DEFAULT = Decision()
_COLUMNS = "phase round case controls arm passed input cached output elapsed_ms".split()
Table = list[list[Any]]


def _experiment(n: int = 6, *, irregular: bool = True) -> bytes:
    out = io.StringIO(newline="")
    writer = csv.writer(out)
    writer.writerow(_COLUMNS)
    for i in range(n):
        for phase in ("prior", "final"):
            for arm in ("std", "quick", "portable"):
                control = '["public",1]'
                trial = "" if phase == "final" else "01"
                passed = 1
                if irregular:
                    if i == 0 and arm == "portable":
                        control += " "
                    if i == 1 and arm == "quick" and phase == "prior":
                        trial = "1"
                    if (i, phase, arm) in (
                        (2, "prior", "std"),
                        (2, "final", "quick"),
                        (3, "prior", "portable"),
                    ):
                        passed = 0
                x = 50 + i + int(arm == "std") * 21 + int(arm == "portable") * 6
                writer.writerow(
                    [phase, trial, f"t{i}", control, arm, passed, x, 8, 3, f"{x}.000001"]
                )
    return out.getvalue().encode()


def _generated(raw: bytes, mode: str, common: bool = False, decision: Decision = _DEFAULT) -> Table:
    t = analyze(raw, "std", ["quick", "portable"], "final", mode, decision=decision, common=common)
    assert t
    return t


def _review(
    raw: bytes, mode: str, table: Table, common: bool = False, decision: Decision = _DEFAULT
) -> bool | None:
    return validate(
        raw, "std", ["quick", "portable"], "final", mode, table, decision=decision, common=common
    )


@pytest.mark.parametrize("mode", ["costs", "holm"])
@pytest.mark.parametrize("common", [False, True])
def test_review_all_cells_and_full_four_part_support(mode: str, common: bool) -> None:
    raw = _experiment()
    t = _generated(raw, mode, common)
    assert _review(raw, mode, t, common) is True
    assert _review(raw, mode, t, not common) is False
    assert _review(raw, mode, t[:-1], common) is False
    assert _review(raw, mode, [*t[:-1], t[2]], common) is False
    assert _review(raw, mode, [*t, t[1]], common) is False
    for i in (0, 1, 3, len(t) - 1):
        for j, cell in enumerate(t[i]):
            altered = [r.copy() for r in t]
            altered[i][j] = "other" if isinstance(cell, str) else cell + 1
            assert _review(raw, mode, altered, common) is False


def test_uniform_tail_ties_and_exact_threshold() -> None:
    raw = _experiment(7, irregular=False)
    cutoff = Decision.parse("0.03125")
    strict = Decision.parse("0.03125", strict=True)
    t = _generated(raw, "holm", True, cutoff)
    # Seven clusters. Only the original joint orientation is at least this good.
    assert t[1][4:] == [1 / 128, 1 / 128, 1 / 32, 1 / 32, 1]
    assert t[5][4:] == [1 / 64, 1 / 64, 1 / 16, 1 / 16, 0]
    assert _review(raw, "holm", t, True, cutoff) is True
    assert _review(raw, "holm", t, True, strict) is False
    assert _review(raw, "holm", _generated(raw, "holm", True, strict), True, strict) is True
    t[1][-1] = True
    assert _review(raw, "holm", t, True, cutoff) is False


def test_failure_swaps_and_zero_denominators() -> None:
    # Omitting c leaves opposite success directions. Two assignments then
    # have an undefined rate, the other two have well-defined differences.
    raw = (
        ",".join(_COLUMNS)
        + "\n"
        + """final,,a,z,std,1,16,8,1,9
final,,a,z,x,0,4,0,1,5
final,,b,z,std,0,9,0,1,10
final,,b,z,x,1,6,0,1,7
final,,c,z,std,1,1,0,1,2
final,,c,z,x,1,5,0,1,6
"""
    ).encode()
    t = analyze(raw, "std", ["x"], "final", "holm")
    assert t[-1] == ["c", "x", 7 / 19, 7 / 19, 0.5, 0.5, 1.0, 1.0, 0]
    assert validate(raw, "std", ["x"], "final", "holm", t, decision=_DEFAULT) is True
    t[-1][4] = 0.25
    assert validate(raw, "std", ["x"], "final", "holm", t, decision=_DEFAULT) is False


def test_scale_and_boundaries() -> None:
    raw = _experiment(23)
    t = _generated(raw, "holm")
    assert _review(raw, "holm", t) is True
    assert _review(_experiment(25), "holm", t) is None
    for invalid in (
        raw + b"\r\n",
        raw + raw.splitlines(keepends=True)[1],
        raw.replace(b",8,3,", b",99999,3,"),
        raw.replace(b",std,1,", b",std,0,"),
        raw.replace(b",quick,", b",missing,"),
        raw.replace(b",t0,", b",all,"),
    ):
        assert _review(invalid, "holm", t) is None


def test_partial_enumeration_never_certifies_a_correct_table(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw = _experiment(7)
    t = _generated(raw, "holm")
    monkeypatch.setattr("atr.delivery_review._MAX_NODES", 3)
    assert _review(raw, "holm", t) is None
