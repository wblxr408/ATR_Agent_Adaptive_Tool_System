"""Fit from labelled examples and check output on separate, previously unseen records."""

import json

import pytest

from atr import formula_program
from atr.formula_program import execute, synthesize, validate

ROWS = [
    (14, 4, 3),
    (3, 8, 5),
    (17, 2, 1),
    (9, 7, 6),
    (101, 30, 10),
    (8, 19, 3),
    (31, 8, 4),
    (13, 6, 2),
    (42, 42, 9),
    (6, 9, 4),
    (30, 13, 6),
    (4, 6, 2),
]
UNSEEN = [(24, 6, 2), (1, 3, 7), (5, 5, 4), (2**62, 5, 11)]


@pytest.mark.parametrize(
    "labels, expected",
    [
        ([30, -25, 15, 12, 710, -33, 92, 14, 0, -12, 102, -4], [36, -14, 0, (2**62 - 5) * 11]),
        ([6, 2, 19, 2, 13, 9, 9, 9, 9, 3, 7, 5], [15, 0, 2, (2**62 + 5) // 11]),
    ],
)
def test_synthesize_reusable_program(labels, expected):
    program = synthesize(ROWS, labels)
    assert program is not None
    assert execute(json.loads(json.dumps(program)), UNSEEN) == expected
    assert synthesize(ROWS, labels, exclude=[program]) is None


def test_unknown_sign_requires_evidence_for_placement_of_zero_clamp():
    labels = [30, 0, 15, 12, 710, 0, 92, 14, 0, 0, 102, 0]
    # With only positive rates, max(d,0)*r and max(d*r,0) are indistinguishable.
    assert synthesize(ROWS, labels) is None
    program = synthesize([(31, 7, -5), *ROWS], [-120, *labels])
    assert program is not None
    assert execute(program, UNSEEN + [(8, 2, -4)]) == [36, 0, 0, (2**62 - 5) * 11, -24]
    assert synthesize([(31, 7, -5), *ROWS], [-120, *labels], exclude=[program]) is None


def test_a_failed_program_cannot_be_revived_by_an_equivalent_wrapper():
    excluded = ["add", ["col", 0], ["const", 1]]
    assert synthesize([(v,) for v in range(6)], [1, 2, 3, 4, 5, 6], exclude=[excluded]) is None


def test_excluding_a_nonminimal_rule_never_resolves_a_tie_without_counterevidence():
    alias = ["max", ["col", 0], ["col", 1]]
    assert synthesize([(i, i) for i in range(8)], list(range(8)), exclude=[alias]) is None


def test_same_literal_can_define_a_percentage_scale_in_two_positions():
    invoices = [
        (23, 3),
        (103, 21),
        (97, 52),
        (312, 6),
        (98, 2),
        (960, 69),
        (1000, 44),
        (113, 81),
        (81, 7),
        (111, 99),
    ]
    values = [22, 81, 46, 293, 96, 297, 560, 21, 75, 1]
    program = synthesize(invoices, values)
    assert program is not None
    assert execute(program, [(88, 0), (132, 25), (999, 97), (55, 100)]) == [88, 99, 29, 0]


def test_negating_numerator_and_divisor_together_does_not_create_an_ambiguity():
    entries = [
        (90, 10, 7, 3),
        (58, 13, 12, 7),
        (42, 12, 25, 19),
        (89, 110, 8, 5),
        (32, 80, 4, 7),
        (1, 41, 3, 6),
        (100, 100, 7, 1),
        (5, 37, 1, 8),
        (87, 21, 18, 7),
        (70, 31, 51, 34),
    ]
    program = synthesize(entries, [20, 9, 5, -7, 16, 13, 0, 4, 6, 2])
    assert program is not None
    assert execute(program, [(110, 30, 6, 9), (101, 5, 21, 13)]) == [-27, 12]


def test_holdout_cannot_be_used_to_search_and_repair_an_incorrect_formula():
    values = [30, -25, 15, 12, 710, -33, 92, 14, 0, -12, 102, -4]
    values[-1] += 1
    assert synthesize(ROWS, values) is None


def test_indistinguishable_rules_and_duplicate_examples_do_not_qualify():
    tied = [(i, i, 10 - i) for i in range(1, 9)]
    assert synthesize(tied, [i * (10 - i) for i in range(1, 9)]) is None
    assert synthesize(ROWS[:3] * 10, [30, -25, 15] * 10) is None
    assert synthesize(ROWS + [ROWS[0]], [a - b for a, b, _ in ROWS] + [12]) is None


def test_rejection_of_prior_wrong_rule_does_not_prevent_correction():
    active = [["sub", ["col", 0], ["col", 1]]]
    program = synthesize(ROWS, [10, 0, 15, 2, 71, 0, 23, 7, 0, 0, 17, 0], exclude=active)
    assert program is not None
    assert execute(program, UNSEEN[:3]) == [18, 0, 0]


@pytest.mark.parametrize(
    "program",
    [
        ["col", True],
        ["col", -1],
        ["col", 4],
        ["const", -1],
        ["const", False],
        ["const", 42],
        ["col", 0, 1],
        ["call", ["col", 0], ["col", 0]],
        ["add", ["col", 2], "0"],
        ["sub", ["col", 0]],
        [],
        "x + 1",
        [
            "mul",
            ["col", 0],
            ["add", ["col", 1], ["max", ["const", 0], ["min", ["col", 1], ["col", 2]]]],
        ],
    ],
)
def test_malformed_or_unbounded_programs_rejected(program):
    with pytest.raises(ValueError):
        validate(program)
    with pytest.raises(ValueError):
        execute(program, ROWS)


def test_reject_unsafe_execution_even_if_final_answer_would_fit():
    twice = ["mul", ["col", 0], ["const", 2]]
    with pytest.raises(ValueError):
        execute(["sub", twice, twice], [(2**126,)])
    with pytest.raises(ValueError):
        execute(["floordiv", ["col", 0], ["col", 1]], [(3, 0)])
    with pytest.raises(ValueError):
        execute(["col", 1], [(1,)])
    with pytest.raises(ValueError):
        execute(["col", 0], [(1,)] * 4097)
    with pytest.raises(ValueError):
        execute(["col", 0], [(True,)])


# The earlier billing tool charged the positive quantity times a signed rate.
SEED = ["mul", ["max", ["sub", ["col", 0], ["col", 1]], ["const", 0]], ["col", 2]]
OLD = [30, 0, 15, 12, 710, 0, 92, 14, 0, 0, 102, 0]
FEES = [40, 10, 25, 22, 720, 10, 102, 24, 10, 10, 112, 10]
FEE_TOOL = ["pipe", SEED, "add", ["const", 10]]


def test_an_actually_synthesized_tool_can_gain_a_fee_without_widening_ordinary_search():
    rows = [(31, 7, -5), *ROWS]
    original = synthesize(rows, [-120, *OLD])
    assert original is not None
    revised = [-110, *FEES]
    assert synthesize(rows, revised, exclude=[original]) is None
    evolved = formula_program.evolve(rows, revised, seeds=[original], exclude=[original])
    assert evolved == ["pipe", original, "add", ["const", 10]]
    assert execute(evolved, [(12, 6, -8), (9, 13, -3), (190, 15, 5)]) == [-38, 10, 885]


@pytest.mark.parametrize(
    "op,leaf,labels,unseen",
    [
        ("add", ["const", 10], FEES, [46, 10, -11]),
        ("sub", ["col", 1], [26, -8, 13, 5, 680, -19, 84, 8, -42, -9, 89, -6], [30, -3, -23]),
        ("mul", ["col", 0], [420, 0, 255, 108, 71710, 0, 2852, 182, 0, 0, 3060, 0], [864, 0, -189]),
        ("floordiv", ["const", 2], [15, 0, 7, 6, 355, 0, 46, 7, 0, 0, 51, 0], [18, 0, -11]),
        ("min", ["const", 10], [10, 0, 10, 10, 10, 0, 10, 10, 0, 0, 10, 0], [10, 0, -21]),
        ("max", ["col", 2], [30, 5, 15, 12, 710, 3, 92, 14, 9, 4, 102, 2], [36, 7, -3]),
    ],
)
def test_evolve_reuses_old_calculation_and_predicts_new_rows(op, leaf, labels, unseen):
    prior = json.loads(json.dumps(SEED))
    program = formula_program.evolve(ROWS, labels, seeds=[prior], exclude=[prior])
    assert program == ["pipe", SEED, op, leaf]
    assert execute(json.loads(json.dumps(program)), [*UNSEEN[:2], (9, 2, -3)]) == unseen
    assert execute(prior, ROWS) == OLD


def test_evolution_checks_training_ambiguity_before_seeing_the_suffix():
    # A new fourth column equals the fixed fee only in training.
    rows = [(*row, 10 if i < 9 else i + 20) for i, row in enumerate(ROWS)]
    assert formula_program.evolve(rows, FEES, seeds=[SEED], exclude=[]) is None
    for i in (9, 10, 11):
        corrupt = FEES.copy()
        corrupt[i] += 1
        assert formula_program.evolve(ROWS, corrupt, seeds=[SEED], exclude=[]) is None


def test_held_out_contradiction_alone_cannot_replace_an_excluded_formula():
    rows = [(*row, FEES[i] + 1 if i < 9 else 0) for i, row in enumerate(ROWS)]
    assert formula_program.evolve(rows, FEES, seeds=[SEED] * 8, exclude=[]) == FEE_TOOL
    banned = ["sub", ["col", 3], ["const", 1]]
    assert formula_program.evolve(rows, FEES, seeds=[SEED], exclude=[banned]) is None


def test_two_real_training_changes_required_without_counting_replays_or_holdout():
    # The cap of 100 affects just one training row, plus a second in holdout.
    capped = [30, 0, 15, 12, 100, 0, 92, 14, 0, 0, 100, 0]
    assert formula_program.evolve(ROWS, capped, seeds=[SEED], exclude=[]) is None
    assert (
        formula_program.evolve([ROWS[4], *ROWS], [100, *capped], seeds=[SEED], exclude=[]) is None
    )
    assert formula_program.evolve(ROWS, OLD, seeds=[SEED], exclude=[]) is None
    assert formula_program.evolve(ROWS, [0] * 12, seeds=[SEED], exclude=[]) is None
    assert formula_program.evolve(ROWS[:11] * 2, FEES[:11] * 2, seeds=[SEED], exclude=[]) is None
    assert formula_program.evolve([*ROWS, ROWS[0]], [*FEES, 0], seeds=[SEED], exclude=[]) is None
    assert formula_program.evolve(ROWS, FEES, seeds=[SEED] * 9, exclude=[]) is None
    assert formula_program.evolve(ROWS, FEES, seeds=[], exclude=[]) is None
    assert formula_program.evolve(ROWS, FEES, seeds=[["col", 1]], exclude=[]) is None
    assert formula_program.evolve(ROWS, FEES, seeds=[SEED, ["bad"]], exclude=[]) is None


def test_a_prior_tool_may_be_extended_once_and_rejected_behaviour_cannot_return():
    other = ["mul", SEED[2], SEED[1]]
    rejected = ["pipe", other, "add", ["const", 10]]
    assert formula_program.evolve(ROWS, FEES, seeds=[SEED, other], exclude=[]) == FEE_TOOL
    assert formula_program.evolve(ROWS, FEES, seeds=[SEED], exclude=[rejected]) is None
    assert formula_program.evolve(ROWS, FEES, seeds=[FEE_TOOL], exclude=[]) is None
    assert synthesize(ROWS, FEES, exclude=[FEE_TOOL]) is None
    simple = synthesize(ROWS, [a - b for a, b, _ in ROWS], exclude=[FEE_TOOL])
    assert simple is not None and execute(simple, UNSEEN[:3]) == [18, -2, 0]


@pytest.mark.parametrize(
    "invalid",
    [
        ["pipe", SEED[1], "add", ["const", 10]],
        ["pipe", FEE_TOOL, "add", ["const", 10]],
        ["pipe", SEED, "add", SEED[1]],
        ["pipe", SEED, "call", ["col", 0]],
        ["pipe", SEED, [], ["col", 0]],
        ["pipe", SEED, "add", ["const", 42]],
        ["pipe", SEED, "add", ["col", True]],
        ["pipe", SEED, "sub", ["col", 1], "ignored"],
        ["add", SEED, ["const", 10]],
        ["sub", FEE_TOOL, ["col", 0]],
        [
            "pipe",
            ["mul", ["sub", ["const", 2], ["const", 1]], ["add", ["const", 1], ["const", 10]]],
            "add",
            ["col", 1],
        ],
    ],
)
def test_only_single_postprocessing_of_a_three_operation_tool_is_permitted(invalid):
    with pytest.raises(ValueError):
        validate(invalid)
    with pytest.raises(ValueError):
        execute(invalid, ROWS)


def test_pipeline_checks_each_intermediate_integer_and_zero_divisor():
    validate(FEE_TOOL)
    with pytest.raises(ValueError):
        execute(FEE_TOOL, [(2**127 - 1, 0, 1)])
    with pytest.raises(ValueError):
        execute(["pipe", SEED, "floordiv", ["col", 1]], [(5, 0, 1)])
    with pytest.raises(ValueError):
        execute(["pipe", SEED, "mul", ["const", 0]], [(2**126, 0, 2)])
