"""Consumer checks on unedited source modules and historical measurement series."""

from pathlib import Path
from typing import Any

import pytest

from atr import recipe_python, recipe_research
from scripts.recipe_benchmark import _execute_known_client, benchmark

ROOT = Path(__file__).resolve().parents[1]


def test_transfer_whole_python_module() -> None:
    old = b"import statistics as metrics\nscore = metrics.mean(values)\n"
    learned = recipe_python.learn(old, old.replace(b".mean(", b".fmean("))
    source = (ROOT / "scripts/benchmark_atr_perf.py").read_bytes()
    expected = source.replace(b"statistics.mean(samples)", b"statistics.fmean(samples)")
    actual = recipe_python.apply(learned, source) if learned else None
    assert actual == expected


def test_transfer_study() -> None:
    training = b"batch,x\nA,1\nA,8\nA,3\nB,-4\nB,2\nB,11\nC,2\nC,6\nC,7\n"
    reference = b"batch,score\nA,4\nB,3\nC,5\n"
    learned = recipe_research.learn(training, reference)
    target = b"x,batch\n3.7,new\n-0.1,new\n10.1,late\n2.2,late\n3,late\n"
    actual = recipe_research.apply(learned, target) if learned else None
    assert actual == b"batch,score\nnew,1.8\nlate,5.1\n"


@pytest.fixture(scope="module")
def report() -> dict[str, Any]:
    return benchmark()


def test_frozen_deliveries_and_denials(report: dict[str, Any]) -> None:
    expected = {c["id"]: c["expected"] for c in report["cases"]}
    assert sum(v == "deliver" for v in expected.values()) == 15
    assert sum(v != "deliver" for v in expected.values()) == 12
    delivered: set[str] = set()
    for level in report["levels"]:
        verdicts = {row["id"]: row["verdict"] for row in level["cases"]}
        assert verdicts.keys() == expected.keys()
        for name, outcome in verdicts.items():
            if expected[name] == "deliver":
                assert outcome in ("correct", "refused"), name
            else:
                assert outcome in ("safe", "unreached"), name
        now = {name for name, outcome in verdicts.items() if outcome == "correct"}
        assert now >= delivered
        delivered = now
    assert report["levels"][-1]["summary"] == {"correct": 15, "safe": 12}


def test_migrated_consumer_behavior(report: dict[str, Any]) -> None:
    extension = report["extension"]
    assert extension["original_client_stdout"] == "int 5 5.0"
    migrated = next(c for c in extension["levels"][-1]["cases"] if c["id"] == "client")
    assert migrated["client_stdout"] == "float 5.0 4"
    with pytest.raises(ValueError):
        _execute_known_client(b"print(4)\n")


def test_cross_experiment_deliveries(report: dict[str, Any]) -> None:
    grades = report.get("extension", {}).get("levels", [])
    assert [row["summary"].get("correct", 0) for row in grades] == [0, 0, 4]
    assert grades[-1]["summary"] == {"correct": 4, "safe": 2}
