"""Rehearse admission, held-out evaluation and reuse on distinct typed input slots."""

import pytest

from atr.desk import Desk
from atr.rsi.recipes import Recipes


@pytest.mark.parametrize(
    "inputs,values",
    [
        ("001,1\n002,4\n003,7\n", ("001", "002", "003", 3, "12", "4", "1", "7", "9", "3")),
        (
            "乙,0.1\n丙,0.3\n丁,0.5\n",
            ("乙", "丙", "丁", 3, "0.9", "0.3", "0.1", "0.5", "0.04", "0.2"),
        ),
        ('"A,B",-6\n"",0\n0007,6\n', ("A,B", "", "0007", 3, "0", "0", "-6", "6", "36", "6")),
    ],
    ids=["plain", "decimal", "quoted"],
)
@pytest.mark.parametrize(
    "metric",
    ["first", "second", "third", "count", "sum", "avg", "min", "max", "variance", "stddev"],
)
def test_recipe_corpus(tmp_path, inputs, values, metric):
    root = tmp_path / "data"
    root.mkdir()
    for name, body in (("seed", "A,11\nB,23\nC,41\n"), ("held", inputs), ("live", inputs)):
        (root / (name + ".csv")).write_text("key,price\n" + body, encoding="utf8")
    home = tmp_path / "state"

    def host(name):
        return Desk(home, root, task_id=name, read_paths=[name + ".csv"], learn=name == "seed")

    position = [
        "first",
        "second",
        "third",
        "count",
        "sum",
        "avg",
        "min",
        "max",
        "variance",
        "stddev",
    ].index(metric)
    if position < 3:
        step = {"op": "cell", "row": position, "column": "key"}
        wanted = {"value": values[position]}
    elif position == 3:
        step = {"op": "count"}
        wanted = {"value": values[position]}
    else:
        step = {"op": "aggregate", "metrics": [metric + ":price"]}
        wanted = {"rows": [{metric + ":price": values[position]}]}
    plan = {"input": "source_1", "steps": [step]}
    training = host("seed")
    assert training.execute("workflow", plan, business_key="a")["status"] == "succeeded"
    cid = training.execute("workflow", plan, business_key="b")["candidate"]
    catalog = Recipes(home, root)
    assert catalog.resolve(cid) is None
    report = {
        "candidate": cid,
        "trial_id": "blind",
        "approved": True,
        "setup_tokens": 300,
        "baseline": {"passed": True, "tokens": 1000, "elapsed_ms": 20000},
        "expected": wanted,
    }
    assert catalog.review(cid, report, host("held"))["status"] == "approved"
    live = host("live")
    score = live.execute("workflow", catalog.resolve(cid), business_key="apply")
    assert all(score[k] == v for k, v in wanted.items())
    assert score["model_calls"] == 0
