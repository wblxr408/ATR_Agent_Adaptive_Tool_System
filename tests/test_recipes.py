"""Host-only gain and independent business checks."""

import pytest

from atr.desk import Desk


def setup(tmp_path):
    root = tmp_path / "data"
    root.mkdir()
    (root / "first.csv").write_text("id\n001\n002\n")
    (root / "second.csv").write_text("id\n005\n006\n007\n")
    first = Desk(tmp_path / "state", root, task_id="first", read_paths=["first.csv"], learn=True)
    other = Desk(tmp_path / "state", root, task_id="second", read_paths=["second.csv"])
    q = "统计数据行数"
    a = first.ask(q, business_key="one")
    assert a["value"] == 2
    assert not first.ask(q, business_key="one").get("candidate")
    b = first.ask(q, business_key="two")
    assert b.get("candidate"), b
    return other, b["candidate"]


def evidence(cid):
    return dict(
        candidate=cid,
        expected={"value": 3},
        baseline={"passed": True, "tokens": 120, "elapsed_ms": 60000},
        setup_tokens=0,
        trial_id="holdout-2",
        approved=True,
    )


def test_independent_gain_rollback(tmp_path):
    other, cid = setup(tmp_path)
    from atr.rsi.recipes import Recipes

    store = Recipes(other.home, other.workspace)
    assert store.resolve(cid) is None
    entry = evidence(cid)
    assert store.review(cid, entry, other)["status"] == "approved"
    recalled = other.ask("统计数据行数", business_key="recalled")
    assert recalled.get("recipe") == cid
    assert recalled["value"] == 3
    assert other.execute("workflow", store.resolve(cid), business_key="replay")["value"] == 3
    assert store.revoke(cid)["status"] == "revoked"
    assert store.resolve(cid) is None
    assert store.review(cid, entry, other)["status"] != "approved"


@pytest.mark.parametrize(
    "issue", ["wrong", "none", "slower", "cost", "unapproved", "stale", "unsafe"]
)
def test_hold(tmp_path, issue):
    other, cid = setup(tmp_path)
    from atr.rsi.recipes import Recipes

    store = Recipes(other.home, other.workspace)
    entry = evidence(cid)
    if issue == "wrong":
        entry["expected"] = {"value": 2}
    elif issue == "none":
        entry["baseline"]["tokens"] = None
    elif issue == "slower":
        entry["baseline"]["elapsed_ms"] = 0
    elif issue == "cost":
        entry["setup_tokens"] = 500
    elif issue == "unapproved":
        entry["approved"] = False
    elif issue == "stale":
        entry["candidate"] = "foreign"
    else:
        entry["baseline"]["unexpected"] = 1
    assert store.review(cid, entry, other)["status"] != "approved"
    assert store.resolve(cid) is None
