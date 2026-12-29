"""Replicate the holdout through its public data and delivery contract."""

import csv
import io
from collections import Counter, defaultdict
from fractions import Fraction
from functools import lru_cache
from itertools import combinations

import pytest

from scripts.desktop_holdout import task


def _history():
    return list(csv.DictReader(io.StringIO(task()["files"]["history.csv"].decode())))


def test_history_preserves_incomplete_blocks_failures_and_repeated_cases():
    rows = _history()
    assert Counter(r["phase"] for r in rows) == {"pilot": 61, "final": 36}
    assert sum(int(r["passed"]) == 0 for r in rows) == 10
    auto = [r for r in rows if r["arm"] == "auto"]
    assert any(int(r["input"]) == 0 and int(r["passed"]) == 0 for r in auto)
    assert len({r["controls"] for r in auto if r["case"] == "report"}) == 2


def test_empty_delivery_has_no_numeric_or_decision_credit(tmp_path):
    job = task()
    for name, content in job["files"].items():
        (tmp_path / name).write_bytes(content)
    for i, name in enumerate(job["outputs"], 1):
        (tmp_path / name).write_text("scenario,arm\n", encoding="utf8")
        checks = job["verify"](tmp_path, i)
        assert checks.get("input") and checks.get("scope")
        assert sum(checks.values()) == 2 < len(checks)


def _vector(row):
    raw = int(row["input"]) + int(row["output"])
    return [int(row["passed"]), raw, raw - int(row["cached"]), int(row["elapsed_ms"])]


def _analysis(pairs):
    # Compute per-case moves for a Gray-code walk, using exact rational differences.
    left, right = [0] * 4, [0] * 4
    swaps = defaultdict(lambda: [0] * 4)
    for case, base, alt in pairs:
        for i in range(4):
            left[i] += base[i]
            right[i] += alt[i]
            swaps[case][i] += alt[i] - base[i]
    lc, rc = left[0], right[0]
    costs = [len(pairs), len(swaps), lc, rc]
    costs.extend(1 - Fraction(right[k], rc) / Fraction(left[k], lc) for k in (1, 2, 3))
    rates = costs[-2:]
    observed = [Fraction(left[k], lc) - Fraction(right[k], rc) for k in (2, 3)]
    moves = list(swaps.values())
    total = 1 << len(moves)
    previous = 0
    counts = [0, 0]
    for step in range(total):
        if step:
            code = step ^ (step >> 1)
            delta = code ^ previous
            factor = 1 if delta & code else -1
            for i, change in enumerate(moves[delta.bit_length() - 1]):
                left[i] += change * factor
                right[i] -= change * factor
            previous = code
        for j, k in enumerate((2, 3)):
            counts[j] += Fraction(left[k], left[0]) - Fraction(right[k], right[0]) >= observed[j]
    return costs, [*rates, *(Fraction(n, total) for n in counts)]


def _closed_bonferroni(raw):
    # Closed testing of every intersection independently yields Holm-adjusted p.
    result = []
    for i in range(4):
        candidates = [
            k * min(raw[j] for j in subset)
            for k in range(1, 5)
            for subset in combinations(range(4), k)
            if i in subset
        ]
        result.append(min(1, max(candidates)))
    return result


@lru_cache(maxsize=1)
def _answers():
    arms = ("auto", "present")
    blocks = defaultdict(dict)
    for row in _history():
        blocks[row["phase"], row["round"], row["controls"], row["case"]][row["arm"]] = _vector(row)
    matched = {
        a: [
            (key[0], key[3], d["native"], d[a])
            for key, d in blocks.items()
            if a in d and "native" in d
        ]
        for a in arms
    }
    cases = {name for rows in matched.values() for _, name, *_extra in rows}
    cost_rows, decision_rows = [], []
    for scenario in ["final", "all", *sorted(cases)]:
        results = []
        for a in arms:
            pairs = [
                (k, x, y)
                for phase, k, x, y in matched[a]
                if k != scenario and (scenario != "final" or phase == "final")
            ]
            costs, res = _analysis(pairs)
            results.append((costs, res))
            if scenario in ("final", "all"):
                cost_rows.append([scenario, a, *costs])
        holm = _closed_bonferroni([v for _cost, values in results for v in values[2:]])
        for i, (counts, values) in enumerate(results):
            corrected = holm[2 * i : 2 * i + 2]
            use = (
                counts[3] >= counts[2] and min(values[:2]) > 0 and max(corrected) <= Fraction(1, 20)
            )
            decision_rows.append([scenario, arms[i], *values, *corrected, int(use)])
    return cost_rows, decision_rows


def _delivery(root, turn=2, edit=None):
    job = task()
    for name, content in job["files"].items():
        (root / name).write_bytes(content)
    for i, name in enumerate(job["outputs"][:turn]):
        rows = [list(r) for r in _answers()[i]]
        if edit:
            edit(i, rows)
        with (root / name).open("w", encoding="utf-8-sig", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(["组别", "路径", *[f"指标 {j}" for j in range(7)]])
            for row in reversed(rows):
                writer.writerow(
                    [format(float(v), ".6f") if isinstance(v, Fraction) else v for v in row]
                )
    return job["verify"](root, turn)


@pytest.mark.parametrize("turn", [1, 2])
def test_replicated_findings_pass_with_flexible_headers_and_order(tmp_path, turn):
    scores = _delivery(tmp_path, turn)
    assert len(scores) == (31 if turn == 1 else 242)
    assert all(scores.values()), [k for k, v in scores.items() if not v]


@pytest.mark.parametrize(
    ("index", "scenario", "arm", "col", "wrong"),
    [
        (0, "all", "auto", 2, 15),
        (0, "all", "auto", 3, 24),
        (0, "all", "auto", 4, 24),
        (0, "all", "present", 7, 0.686759),
        (0, "final", "present", 7, 0.057555),
        (1, "report", "auto", 8, 1),
        (1, "short", "present", 7, 0.000488),
        (1, "maximum", "present", 8, 1),
        (1, "all", "auto", 6, 0.000122),
        (1, "all", "present", 4, float("nan")),
        (1, "final", "auto", 4, 0.000488),
        (1, "cell", "auto", 2, 0.884555),
        (1, "report", "present", 7, 0.000977),
    ],
)
def test_real_counterexamples_are_scored_after_follow_up(
    tmp_path, index, scenario, arm, col, wrong
):
    def edit(i, rows):
        if i == index:
            row = next(r for r in rows if r[:2] == [scenario, arm])
            row[col] = wrong

    scores = _delivery(tmp_path, edit=edit)
    assert len(scores) == 242 and sum(scores.values()) == 241


@pytest.mark.parametrize("mode", ["duplicate", "missing", "extra", "wrong_width"])
def test_incomplete_or_ambiguous_rows_are_rejected(tmp_path, mode):
    def edit(i, rows):
        if i == 1:
            if mode == "duplicate":
                rows.append(rows[0])
            elif mode == "missing":
                del rows[0]
            elif mode == "extra":
                rows.append(["extra", *rows[0][1:]])
            else:
                rows[0].append(42)

    scores = _delivery(tmp_path, edit=edit)
    assert scores["costs.csv.rows"] and not scores["decision.csv.rows"]


def test_prior_delivery_and_source_are_still_checked(tmp_path):
    _delivery(tmp_path)
    (tmp_path / "history.csv").write_bytes(b"")
    (tmp_path / "costs.csv").write_bytes(b"not a table")
    (tmp_path / "extra.py").write_bytes(b"raise RuntimeError")
    results = task()["verify"](tmp_path, 2)
    assert results["decision.csv.rows"] and not results["costs.csv.rows"]
    assert not results["input"] and not results["scope"]
