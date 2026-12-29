"""Review generated tools against labels and recompute the unlabelled tail."""

from typing import Any

import pytest

from atr.formula_review import verify


@pytest.mark.parametrize(
    ("op", "results"),
    [
        ("add", [26, -14]),
        ("sub", [18, -20]),
        ("mul", [88, -51]),
        ("floordiv", [5, -6]),
        ("min", [4, -17]),
        ("max", [22, 3]),
    ],
)
def test_composition_rechecks_the_seed_and_both_known_and_predicted_values(
    op: str, results: list[int]
) -> None:
    seed = ["sub", ["mul", ["col", 0], ["col", 1]], ["add", ["col", 2], ["const", 1]]]
    program = ["pipe", seed, op, ["col", 3]]
    rows: list[tuple[int, ...]] = [(7, 5, 12, 4), (3, -4, 4, 3)]
    known = [results[0], None]
    assert verify(program, rows, known, results)
    assert not verify(program, rows, known, [results[0], results[1] + 1])
    assert not verify(program, rows, [results[0] - 1, None], results)
    assert not verify(["pipe", seed, op, ["col", 2]], rows, known, results)


def test_composition_checks_signed_width_at_every_stage_even_before_cancellation() -> None:
    low, high = -(2**127), 2**127 - 1
    seed = ["add", ["mul", ["col", 0], ["const", 1]], ["sub", ["col", 1], ["const", 0]]]
    program = ["pipe", seed, "sub", ["const", 1]]
    assert verify(program, [(high, 0), (low, 1)], [high - 1, None], [high - 1, low])
    assert not verify(program, [(high, 1)], [high], [high])
    assert not verify(program, [(low, 0)], [None], [high])
    div = ["pipe", seed, "floordiv", ["col", 2]]
    assert not verify(div, [(low, 0, -1)], [None], [low])
    assert not verify(div, [(low, 0, 0)], [None], [0])
    assert verify(div, [(low, 0, 1), (high, 0, 1)], [low, None], [low, high])


def test_only_a_single_final_step_on_a_three_operation_feature_seed_is_allowed() -> None:
    col, zero = ["col", 0], ["const", 0]
    short = ["sub", ["add", col, zero], zero]
    seed = ["add", short, zero]
    fixed = ["add", ["sub", zero, zero], ["max", zero, zero]]
    pipe = ["pipe", seed, "add", zero]
    assert verify(pipe, [(0,)], [0], [0])
    for malformed in (
        ["pipe", short, "add", zero],
        ["pipe", ["sub", seed, zero], "add", zero],
        ["pipe", fixed, "add", col],
        ["pipe", pipe, "add", zero],
        ["pipe", ["add", pipe, col], "add", zero],
        ["pipe", seed, "add", pipe],
        ["pipe", seed, "add", ["add", col, zero]],
        ["pipe", seed, "add", ["const", False]],
        ["pipe", seed, "add", ["col", 1]],
        ["pipe", seed, "xor", zero],
        ["pipe", seed, [], zero],
        ["pipe", seed, "add", zero, zero],
        ["add", seed, zero],
        ["add", pipe, zero],
    ):
        assert not verify(malformed, [(0,)], [0], [0])
    pipe[1] = pipe
    assert not verify(pipe, [(0,)], [0], [0])


def test_a_review_checks_unlabelled_predictions_and_labelled_counterexamples() -> None:
    program = ["mul", ["max", ["sub", ["col", 0], ["col", 1]], ["const", 0]], ["col", 2]]
    rows: list[tuple[int, ...]] = [(31, 9, 2), (3, 5, 7), (7, -5, 4)]
    assert verify(program, rows, [44, 0, None], [44, 0, 48])
    assert not verify(program, rows, [44, 0, None], [44, 0, 47])
    assert not verify(program, rows, [44, 1, None], [44, 0, 48])
    assert not verify(program, rows, [44, 1, None], [44, 1, 48])


def test_exact_signed_floor_and_128_bit_cancellation() -> None:
    div = ["floordiv", ["col", 0], ["col", 1]]
    pairs: list[tuple[int, ...]] = [(33, 7), (-33, 7), (33, -7), (-33, -7), (-35, 7), (35, -7)]
    answers = [4, -5, -5, 4, -5, -5]
    assert verify(div, pairs, [*answers], answers)
    assert not verify(div, [(-33, 7)], [-4], [-4])
    assert not verify(div, [(12, 0)], [0], [0])
    assert not verify(div, [(-(2**127), -1)], [2**127], [2**127])
    exact = ["sub", ["mul", ["col", 0], ["col", 1]], ["col", 2]]
    assert verify(exact, [(2**61 + 1, 2**61 - 1, 2**122)], [-1], [-1])
    assert not verify(exact, [(2**63, 2**64, 1)], [2**127 - 1], [2**127 - 1])
    assert verify(["min", ["col", 0], ["col", 1]], [(2**127 - 1, -(2**127))], [None], [-(2**127)])


@pytest.mark.parametrize(
    "program",
    [
        ["col", True],
        ["col", -1],
        ["col", 1],
        ["const", False],
        ["const", 3],
        ["col", 0, 1],
        ["pow", ["col", 0], ["const", 1]],
        ["eval", "1"],
        ["add", ["col", 0]],
        ["add", ["col", 0], 1],
        ["min", [], []],
        [
            "add",
            ["add", ["add", ["add", ["col", 0], ["const", 0]], ["const", 0]], ["const", 0]],
            ["const", 0],
        ],
    ],
)
def test_malformed_or_overbudget_programs_never_pass_by_matching_labels(program: list) -> None:
    assert not verify(program, [(1,)], [1], [1])


def test_nonintegral_inputs_and_irregular_shapes_do_not_enter_review() -> None:
    c = ["col", 0]
    assert not verify(c, [(True,)], [1], [1])
    assert not verify(c, [(1,)], [1], [True])
    assert not verify(c, [(1,)], [True], [1])
    non_integer: Any = 1.0
    assert not verify(c, [(1,)], [non_integer], [1])
    assert not verify(c, [(1, 2**127)], [1], [1])
    assert not verify(c, [(1, 2), (1,)], [1, 1], [1, 1])
    assert not verify(c, [(1, 2, 3, 4, 5)], [1], [1])
    assert not verify(c, [], [], [])
    assert not verify(c, [(1,)], [], [1])
    assert not verify(c, [(1,)], [1], [])
    assert not verify(c, [(1,)] * 4097, [1] * 4097, [1] * 4097)
    assert verify(c, [(1,)] * 4096, [1] * 4096, [1] * 4096)


def test_no_execution_of_user_object_methods_and_bounded_cycles() -> None:
    class Dangerous(int):
        def __eq__(self, other: object) -> bool:
            pytest.fail("untrusted comparison")

    assert not verify(["col", 0], [(Dangerous(1),)], [1], [1])
    assert not verify([Dangerous(1), 1], [(1,)], [1], [1])
    cycle = ["min", ["col", 0]]
    cycle.append(cycle)
    assert not verify(cycle, [(1,)], [1], [1])
