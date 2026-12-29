"""The replay must be auditable from the original, unmodified desktop observations."""

import json
from collections import Counter
from pathlib import Path

from scripts.desktop_formula_history import cases


def test_replay_binds_the_visible_labels_and_blind_tail_to_real_measurements():
    grouped = cases()
    assert len(grouped) == 6
    samples = {case["family"]: [] for case in grouped}
    seen = Counter()
    for case in grouped:
        family, stage = case["family"], case["stage"]
        assert len(case["rows"]) == len(case["sources"]) == len(case["labels"])
        assert 1 <= len(case["rows"]) - case["train"] <= 50
        assert case["train"] == (4 if stage == "transfer" else 16)
        samples[family].append(stage)
        for features, expected, proof in zip(
            case["rows"], case["labels"], case["sources"], strict=True
        ):
            raw = Path(__file__).resolve().parents[1] / proof["file"]
            original = json.loads(raw.read_bytes())["rows"][proof["arm"]][proof["row"]]
            turn = original["meter"]["turns"][proof["turn"] - 1]
            assert original["name"] == proof["task"]
            assert original["trial"] == proof["trial"]
            assert proof["task"].endswith("_sci" if stage == "transfer" else "_dev")
            usage = turn["agent_usage" if family == "delegated" else "usage"]
            assert (
                expected == turn["agent_noncached" if family == "delegated" else "uncached_input"]
            )
            assert dict(zip(case["fields"], features, strict=True)) == {
                k: usage[
                    {
                        "incoming": "input_tokens",
                        "cached": "cached_input_tokens",
                        "generated": "output_tokens",
                    }[k]
                ]
                for k in case["fields"]
            }
        seen[family] += len(case["rows"]) + len(case["duplicates"])
    assert seen == {"delegated": 90, "inbound": 90}
    assert list(samples.values()) == [["first", "second", "transfer"]] * 2


def test_renaming_and_row_order_cannot_supply_a_second_vote():
    grouped = cases()
    for family in ("inbound", "delegated"):
        first, second, transfer = [item for item in grouped if item["family"] == family]
        all_rows = [
            tuple(sorted(zip(case["fields"], row, strict=True)))
            for case in (first, second, transfer)
            for row in case["rows"]
        ]
        assert len(set(all_rows)) == len(all_rows)
        assert first["fields"] != second["fields"]
        assert second["fields"] != transfer["fields"]
        assert len(transfer["rows"]) >= 30


def test_repeated_empty_agent_accounts_are_not_treated_as_new_observations():
    item = next(c for c in cases() if c["id"] == "delegated.transfer")
    assert item["rows"].count((0, 0, 0)) == 1
    assert len(item["duplicates"]) == 6
    assert len(item["rows"]) == 36


def test_production_calculation_on_masked_historical_turns():
    from atr.formula_program import execute, synthesize
    from atr.formula_review import verify

    learned = {}
    for item in cases():
        family = item["family"]
        columns = sorted(range(len(item["fields"])), key=item["fields"].__getitem__)
        rows = [tuple(r[i] for i in columns) for r in item["rows"]]
        stop = item["train"]
        program = synthesize(rows[:stop], item["labels"][:stop])
        if item["stage"] == "transfer":
            # A clean installation cannot infer the rule from four observations.
            assert program is None
            program = learned[family]
        else:
            assert program is not None and learned.setdefault(family, program) == program
        actual = execute(program, rows)
        assert verify(program, rows, item["labels"], actual)
        assert actual[stop:] == item["labels"][stop:]
