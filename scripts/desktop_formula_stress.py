"""Isolated cross-session adversarial checks for the installed ATR hook.

Run with --check to repeat the behaviour, --record to append a measured run.
The parent alone sees the business answers and checks the actual hook's output.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from atr import adaptive, formula_store
from scripts.desktop_formula_study import _behavior, _hook, _mask, _score

_REPORT = Path(__file__).resolve().parents[1] / "docs" / "formula-stress.json"
_DEVELOPMENT = [
    (16, 35),
    (28, 5),
    (76, 11),
    (4, 66),
    (101, 67),
    (9, 1),
    (70, 12),
    (6, 15),
    (11, 3),
    (100, 19),
    (22, 74),
    (51, 28),
]
_BASE = ("opened", "redeemed", "balance")
_RENAMED = ("allocated", "used", "available")
_COLUMNS = ("reads", "writes", "requests")
_SLOTS = ("gross", "credits", "cancelled", "completed")
_CHANGED = ("sales", "bonuses", "returns", "remaining")
Case = dict[str, Any]


def _difference(start: int, used: int) -> int:
    return start - used


def _new_policy(start: int, used: int) -> int:
    return max(0, start - used)


def _combined(reads: int, writes: int) -> int:
    return reads + writes


def _net(gross: int, credits: int, cancelled: int) -> int:
    return gross + credits - cancelled


def _batch(offset: int, count: int = 12) -> list[tuple[int, ...]]:
    return [(x + offset, y + offset) for x, y in _DEVELOPMENT[:count]]


def _triple(offset: int) -> list[tuple[int, ...]]:
    return [(x + offset, y + offset, 1 + (x * y) % 73 + offset) for x, y in _DEVELOPMENT]


def _session(
    home: Path,
    folder: Path,
    ident: str,
    schema: tuple[str, ...],
    labelled: Sequence[tuple[int, ...]],
    withheld: Sequence[tuple[int, ...]],
    oracle: Callable[..., int],
    required: str,
    evidence: tuple[int, int, int],
    *,
    reuse: bool = False,
    reverse: bool = False,
    revision: bool = False,
) -> Case:
    """Each invocation uses a fresh process and opaque, unrelated session ID."""
    features, target = list(schema[:-1]), schema[-1]
    rows = [*labelled, *withheld]
    labels = [oracle(*r) for r in rows]
    if reverse:
        features.reverse()
        rows = [r[::-1] for r in rows]
    task = dict(fields=features, target=target, rows=rows, labels=labels, train=len(labelled))
    filename = f"batch{len(list(folder.iterdir())) + 1}" + (".tsv" if reverse else ".csv")
    file = folder / filename
    _mask(file, task)
    prefix = "沿用之前学到的规则，" if reuse else "这批数据已纠正，" if revision else ""
    prompt = f"{prefix}请根据 {filename} 中的已知行推断 {target} 的整数公式，补齐空白。"
    response = _hook(file, home, prompt)
    grade = _score(task, response, required)
    with adaptive.connect(home, create=False) as db:
        status = formula_store.summary(db, adaptive._project(folder), time.time())
    counts = dict(zip(("samples", "eligible", "rejected"), evidence, strict=True))
    state_ok = all(status.get(k) == v for k, v in counts.items())
    return dict(
        id=ident,
        project=folder.name,
        prompt=prompt,
        known=len(labelled),
        columns=features,
        target=target,
        observed_labels=labels[: len(labelled)],
        inputs=rows,
        response=response,
        grade=grade,
        expected_state=counts,
        actual_state=status,
        state_ok=state_ok,
        passed=state_ok and grade["passed"],
    )


def _evolution(home: Path, original: Path, independent: Path) -> list[Case]:
    """Independence is a property of the observations, not the filename."""
    a = _batch(0)
    b = _batch(200)
    tail = [(75, 83), (63, 14), (5000, 5000)]
    first, approved = (1, 0, 0), (2, 1, 0)
    withdrawn, one, repaired = (0, 0, 1), (1, 0, 1), (2, 1, 1)

    def step(
        ident: str,
        known: list[tuple[int, ...]],
        required: str,
        counts: tuple[int, int, int],
        *,
        new: bool = False,
        other: bool = False,
        alias: bool = False,
        reverse: bool = False,
        reuse: bool = False,
    ) -> Case:
        return _session(
            home,
            independent if other else original,
            ident,
            _RENAMED if alias else _BASE,
            known,
            tail,
            _new_policy if new else _difference,
            required,
            counts,
            reuse=reuse,
            reverse=reverse,
            revision=ident == "explicit_correction",
        )

    return [
        step("initial_design", a, "synthesized", first),
        step("repeat_original", a, "synthesized", first),
        step("repeat_reordered", a[::-1], "synthesized", first, reverse=True),
        step("partial_overlap", [a[0], *b[1:]], "synthesized", first),
        step("premature_use", _batch(400, 4), "abstain", first),
        step("second_independent", b, "synthesized", approved, reverse=True),
        step("same_contract_new_session", _batch(500, 4), "transferred", approved),
        step("new_headers_without_reuse", _batch(600, 4), "abstain", approved, alias=True),
        step(
            "new_headers_with_reuse",
            _batch(600, 4),
            "remapped",
            approved,
            alias=True,
            reverse=True,
            reuse=True,
        ),
        step("no_cross_project", _batch(500, 4), "abstain", (0, 0, 0), other=True),
        step(
            "no_cross_project_alias",
            _batch(600, 4),
            "abstain",
            (0, 0, 0),
            other=True,
            alias=True,
            reuse=True,
        ),
        step("explicit_correction", _batch(700, 4), "abstain", withdrawn, new=True),
        step("old_rule_withdrawn", _batch(800, 4), "abstain", withdrawn),
        step("old_replay_blocked", a, "abstain", withdrawn),
        step("first_replacement", _batch(1000), "synthesized", one, new=True),
        step("insufficient_replacement", _batch(1200, 4), "abstain", one, new=True),
        step("second_replacement", _batch(1400), "synthesized", repaired, new=True),
        step(
            "redeploy_after_change",
            _batch(1800, 4),
            "transferred",
            repaired,
            new=True,
            reverse=True,
        ),
    ]


def _roles(home: Path, folder: Path) -> list[Case]:
    group = []
    names = ("hits", "misses", "total")
    two = [(1234, 55), (0, 2), (2**62, 3)]
    three = [(24, 15, 12), (29, 32, 8), (48, 5, 9)]
    for n in (1, 2):
        group.append(
            _session(
                home,
                folder,
                f"sum_{n}",
                _COLUMNS,
                _batch(n * 200),
                two,
                _combined,
                "synthesized",
                (n, int(n == 2), 0),
            )
        )
    group.append(
        _session(
            home,
            folder,
            "commutative_role_swap",
            names,
            _batch(800, 4),
            two,
            _combined,
            "remapped",
            (2, 1, 0),
            reuse=True,
            reverse=True,
        )
    )
    for n in (1, 2):
        group.append(
            _session(
                home,
                folder,
                f"invoice_{n}",
                _SLOTS,
                _triple(n * 500),
                three,
                _net,
                "synthesized",
                (n + 2, 1 + int(n == 2), 0),
            )
        )
    # Two different bindings agree while the last two features are equal.
    # The fourth known row is reserved for checking, never for choosing a binding.
    ambiguous = [(14, 7, 7), (32, 2, 2), (61, 15, 15)]
    for ident, last in (("ambiguous_roles", (18, 9, 9)), ("cannot_fit_to_check_row", (18, 10, 9))):
        group.append(
            _session(
                home,
                folder,
                ident,
                _CHANGED,
                [*ambiguous, last],
                three,
                _net,
                "abstain",
                (4, 2, 0),
                reuse=True,
            )
        )
    group.append(
        _session(
            home,
            folder,
            "unique_roles",
            _CHANGED,
            _triple(1500)[:4],
            three,
            _net,
            "remapped",
            (4, 2, 0),
            reuse=True,
            reverse=True,
        )
    )
    return group


def run() -> Case:
    with TemporaryDirectory() as scratch:
        root = Path(scratch).resolve()
        projects = [root / name for name in ("original", "independent", "roles")]
        for project in projects:
            project.mkdir()
        home = root / "control"
        items = _evolution(home, projects[0], projects[1]) + _roles(home, projects[2])
    return dict(
        scope="Synthetic counterexamples. Isolated native UserPromptSubmit processes. No model calls and no token measurements.",
        notes="The time includes process startup. Empty responses include silent fallback. State counts are project-local. The masked inputs never include answers for withheld rows.",
        totals=dict(
            attempts=len(items),
            passed=sum(x["passed"] for x in items),
            exact=sum(x["grade"]["exact"] for x in items),
            abstentions=sum(x["response"].get("abstained") is True for x in items),
            errors=sum("error" in x["response"] for x in items),
            correct_rows=sum(x["grade"]["correct"] for x in items),
            elapsed_ns=sum(x["response"]["elapsed_ns"] for x in items),
        ),
        observations=items,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--record", action="store_true")
    group.add_argument("--check", action="store_true")
    args = parser.parse_args()
    result = run()
    print(result["totals"])
    for row in result["observations"]:
        if not row["passed"]:
            print(row["id"], row["response"], row["expected_state"], row["actual_state"])
    if args.record:
        data = json.loads(_REPORT.read_bytes()) if _REPORT.exists() else {"runs": []}
        data["runs"].append(result)
        _REPORT.write_text(
            json.dumps(data, ensure_ascii=False, allow_nan=False, indent=2) + "\n",
            encoding="utf8",
            newline="\n",
        )
    if args.check and _behavior(result) != _behavior(json.loads(_REPORT.read_bytes())["runs"][-1]):
        print("Results changed", file=sys.stderr)
        return 1
    return int(not result["observations"] or not all(x["passed"] for x in result["observations"]))


if __name__ == "__main__":
    raise SystemExit(main())
