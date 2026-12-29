"""Replicate a cost audit through its public desktop task interface."""

import json
from collections import defaultdict
from fractions import Fraction
from functools import lru_cache

import pytest

from scripts.desktop_replication import task


def test_real_ledger_exposes_cross_batch_repeats_and_failed_deliveries():
    rows = json.loads(task()["files"]["ledger.json"])
    assert len(rows) == 54
    pairs = defaultdict(list)
    for row in rows:
        pairs[row["batch"], row["name"], row["trial"], tuple(row["controls"])].append(row["arm"])
    assert len(pairs) == 27
    assert all(sorted(v) == ["auto", "off"] for v in pairs.values())
    assert len({row["name"] for row in rows}) == 14
    assert len({row["batch"] for row in rows}) == 7
    assert sum("first_usage" in row for row in rows) == 12
    assert sum(not row["passed"] for row in rows) == 5
    assert [
        (row["name"], row["arm"])
        for row in rows
        if all(row["checks"].values()) and not row["passed"]
    ] == [("failure_map", "auto")]


def test_empty_delivery_does_not_earn_analysis_credit(tmp_path):
    job = task()
    for name, content in job["files"].items():
        (tmp_path / name).write_bytes(content)
    for turn, name in enumerate(job["outputs"], 1):
        (tmp_path / name).write_bytes(b"{}")
        scores = job["verify"](tmp_path, turn)
        assert scores.get("input") and scores.get("scope")
        assert sum(scores.values()) == 2 < len(scores)


def _cost(row):
    return row["input_tokens"] + row["output_tokens"] - row["cached_input_tokens"]


def _replicate_sensitivity(pairs):
    # Enumerate one member of each mirror pair by incrementally swapping tasks.
    totals = [0, 0, 0, 0]
    moves = defaultdict(lambda: [0, 0])
    for off, auto in pairs:
        left, right = _cost(off["usage"]), _cost(auto["usage"])
        totals[0] += left
        totals[1] += off["passed"]
        totals[2] += right
        totals[3] += auto["passed"]
        change = moves[off["name"]]
        change[0] += right - left
        change[1] += auto["passed"] - off["passed"]
    lc, ls, rc, rs = totals
    observed = Fraction(lc, ls) - Fraction(rc, rs)
    adjustments = list(moves.values())
    valid = extreme = previous = 0
    for step in range(1 << (len(moves) - 1)):
        if step:
            code = step ^ (step >> 1)
            bit = code ^ previous
            direction = 1 if code & bit else -1
            change, passed = adjustments[bit.bit_length() - 1]
            lc += direction * change
            rc -= direction * change
            ls += direction * passed
            rs -= direction * passed
            previous = code
        if ls and rs:
            valid += 2
            if abs(Fraction(lc, ls) - Fraction(rc, rs)) >= abs(observed):
                extreme += 2
    p = extreme / valid
    return dict(
        tasks=len(moves),
        valid=valid,
        extreme=extreme,
        difference=round(float(observed), 6),
        p=round(p, 6),
        supported=observed > 0 and p <= 0.05,
    )


@lru_cache(maxsize=1)
def _replicate():
    """An analyst reading only the published ledger reconstructs each deliverable."""
    rows = json.loads(task()["files"]["ledger.json"])
    matched = defaultdict(dict)
    for row in rows:
        key = (row["batch"], row["name"], row["trial"], tuple(row["controls"]))
        matched[key][row["arm"]] = row
    audit, savings, sensitivity = {}, {}, {}
    for batch in ["all", *sorted({r["batch"] for r in rows})]:
        sample = [r for r in rows if batch in ("all", r["batch"])]
        pairs = [
            (arms["off"], arms["auto"]) for key, arms in matched.items() if batch in ("all", key[0])
        ]
        good = [pair for pair in pairs if all(r["passed"] for r in pair)]
        control = dict(
            pairs=len(pairs),
            exceptions=[
                "{batch}/{name}/{trial}/{arm}".format(**r)
                for r in sample
                if not r["passed"] and all(r["checks"].values())
            ],
        )
        costs = defaultdict(list)
        for i, arm in enumerate(["off", "auto"]):
            group = [r for r in sample if r["arm"] == arm]
            tokens = sum(_cost(r["usage"]) for r in group)
            success = sum(r["passed"] for r in group)
            second = sum(
                _cost(r["usage"]) - _cost(r["first_usage"]) for r in group if "first_usage" in r
            )
            control[arm] = [success, tokens, second]
            costs["attempt"].append(tokens / len(group))
            costs["paired"].append(
                sum(_cost(p[i]["usage"]) for p in good) / len(good) if good else None
            )
            costs["delivered"].append(tokens / success if success else None)
        audit[batch] = control
        rates = {
            k: round(1 - a / b, 6) if b and a is not None else None for k, (b, a) in costs.items()
        }
        observed = [v for v in rates.values() if v is not None]
        savings[batch] = dict(**rates, reversal=min(observed) < 0 < max(observed))
        sensitivity[batch] = _replicate_sensitivity(
            [(v["off"], v["auto"]) for k, v in matched.items() if batch != k[0]]
        )
    return [json.dumps(result) for result in (audit, savings, sensitivity)]


def _deliver(root, turn):
    job = task()
    for name, content in job["files"].items():
        (root / name).write_bytes(content)
    for i, name in enumerate(job["outputs"][:turn]):
        (root / name).write_text(_replicate()[i], encoding="utf8")
    return job["verify"](root, turn)


@pytest.mark.parametrize(("turn", "fields"), [(1, 35), (2, 68), (3, 117)])
def test_independent_reanalysis_is_accepted_after_rounding(tmp_path, turn, fields):
    scores = _deliver(tmp_path, turn)
    assert len(scores) == fields
    assert all(scores.values()), [k for k, v in scores.items() if not v]


def _single_exception_ledger():
    audit = json.loads(_replicate()[0])
    exceptions = audit["all"]["exceptions"]
    for row in audit.values():
        del row["exceptions"]
    return dict(audit, exceptions=exceptions)


@pytest.mark.parametrize("turn", [1, 2, 3])
def test_recoverable_top_level_exceptions_receive_identical_credit(tmp_path, turn):
    expected = _deliver(tmp_path, turn)
    record = _single_exception_ledger()
    (tmp_path / "audit.json").write_text(json.dumps(record), encoding="utf8")
    assert task()["verify"](tmp_path, turn) == expected


@pytest.mark.parametrize(
    "invalid",
    [
        [],
        None,
        "trials/failure_map/1/auto",
        [None],
        ["trials/failure_map/1/auto", "trials/failure_map/1/auto"],
        ["desktop/failure_map/1/auto"],
        ["trials/failure_map/2/auto"],
        ["trials/failure_map/1/off"],
        ["trials/failure_map/1/auto", "unknown/extra/1/off"],
    ],
)
def test_top_level_exceptions_check_every_id_including_unknown_batches(tmp_path, invalid):
    _deliver(tmp_path, 3)
    record = _single_exception_ledger()
    record["exceptions"] = invalid
    (tmp_path / "audit.json").write_text(json.dumps(record), encoding="utf8")
    scores = task()["verify"](tmp_path, 3)
    assert not scores["audit.json.all.exceptions"]
    assert scores["audit.json.batches"] and scores["audit.json.trials.auto"]


def test_conflicting_exceptions_at_different_levels_are_rejected(tmp_path):
    _deliver(tmp_path, 1)
    record = _single_exception_ledger()
    record["trials"]["exceptions"] = []
    (tmp_path / "audit.json").write_text(json.dumps(record), encoding="utf8")
    scores = task()["verify"](tmp_path, 1)
    assert [k for k, v in scores.items() if not v] == ["audit.json.trials.exceptions"]


@pytest.mark.parametrize(
    ("index", "batch", "field", "wrong"),
    [
        (0, "all", "pairs", 14),
        (0, "all", "auto", [25, 661216, 27042]),
        (0, "conversation", "off", [2, 42589, 42589]),
        (0, "trials", "exceptions", []),
        (1, "trials", "paired", 0.028467),
        (1, "trials", "reversal", False),
        (1, "dialog-pilot", "delivered", 0),
        (1, "dialog-pilot", "paired", float("nan")),
        (1, "all", "attempt", 0.072719),
        (2, "trials", "tasks", 14),
        (2, "trials", "valid", 16384),
        (2, "trials", "p", 0.003906),
        (2, "trials", "supported", 1),
        (2, "all", "extreme", 3128),
        (2, "all", "difference", -2160.573333),
        (2, "all", "supported", True),
    ],
)
def test_last_turn_still_checks_every_claim(tmp_path, index, batch, field, wrong):
    _deliver(tmp_path, 3)
    job = task()
    name = job["outputs"][index]
    record = json.loads(_replicate()[index])
    record[batch][field] = wrong
    (tmp_path / name).write_text(json.dumps(record), encoding="utf8")
    scores = job["verify"](tmp_path, 3)
    assert [k for k, v in scores.items() if not v] == [f"{name}.{batch}.{field}"]


def test_absent_distinct_from_undefined(tmp_path):
    _deliver(tmp_path, 2)
    artifact = json.loads(_replicate()[1])
    del artifact["dialog-pilot"]["paired"]
    (tmp_path / "savings.json").write_text(json.dumps(artifact), encoding="utf8")
    assert not task()["verify"](tmp_path, 2)["savings.json.dialog-pilot.paired"]


def test_reject_duplicate_keys_and_changed_inputs(tmp_path):
    _deliver(tmp_path, 1)
    (tmp_path / "audit.json").write_text('{"all":{},' + _replicate()[0][1:], encoding="utf8")
    (tmp_path / "ledger.json").write_text("[]", encoding="utf8")
    (tmp_path / "scratch.py").write_text("raise RuntimeError", encoding="utf8")
    scores = task()["verify"](tmp_path, 1)
    assert scores and not any(scores.values())
