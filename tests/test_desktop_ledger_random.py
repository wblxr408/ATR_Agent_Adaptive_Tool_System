"""The ledger benchmark must not count floating-point output as valid revenue."""

from scripts import desktop_ledger_random as replay


def test_typed_money_and_row_order_are_both_mandatory(monkeypatch):
    original = replay._query

    def altered(report, typed):
        sql = original(report, typed)
        if report == "projects" and typed:
            return (
                f"SELECT batch,contract,project,net_tokens,CAST(billed_tokens AS REAL) FROM ({sql})"
            )
        if report == "models" and not typed:
            return f"SELECT * FROM ({sql}) ORDER BY 2 DESC,3 DESC"
        return sql

    monkeypatch.setattr(replay, "_query", altered)
    result = replay.run(2)
    assert result["passed"] == 4
    for group in result["cases"]:
        assert not group["passed"]
        assert [r["passed"] for r in group["results"]] == [True, False, False, True]


def test_two_replays_produce_equivalent_settlement_counts():
    first = replay.run(3)
    assert first == replay.run(3)
    assert first["passed"] == first["checks"] == 12
    assert first["output_rows"] > 0
    assert all(r["expected"] == r["rows"] for g in first["cases"] for r in g["results"])
