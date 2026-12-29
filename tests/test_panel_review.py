"""A verified panel must preserve the raw measurements and the stated decisions."""

from copy import deepcopy
from math import sqrt

import pytest

from atr.inference_contract import Decision
from atr.paired_inference import panel

MEASURES = b"""task,arm,elapsed_ms
u,old,0.1
u,new,0.075
v,old,0.2
v,new,0.15
"""
SUMMARY = {
    "ms": {"tasks": {"u": [0.1, 0.075], "v": [0.2, 0.15]}, "old": 0.3, "new": 0.225, "saving": 0.25}
}


def test_certified_summary_must_match_source_decimal_totals():
    output = panel(MEASURES, ",", "old", "new", "sum", ["ms"])
    assert output == SUMMARY
    from atr.panel_review import validate

    assert validate(MEASURES, ",", ["old", "new"], ["ms"], "sum", output, Decision()) is True


@pytest.mark.parametrize(
    "alter", ["missing", "extra", "swap", "wrong", "infinite", "bool", "scalar"]
)
def test_false_for_corrupted_complete_or_reduced_summary(alter):
    from atr.panel_review import validate

    report = deepcopy(SUMMARY)
    if alter == "missing":
        del report["ms"]["tasks"]["u"]
    elif alter == "extra":
        report["unrelated"] = {}
    elif alter == "swap":
        report["ms"]["tasks"]["v"].reverse()
    elif alter == "wrong":
        report["ms"]["saving"] = 0.2499
    elif alter == "infinite":
        report["ms"]["saving"] = float("inf")
    elif alter == "scalar":
        report["ms"] = 1
    else:
        report["ms"]["tasks"]["u"][0] = True
    assert validate(MEASURES, ",", ["old", "new"], ["ms"], "sum", report, Decision()) is False


def test_complete_permutation_space_checks_family_ties_and_threshold():
    from atr.panel_review import validate

    # Three pairs. x deltas [1,1,1] and y deltas [1,-1,1]. Each of two
    # different sign patterns (and its negative) attains the maximum.
    source = b"""case,arm,x,y
a,L,2,2
a,R,1,1
b,L,2,1
b,R,1,2
c,L,2,2
c,R,1,1
"""
    full = {
        "x": dict(statistic=sqrt(3), raw_p=0.25, adjusted_p=0.5, significant=True),
        "y": dict(statistic=1 / sqrt(3), raw_p=1, adjusted_p=1, significant=False),
    }
    args = (source, ",", ["L", "R"], ["x", "y"], "maxT")
    decision = Decision.parse(".50")
    assert validate(*args, full, decision) is True
    assert validate(*args, full, Decision.parse(".50", strict=True)) is False
    for key, wrong in [
        ("raw_p", 0.5),
        ("adjusted_p", 0.25),
        ("statistic", -sqrt(3)),
        ("significant", 1),
    ]:
        copy = deepcopy(full)
        copy["x"][key] = wrong
        assert validate(*args, copy, decision) is False


def test_unsupported_unbalanced_or_excessive_design_does_not_receive_a_verdict():
    from atr.panel_review import validate

    excessive = (
        "task,arm,elapsed_ms\n" + "".join(f"T{i},old,2\nT{i},new,1\n" for i in range(14))
    ).encode()
    for data, mode in [
        (MEASURES, "loo"),
        (MEASURES + b"u,new,0.075\n", "sum"),
        (MEASURES.replace(b"v,new,0.15", b""), "sum"),
        (excessive, "maxT"),
        (MEASURES.replace(b"0.075", b"nan"), "sum"),
    ]:
        assert validate(data, ",", ["old", "new"], ["ms"], mode, SUMMARY, Decision()) is None


def test_aggregate_tokens_net_of_cache_and_elapsed_across_repeats():
    from atr.panel_review import validate

    data = b"""task,experiment,trial,arm,input,cached,output,elapsed_ms
x,A,t1,off,7,5,2,4
x,A,t2,off,4,0,1,1
x,A,t1,auto,8,4,3,5
x,A,t2,auto,5,4,0,1
y,A,t1,off,10,9,0,5
y,A,t2,off,4,2,1,9
y,A,t1,auto,8,6,2,8
y,A,t2,auto,2,1,0,0
"""
    output = {
        "A_tokens": {"off": 13, "auto": 13, "saving": 0},
        "A_ms": {"off": 19, "auto": 14, "saving": 5 / 19},
    }
    args = (data, ",", ["off", "auto"], ["tokens", "ms"], "sum")
    assert validate(*args, output, Decision()) is True
    output["A_tokens"]["off"] = 29
    assert validate(*args, output, Decision()) is False
