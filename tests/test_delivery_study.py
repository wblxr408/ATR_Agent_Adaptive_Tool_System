"""Consumer expectations for multi-arm experiment ledgers."""

import pytest

from atr.delivery_study import analyze

HEADER = "phase,round,case,controls,arm,passed,input,cached,output,elapsed_ms\n"
UNBALANCED = (
    HEADER
    + """active,,alpha,x,old,1,15,10,5,8
active,,alpha,x,blue,1,6,3,2,6
active,,alpha,x,red,1,30,0,10,4
active,,beta,x,old,1,7,0,3,2
active,,beta,x,blue,0,0,0,0,0
active,,beta,y,red,1,4,0,0,8
trial,,alpha,x,old,1,15,0,0,8
trial,,alpha,x,red,0,1,0,0,10
trial,,alpha,x,blue,1,20,0,0,2
"""
).encode()


def test_attempts_are_matched_per_arm_before_pooling():
    results = analyze(UNBALANCED, "old", ["red", "blue"], "active", "costs")
    assert results[1:] == [
        ["active", "red", 1, 1, 1, 1, -1, -3, 0.5],
        ["active", "blue", 2, 2, 2, 1, 7 / 15, 0.5, -0.2],
        ["all", "red", 2, 1, 2, 1, -47 / 35, -57 / 25, -0.75],
        ["all", "blue", 3, 2, 3, 2, 1 / 15, -1 / 14, 1 / 3],
    ]


def experiment(first, second, third, fourth):
    rows = []
    for i, (a, b, c, d) in enumerate(zip(first, second, third, fourth, strict=True)):
        for arm, cost, time in [("base", 20, 20), ("r", 20 - a, 20 - b), ("b", 20 - c, 20 - d)]:
            rows.append(f"active,once,T{i},x,{arm},1,{cost},0,0,{time}.125\n")
    return (HEADER + "".join(rows)).encode()


def test_family_threshold_changes_after_dropping_one_case():
    raw = experiment(*([[1] * 7] * 4))
    evidence = analyze(raw, "base", ["r", "b"], "active", "holm")
    assert len(evidence) == 19
    for row in evidence[1:]:
        if row[0] in ["active", "all"]:
            assert row[4:] == [1 / 128, 1 / 128, 1 / 32, 1 / 32, 1]
        else:
            assert row[4:] == [1 / 64, 1 / 64, 1 / 16, 1 / 16, 0]


def test_exact_ties_and_holm_running_maximum():
    raw = experiment([1] * 4, [1, 1, 0, 0], [1, 1, 1, 0], [-1, 1, 1, 1])
    evidence = analyze(raw, "base", ["r", "b"], "active", "holm")
    assert evidence[1][4:] == [1 / 16, 1 / 4, 1 / 4, 1 / 2, 0]
    assert evidence[2][4:] == [1 / 8, 5 / 16, 3 / 8, 1 / 2, 0]


def test_exchanging_failures_recomputes_denominators_across_repeated_phases():
    rows = """A,x,base,1,10,0,0,10
A,x,r,0,1,0,0,1
B,x,base,1,30,0,0,30
B,x,r,1,35,0,0,35
C,x,base,0,40,0,0,40
C,x,r,1,5,0,0,5"""
    raw = (
        HEADER
        + "".join(f"{stage},,{row}\n" for stage in ["test", "train"] for row in rows.splitlines())
    ).encode()
    result = analyze(raw, "base", ["r"], "test", "holm")
    # Swapping no case, A alone, B alone or A+B attains the observed difference.
    # Simultaneous exchange of the repeated phases leaves this 4/8 unchanged.
    for row in result[1:3]:
        assert row[2:] == [39 / 80, 39 / 80, 0.5, 0.5, 1, 1, 0]
    # Without B the two mixed directions have no successes on one of the arms.
    assert result[4] == ["B", "r", 44 / 50, 44 / 50, 0.5, 0.5, 1, 1, 0]


def test_distinct_intersections_and_shared_case_omission():
    raw = experiment(*([[1] * 8] * 4)).decode()
    raw = raw.replace("T0,x,b,", "T0,y,b,")
    result = analyze(raw.encode(), "base", ["b", "r"], "active", "holm")
    assert result[1][4:6] == [1 / 128, 1 / 128]
    assert result[2][4:6] == [1 / 256, 1 / 256]
    assert result[5][0:2] == ["T0", "b"]
    assert result[5][4:6] == result[6][4:6] == [1 / 128, 1 / 128]


def test_four_arms_large_joint_exchange_and_nested_limits():
    raw = experiment(*([[1] * 20] * 4))
    lines = raw.splitlines(keepends=True)
    records = raw + b"".join(
        line.replace(b",r,", arm) for arm in [b",v3,", b",v4,"] for line in lines if b",r," in line
    )
    result = analyze(records, "base", ["r", "b", "v3", "v4"], "active", "holm")
    assert len(result) == 89
    assert result[1][4:] == [2**-20, 2**-20, 2**-17, 2**-17, 1]
    assert not analyze(experiment(*([[1] * 25] * 4)), "base", ["r", "b"], "active", "holm")


@pytest.mark.parametrize(
    "bad", [b"=run", b"@load", b"+url", b"-1", b"private_key", b"ghp_" + b"x" * 24]
)
def test_unsafe_labels_never_reach_a_spreadsheet(bad):
    assert not analyze(UNBALANCED.replace(b"alpha", bad), "old", ["red"], "active", "costs")


@pytest.mark.parametrize(
    "bad",
    [
        UNBALANCED + UNBALANCED.splitlines(keepends=True)[1],
        UNBALANCED.replace(b"15,10", b"15,17"),
        UNBALANCED.replace(b",8\n", b",NaN\n"),
        UNBALANCED.replace(b",8\n", b",-1\n"),
        UNBALANCED.replace(b"red,1", b"red,0"),
        UNBALANCED.replace(b"passed,", b"input,"),
        UNBALANCED[:120],
    ],
)
def test_no_invented_denominators_or_partial_outputs(bad):
    assert not analyze(bad, "old", ["red", "blue"], "active", "costs")
