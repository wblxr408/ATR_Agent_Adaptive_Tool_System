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


def test_common_costs_keep_failures_and_match_all_four_raw_fields():
    raw = (
        UNBALANCED
        + b"""active,01,alpha,x,old,1,100,0,0,10
active,01,alpha,x,red,1,100,0,0,10
active,1,alpha,x,blue,1,100,0,0,10
active,,alpha,"x ",blue,1,100,0,0,10
active,,beta,x,other,1,5,0,0,5
"""
    )
    result = analyze(raw, "old", ["red", "blue"], "active", "costs", common=True)
    assert result[1:] == [
        ["active", "red", 1, 1, 1, 1, -1, -3, 0.5],
        ["active", "blue", 1, 1, 1, 1, 3 / 5, 0.5, 0.25],
        ["all", "red", 2, 1, 2, 1, -47 / 35, -57 / 25, -0.75],
        ["all", "blue", 2, 1, 2, 2, 1 / 5, 0, 0.5],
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


def test_common_holm_restricts_the_family_and_recomputes_each_omission():
    raw = experiment(*([[1] * 8] * 4)).replace(b"T0,x,b,", b'T0,"x ",b,')
    # A repeated task adds costs but not a new exchangeable unit.
    raw += b"""pilot,again,T1,x,base,1,100,0,0,100
pilot,again,T1,x,b,1,90,0,0,90
pilot,again,T1,x,r,1,80,0,0,80
"""
    result = analyze(raw, "base", ["b", "r"], "active", "holm", common=True)
    assert [row[:2] for row in result[1:]] == [
        [scenario, arm]
        for scenario in ["active", "all", *(f"T{i}" for i in range(1, 8))]
        for arm in ("b", "r")
    ]
    assert result[3][2] == 17 / 240
    assert result[4][2] == 27 / 240
    assert result[5][2] == result[6][2] == 1 / 20
    for row in result[1:5]:
        assert row[4:] == [1 / 128, 1 / 128, 1 / 32, 1 / 32, 1]
    for row in result[5:]:
        assert row[4:] == [1 / 64, 1 / 64, 1 / 16, 1 / 16, 0]


@pytest.mark.parametrize("mode", ["costs", "holm"])
def test_common_rejects_duplicate_keys_empty_support_and_no_success(mode):
    raw = experiment(*([[1] * 4] * 4))
    # Each arm shares two valid cases with base but none with each other.
    disjoint = raw.replace(b"T0,x,b,", b"T0,y,b,").replace(b"T1,x,b,", b"T1,y,b,")
    disjoint = disjoint.replace(b"T2,x,r,", b"T2,y,r,").replace(b"T3,x,r,", b"T3,y,r,")
    assert analyze(disjoint, "base", ["r", "b"], "active", mode)
    for invalid in [
        disjoint,
        raw + raw.splitlines(keepends=True)[1],
        raw.replace(b",r,1,", b",r,0,"),
        raw.replace(b",base,1,", b",base,0,"),
    ]:
        assert not analyze(invalid, "base", ["r", "b"], "active", mode, common=True)


def test_common_holm_refuses_an_undefined_deletion():
    raw = experiment(*([[1] * 4] * 4)).replace(b"once,T0,x,b,", b"once,T0,y,b,")
    raw = raw.replace(b"T2,x,r,1,", b"T2,x,r,0,").replace(b"T3,x,r,1,", b"T3,x,r,0,")
    assert analyze(raw, "base", ["r", "b"], "active", "costs", common=True)
    assert not analyze(raw, "base", ["r", "b"], "active", "holm", common=True)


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
