"""The cost of a failed attempt still belongs to the user."""

import json
import subprocess
import sys
from pathlib import Path


def test_usage_and_regression_are_not_hidden(tmp_path: Path) -> None:
    cases = []
    for n in range(3):
        for arm in ("native", "auto"):
            cases.append(
                dict(
                    case=str(n),
                    arm=arm,
                    passed=n != 1 or arm == "native",
                    usage={
                        "input_tokens": 100 if arm == "native" else 30,
                        "cached_input_tokens": 20,
                        "output_tokens": 10,
                    },
                    elapsed_ms=20,
                    unexpected=0,
                )
            )
    cases[-1]["usage"] = None
    source = tmp_path / "evidence.json"
    source.write_text(json.dumps(cases))

    def compare():
        result = subprocess.run(
            [sys.executable, "-m", "atr.outcomes", str(source)], capture_output=True, text=True
        )
        return json.loads(result.stdout or "{}")

    observed = compare()
    assert observed.get("verdict") == "incomplete", observed
    assert observed["lost"] == ["1"]
    cases[-1]["usage"] = cases[1]["usage"]
    source.write_text(json.dumps(cases))
    observed = compare()
    assert observed["verdict"] == "hold"
    assert observed["auto"]["tokens_per_pass"] == 30
    assert observed["auto"]["gross_tokens_per_pass"] == 60
    assert observed["auto"]["uncached_input"] == 30
    cases[3]["passed"] = True
    source.write_text(json.dumps(cases))
    observed = compare()
    assert observed["verdict"] == "sample_improved"
    assert observed["auto"]["tokens_per_pass"] == 20
    assert observed["auto"]["gross_tokens_per_pass"] == 40
    cases.append(cases[-1])
    source.write_text(json.dumps(cases))
    assert compare()["verdict"] == "incomplete"


def test_presented_jobs_are_measured_separately():
    from atr.outcomes import summarize

    controls = ["0.177.4", "same-model", "same-task"]
    pair = [
        dict(
            case="report",
            arm=arm,
            passed=True,
            controls=controls,
            elapsed_ms=50,
            usage={"input_tokens": cost, "cached_input_tokens": 0, "output_tokens": 10},
        )
        for arm, cost in [("native", 200), ("auto", 0), ("present", 100)]
    ]
    result = summarize(pair, candidate="present")
    assert result["present"]["tokens_per_pass"] == 110
    assert result["native"]["tokens_per_pass"] == 210
    assert "auto" not in result
    pair[-1]["controls"] = ["different"]
    assert summarize(pair, candidate="present")["verdict"] == "incomplete"


def test_cached_prefix_can_reverse_the_claim_and_invalid_bills_never_win():
    from atr.outcomes import summarize

    rows = [
        dict(
            case="matching",
            arm=arm,
            passed=True,
            controls=["same"],
            elapsed_ms=5,
            usage=dict(
                input_tokens=inp,
                cached_input_tokens=cached,
                cache_write_input_tokens=10,
                output_tokens=10,
                reasoning_output_tokens=7,
            ),
        )
        for arm, inp, cached in [("native", 1000, 990), ("auto", 200, 50)]
    ]
    result = summarize(rows)
    assert result["verdict"] == "hold"
    assert result["native"]["tokens_per_pass"] == 20
    assert result["auto"]["uncached_total"] == 160
    assert result["saving"] == -7 and result["gross_saving"] > 0
    rows[-1]["usage"]["cache_write_input_tokens"] = 151
    assert summarize(rows)["verdict"] == "incomplete"


def test_delivery_enforces_independent_checks_even_if_primary_passed():
    from atr.outcomes import summarize

    rows = [
        dict(
            case=name,
            arm=arm,
            passed=True,
            controls=["same"],
            elapsed_ms=1,
            required_diagnostics=["precision"],
            diagnostics={"precision": name != "overflow" or arm == "native"},
            usage=dict(input_tokens=inp, cached_input_tokens=0, output_tokens=10),
        )
        for name in ("ordinary", "overflow")
        for arm, inp in [("native", 1000), ("auto", 90)]
    ]
    result = summarize(rows)
    assert result["verdict"] == "hold"
    assert result["lost"] == ["overflow"]
    assert result["auto"]["tokens_per_pass"] == 200
    del rows[-1]["diagnostics"]["precision"]
    assert summarize(rows)["verdict"] == "incomplete"
