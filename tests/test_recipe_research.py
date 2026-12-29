"""Learn and reuse a scientific table analysis from reviewed examples."""

import json

import pytest

from atr import recipe_research as rr

OBS = b"group,x\nA,1\nA,2\nA,9\nB,-4\nB,2\nB,11\nC,2\nC,6\nC,7\n"
AVG = b"group,signal\nA,4\nB,3\nC,5\n"
TARGET = b"x,group\n-2.75,Z\n1.75,Z\n3,Y\n2,Z\n"


def test_infer_mean_and_transfer_decimal_observations() -> None:
    recipe = rr.learn(OBS, AVG, level=1)
    assert recipe is not None
    # New data, different schema order, no training labels in the result.
    learned = json.loads(json.dumps(recipe))
    expected = b"group,signal\nZ,0.333333\nY,3\n"
    assert rr.apply(learned, TARGET) == expected
    assert rr.verify(learned, TARGET, expected)
    assert not rr.verify(learned, TARGET, expected.replace(b"333333", b"333334"))
    assert not rr.verify(learned, TARGET, expected + b"Z,0.333333\n")
    assert not rr.verify(learned, TARGET, b"group,signal\nZ,0.333333\n")
    assert not rr.verify(learned, OBS, expected)


def test_competing_explanations_abstain() -> None:
    # No evidence to distinguish mean and median, or only a single group.
    for source in [
        b"group,x\nA,1\nA,4\nA,7\nB,-4\nB,3\nB,10\nC,2\nC,5\nC,8\n",
        b"group,x\nA,1\nA,4\nA,7\nB,-4\nB,3\nB,10\nC,2\nC,6\nC,7\n",
    ]:
        assert rr.learn(source, AVG) is None
    assert rr.learn(OBS, AVG.replace(b"B,3", b"B,4")) is None
    assert rr.learn(OBS, AVG.replace(b"B,3\n", b"")) is None
    assert rr.learn(OBS, AVG + b"A,4\n") is None
    assert rr.learn(OBS[:-12], AVG[:-4]) is None


@pytest.mark.parametrize(
    "bad",
    [
        b"group,x\nA,\n",
        b"group,x\nA,NaN\n",
        b"group,x\nA,4e50000\n",
        b"group,x,x\nA,3,3\n",
        b"group,x\n=action(),5\n",
        b"group,x\nA,7,8\n",
        b"group,x\nA,2\n,3\n",
        b"group,x\n\xff,2\n",
    ],
)
def test_unsafe_or_incomplete_inputs_refused(bad: bytes) -> None:
    recipe = rr.learn(OBS, AVG)
    assert recipe is not None
    assert rr.apply(recipe, bad) is None
    assert not rr.verify(recipe, bad, AVG)
    assert not rr.validate(recipe | {"extra": "do something else"})
    assert rr.apply(recipe | {"extra": "do something else"}, OBS) is None


def test_compose_multiple_indicators_and_renamed_group() -> None:
    ref = b"site,n,total,med,low,high,span\nB,3,9,2,-4,11,15\nC,3,15,6,2,7,5\nA,3,12,2,1,9,8\n"
    assert rr.learn(OBS, ref, level=1) is None
    recipe = rr.learn(OBS, ref, level=2)
    assert recipe is not None
    expected = b"site,n,total,med,low,high,span\nZ,3,1,1.75,-2.75,2,4.75\nY,1,3,3,3,3,0\n"
    assert rr.apply(recipe, TARGET) == expected
    assert rr.verify(recipe, TARGET, expected)
    assert not rr.verify(recipe, TARGET, expected.replace(b"4.75", b"4.76"))
    assert rr.apply(recipe, TARGET + b"0.9,Z\n") == (
        b"site,n,total,med,low,high,span\nZ,4,1.9,1.325,-2.75,2,4.75\nY,1,3,3,3,3,0\n"
    )
    assert rr.learn(OBS, ref.replace(b"1,9,8", b"1,9,9"), level=2) is None
    assert rr.learn(OBS, ref.replace(b"med,low", b"med,med"), level=2) is None


def test_same_contract_detects_revision() -> None:
    mean = rr.learn(OBS, AVG)
    median = rr.learn(OBS, b"group,signal\nA,2\nB,2\nC,6\n")
    assert mean is not None and median is not None
    assert rr.family(mean) == rr.family(median) and mean != median
    assert rr.apply(median, TARGET) == b"group,signal\nZ,1.75\nY,3\n"


WEIGHTED = b"group,x,exposure\nA,1,2\nA,2,3\nA,9,5\nB,-4,2\nB,2,1\nB,11,1\nC,2,6\nC,6,2\nC,7,2\n"
WEIGHTED_REF = b"group,signal\nA,5.3\nB,1.25\nC,3.8\n"


def test_weighted_mean_discovery_and_fractional_transfer() -> None:
    assert rr.learn(WEIGHTED, WEIGHTED_REF, level=2) is None
    recipe = rr.learn(WEIGHTED, WEIGHTED_REF, level=3)
    assert recipe is not None
    transfer = b"exposure,group,x\n0.1,E,-1.2\n0.2,E,2.5\n0,E,8\n3,F,4.00000001\n"
    expected = b"group,signal\nE,1.266667\nF,4.00000001\n"
    assert rr.apply(recipe, transfer) == expected
    assert rr.verify(recipe, transfer, expected)
    assert not rr.verify(recipe, transfer, expected.replace(b"4.00000001", b"4"))
    assert not rr.verify(recipe, transfer, expected.replace(b"1.266667", b"1.266666"))
    assert rr.apply(recipe, transfer.replace(b"0.1,E", b"-0.1,E")) is None
    assert rr.apply(recipe, transfer.replace(b"3,F", b"0,F")) is None
    assert rr.apply(recipe, TARGET) is None
    for spec in [
        ["signal", "weighted_mean", "x", "x"],
        ["signal", "mean", "group"],
        ["signal", "exec", "x"],
        ["signal", "weighted_mean", "exposure"],
        ["=foo", "sum", "x"],
    ]:
        assert rr.apply(recipe | {"metrics": [spec]}, WEIGHTED) is None


def test_alternative_identical_source_or_constant_weights_abstain() -> None:
    for transform in ("repeat", "constant"):
        data = b"group,x,y\n" + b"".join(
            row + b"," + (row.split(b",")[1] if transform == "repeat" else b"1") + b"\n"
            for row in OBS.splitlines()[1:]
        )
        assert rr.learn(data, AVG) is None


PAIRED = (
    b"group,baseline,followup\nA,2,4\nA,4,9\nA,6,10\nB,-4,-1\nB,-1,1\nB,2,10\nC,9,1\nC,5,7\nC,1,9\n"
)
PAIRED_REF = b"group,effect,spread\nA,3.666667,2\nB,4.333333,3\nC,0.666667,4\n"


def test_paired_change_and_sample_standard_deviation() -> None:
    assert rr.learn(PAIRED, PAIRED_REF, level=2) is None
    recipe = rr.learn(PAIRED, PAIRED_REF)
    assert recipe is not None
    transfer = b"followup,group,baseline\n3,X,1\n1,X,3\n0.9,Y,2.1\n1.1,Y,2.2\n1.3,Y,2.3\n"
    expected = b"group,effect,spread\nX,0,1.414214\nY,-1.1,0.1\n"
    assert rr.apply(recipe, transfer) == expected
    assert rr.verify(recipe, transfer, expected)
    assert not rr.verify(recipe, transfer, expected.replace(b"1.414214", b"1.414213"))
    assert not rr.verify(recipe, transfer, expected.replace(b"-1.1", b"1.1"))
    assert rr.apply(recipe, transfer + b"7,Z,8\n") is None
    assert rr.apply(recipe, transfer.replace(b"3,X", b",X")) is None
    assert rr.apply(recipe, transfer.replace(b"3,X,1", b"3,X,")) is None


def test_mean_delta_aliasing_an_explicit_measurement_cannot_teach() -> None:
    assert (
        rr.learn(
            b"group,baseline,followup,reported\n"
            b"A,2,4,2\nA,4,9,5\nA,6,10,4\n"
            b"B,-4,-1,3\nB,-1,1,2\nB,2,10,8\nC,9,1,-8\nC,5,7,2\nC,1,9,8\n",
            PAIRED_REF,
        )
        is None
    )


CALIBRATION = b"ward,assay\nX,2\nX,5\nX,11\nY,3\nY,7\nY,14\n"
CAL_REF = b"ward,signal\nX,6\nY,8\n"


def test_calibration_needs_prior_experience_and_both_groups() -> None:
    known = rr.learn(OBS, AVG)
    assert known is not None
    assert rr.learn(CALIBRATION, CAL_REF) is None
    assert rr.calibrate(CALIBRATION, CAL_REF, []) is None
    program = rr.calibrate(CALIBRATION, CAL_REF, [known])
    assert program is not None
    assert rr.apply(program, b"assay,ward\n2,W\n9,W\n") == b"ward,signal\nW,5.5\n"
    assert rr.verify(program, CALIBRATION, CAL_REF)
    assert rr.calibrate(CALIBRATION[:-14], CAL_REF[:-4], [known]) is None
    ambiguous = CALIBRATION.replace(b"X,2\nX,5", b"X,1\nX,6")
    assert rr.calibrate(ambiguous, CAL_REF, [known]) is None


def test_calibration_rejects_changed_method_names_and_competing_priors() -> None:
    known = rr.learn(OBS, AVG)
    other = rr.learn(OBS.replace(b",x", b",prior"), AVG)
    assert known is not None and other is not None
    assert rr.calibrate(CALIBRATION, CAL_REF, [known, other]) is None
    assert rr.calibrate(CALIBRATION, CAL_REF, [known, {}]) is None
    assert rr.calibrate(CALIBRATION, CAL_REF.replace(b"signal", b"unit"), [known]) is None
    assert rr.calibrate(CALIBRATION, b"ward,signal\nX,5\nY,7\n", [known]) is None
    clash = CALIBRATION.replace(b"ward", b"x")
    assert rr.calibrate(clash, CAL_REF.replace(b"ward", b"x"), [known]) is None


def test_calibration_preserves_shared_measurement_role_across_indicators() -> None:
    known = rr.learn(OBS, b"group,signal,total\nA,4,12\nB,3,9\nC,5,15\n")
    assert known is not None
    result = rr.calibrate(CALIBRATION, b"ward,total,signal\nX,18,6\nY,24,8\n", [known])
    assert result is not None
    assert rr.apply(result, b"ward,assay\nZ,5\nZ,9\n") == b"ward,total,signal\nZ,14,7\n"
    split = b"ward,assay,v\nX,2,10\nX,5,5\nX,11,24\nY,3,8\nY,7,12\nY,14,21\n"
    assert rr.calibrate(split, b"ward,total,signal\nX,39,6\nY,41,8\n", [known]) is None
