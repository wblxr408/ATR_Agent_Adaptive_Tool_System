"""Independent multi-process lifecycle via the installed workbench."""

from scripts.recipe_host_study import study


def test_blind_transfer_revision_and_withdrawal() -> None:
    report = study()
    for name in ("development", "research"):
        rows = report[name]["events"]
        assert len({r["thread"] for r in rows}) == 8
        assert [r["returncode"] for r in rows] == [0, 2, 0, 0, 0, 2, 0, 0]
        assert [rows[i]["receipt"]["basis"] for i in (3, 4, 7)] == [
            "transferred",
            "revised",
            "transferred",
        ]
        assert all(r["passed"] for r in rows), [r for r in rows if not r["passed"]]
        assert rows[3]["target_only"] and rows[7]["target_only"]
    assert (
        report["research"]["events"][3]["artifact"] != report["research"]["events"][7]["artifact"]
    )
