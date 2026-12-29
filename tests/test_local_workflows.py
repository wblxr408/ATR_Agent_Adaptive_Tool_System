import json
from concurrent.futures import ThreadPoolExecutor

import pytest


def engine(tmp_path, **changes):
    from atr.local_workflows import LocalWorkflows

    options = dict(
        task_id="case",
        read_paths=["sales.csv", "more.csv", "logs.txt"],
        write_paths=["table.csv", "plot.svg", "records.json", "unique.txt"],
    )
    options.update(changes)
    return LocalWorkflows(tmp_path / "store", tmp_path / "work", **options)


@pytest.fixture
def work(tmp_path):
    root = tmp_path / "work"
    root.mkdir()
    (root / "sales.csv").write_text(
        "id,team,score\n001,北,0.10\n002,北,0.20\n003,南,1.20\n004,南,NA\n",
        encoding="utf-8",
    )
    return root


def test_large_file_exact_metrics_and_lookup(tmp_path, work):
    (work / "sales.csv").write_text(
        "id,team,score\n" + "0042,北,0.10\n" * 20000 + "0003,南,0.20\n", encoding="utf-8"
    )
    session = engine(tmp_path)
    ref = session.bind("sales.csv")["input_ref"]
    plan = {
        "input": ref,
        "steps": [
            {"op": "aggregate", "group_by": ["team"], "metrics": ["sum:score", "count"]},
            {"op": "top_k", "k": 1, "field": "sum:score"},
        ],
    }
    result = session.execute(plan, "group")
    assert result["status"] == "succeeded", result
    assert result["rows"] == [{"team": "北", "sum:score": "2000", "count": "20000"}]
    cell = {"input": ref, "steps": [{"op": "cell", "row": 20000, "column": "id"}]}
    assert session.execute(cell, "last")["value"] == "0003"
    assert session.execute({"input": ref, "steps": [{"op": "count"}]}, "size")["value"] == 20001


def test_reference_lifetime_and_permission(tmp_path, work):
    session = engine(tmp_path)
    ref = session.bind("sales.csv")["input_ref"]
    plan = {"input": ref, "steps": [{"op": "select", "fields": ["id"]}]}
    outcome = session.execute(plan, "select")
    projected = outcome["result_ref"]
    assert engine(tmp_path).inspect(projected, offset=1, limit=2)["rows"] == [
        {"id": "002"},
        {"id": "003"},
    ]
    for stranger in [
        engine(tmp_path, task_id="other"),
        engine(tmp_path, read_paths=[]),
        engine(tmp_path, auth_version="2"),
    ]:
        assert stranger.inspect(projected)["status"] == "failed"
        assert stranger.execute(plan, "other")["status"] == "failed"
    (work / "sales.csv").write_text("id,team,score\n999,南,7\n", encoding="utf-8")
    assert session.inspect(projected)["error"] == "input_changed"
    assert session.execute(plan, "select")["error"] == "input_changed"
    fresh = session.bind("sales.csv")["input_ref"]
    update = dict(plan, input=fresh)
    assert session.execute(update, "select")["error"] == "operation_conflict"
    assert session.execute(update, "select-v2")["rows"] == [{"id": "999"}]


def test_publish_and_refresh_only_changed_branch(tmp_path, work):
    from xml.etree import ElementTree as ET

    session = engine(tmp_path)
    ref = session.bind("sales.csv")["input_ref"]
    steps = [
        {"op": "drop_invalid", "fields": ["team"], "numeric": ["score"]},
        {"op": "aggregate", "id": "stats", "group_by": ["team"], "metrics": ["sum:score"]},
        {"op": "export", "from": "stats", "format": "csv", "path": "table.csv"},
        {
            "op": "export",
            "from": "stats",
            "format": "svg",
            "path": "plot.svg",
            "x": "team",
            "y": "sum:score",
            "title": "Scores & units",
        },
    ]
    plan = {"input": ref, "steps": steps}
    first = session.execute(plan, "publish")
    assert first["status"] == "succeeded", first
    table = work / "table.csv"
    assert table.read_text(encoding="utf-8").splitlines() == ["team,sum:score", "北,0.3", "南,1.2"]
    labels = list(ET.parse(work / "plot.svg").getroot().itertext())
    assert "Scores & units" in labels and "0.3" in labels and "1.2" in labels
    modified = table.stat().st_mtime_ns
    assert engine(tmp_path).execute(plan, "publish")["run_id"] == first["run_id"]
    steps[-1]["title"] = "Revised"
    assert session.execute(plan, "publish")["error"] == "operation_conflict"
    assert session.execute(plan, "edit")["status"] == "failed"
    result = engine(tmp_path, modify_paths=["plot.svg"]).execute(plan, "edit")
    assert result["status"] == "succeeded", result
    assert result["reused_steps"] == 3
    assert table.stat().st_mtime_ns == modified
    assert "Revised" in list(ET.parse(work / "plot.svg").getroot().itertext())
    (work / "plot.svg").write_text("user edit", encoding="utf-8")
    assert session.execute(plan, "edit")["error"] == "output_changed"
    assert (work / "plot.svg").read_text() == "user edit"


def test_multiple_streams_comparison_unique_and_paging(tmp_path, work):
    (work / "more.csv").write_text(
        "id,team,score\n002,北,0.20\n001,北,0.12\n005,北,99\n", encoding="utf-8"
    )
    session = engine(tmp_path)
    left = session.bind("sales.csv")["input_ref"]
    right = session.bind("more.csv")["input_ref"]
    comparison = {"input": left, "steps": [{"op": "diff", "key": "id", "right": right}]}
    diff = session.execute(comparison, "diff")["rows"]
    assert [(r["key"], r["change"]) for r in diff] == [
        ("001", "changed"),
        ("003", "only_left"),
        ("004", "only_left"),
        ("005", "only_right"),
    ]
    assert diff[0]["left"] == "0.10" and diff[0]["right"] == "0.12"
    plan = {
        "input": left,
        "steps": [
            {"op": "join", "key": "id", "right": right},
            {"op": "filter", "field": "score", "cmp": "gt", "value": 0.1},
            {"op": "select", "fields": ["id", "right.score"]},
            {"op": "export", "path": "records.json", "format": "json"},
        ],
    }
    assert session.execute(plan, "join")["rows"] == [{"id": "002", "right.score": "0.20"}]
    records = json.loads((work / "records.json").read_text(encoding="utf-8"))
    assert records == [{"id": "002", "right.score": "0.20"}]
    (work / "logs.txt").write_text("A\nB\nA\nC\n", encoding="utf-8")
    dedup = {
        "input": session.bind("logs.txt")["input_ref"],
        "steps": [{"op": "unique"}, {"op": "export", "format": "txt", "path": "unique.txt"}],
    }
    assert session.execute(dedup, "dedup")["total_rows"] == 3
    assert (work / "unique.txt").read_text().splitlines() == ["A", "B", "C"]


def test_no_implicit_access_or_partial_exports(tmp_path, work):
    session = engine(tmp_path)
    for name in ["../sales.csv", ".env", "not-granted.csv", "sales.csv:other"]:
        assert session.bind(name)["status"] == "failed"
    ref = session.bind("sales.csv")["input_ref"]
    for step in [
        {"op": "export", "format": "csv", "path": "../table.csv"},
        {"op": "filter", "field": "team", "cmp": "bad", "value": "x"},
        {"op": "select", "fields": ["nonexistent"]},
        {"op": "count", "from": "later"},
        {"op": "shell"},
        {"op": "aggregate", "metrics": ["sum:score"]},
    ]:
        recipe = {
            "input": ref,
            "steps": [
                {"op": "export", "format": "csv", "path": "table.csv"},
                step,
            ],
        }
        assert session.execute(recipe, str(step))["status"] == "failed"
    (work / "table.csv").write_text("untouched", encoding="utf-8")
    denied = session.execute(
        {
            "input": ref,
            "steps": [
                {"op": "export", "format": "csv", "path": "table.csv"},
            ],
        },
        "no-replace",
    )
    assert denied["status"] == "failed" and (work / "table.csv").read_text() == "untouched"


def test_concurrent_retries_and_task_resumption(tmp_path, work):
    session = engine(tmp_path)
    ref = session.bind("sales.csv")["input_ref"]
    plan = {
        "input": ref,
        "steps": [
            {"op": "select", "fields": ["id"]},
            {"op": "export", "path": "records.json", "format": "json"},
        ],
    }
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda _: engine(tmp_path).execute(plan, "once"), range(2)))
    assert all(r["status"] == "succeeded" for r in results), results
    assert len({r["run_id"] for r in results}) == 1
    records = json.loads((work / "records.json").read_text(encoding="utf-8"))
    assert records == [{"id": f"00{i}"} for i in range(1, 5)]


def test_old_completed_run_cannot_overwrite_newer_delivery(tmp_path, work):
    session = engine(tmp_path, modify_paths=["table.csv"])
    ref = session.bind("sales.csv")["input_ref"]

    def deliver(column, key):
        return session.execute(
            {
                "input": ref,
                "steps": [
                    {"op": "select", "fields": [column]},
                    {"op": "export", "format": "csv", "path": "table.csv"},
                ],
            },
            key,
        )

    assert deliver("id", "first")["status"] == "succeeded"
    assert deliver("team", "second")["status"] == "succeeded"
    assert deliver("id", "first")["status"] == "failed"
    assert (work / "table.csv").read_text(encoding="utf-8").splitlines() == [
        "team",
        "北",
        "北",
        "南",
        "南",
    ]


def test_large_values_and_evidence_slicing(tmp_path, work):
    text = "记录😀" * 10000
    (work / "sales.csv").write_text("note\n" + text + "\n", encoding="utf-8")
    session = engine(tmp_path)
    recipe = {
        "input": session.bind("sales.csv")["input_ref"],
        "steps": [
            {"op": "cell", "row": 0, "column": "note"},
        ],
    }
    result = session.execute(recipe, "huge")
    assert result["status"] == "succeeded", result
    assert result["truncated"] and "value" not in result
    ref = result["result_ref"]
    parts = []
    position = 0
    while True:
        part = session.inspect(ref, field="note", char_offset=position, chars=2048)
        parts.append(part["text"])
        if not part["truncated"]:
            break
        position = part["next_char_offset"]
    assert "".join(parts) == text


def test_cancellation_resume_and_fresh_permission_check(tmp_path, work):
    ref = engine(tmp_path).bind("sales.csv")["input_ref"]
    recipe = {
        "input": ref,
        "steps": [
            {"op": "select", "id": "extract", "fields": ["id"]},
            {"op": "unique", "id": "clean"},
            {"op": "export", "format": "json", "path": "records.json"},
        ],
    }
    events = []
    job = engine(tmp_path, guard=lambda: not events, on_step=events.append)
    assert job.execute(recipe, "resume")["error"] == "permission_denied"
    assert [e["id"] for e in events] == ["extract"]
    assert engine(tmp_path, read_paths=[]).execute(recipe, "resume")["error"] == "permission_denied"
    other = engine(tmp_path).execute(recipe, "resume")
    assert other["reused_steps"] == 1 and other["executed_steps"] == 2
    assert json.loads((work / "records.json").read_text()) == [
        {"id": f"00{i}"} for i in range(1, 5)
    ]


def test_expiry_and_reduced_resource_grants(tmp_path, work):
    original = engine(tmp_path)
    ref = original.bind("sales.csv")["input_ref"]
    recipe = {"input": ref, "steps": [{"op": "count"}]}
    assert original.execute(recipe, "count")["value"] == 4
    assert engine(tmp_path, ttl_seconds=0).execute(recipe, "count")["error"] == "task_expired"
    assert engine(tmp_path, max_bytes=4).execute(recipe, "count")["error"] == "input_limit"


def test_replaced_input_same_size_and_mtime_must_not_reuse(tmp_path, work):
    import os

    source = work / "sales.csv"
    initial = source.stat()
    session = engine(tmp_path)
    ref = session.bind("sales.csv")["input_ref"]
    recipe = {"input": ref, "steps": [{"op": "cell", "column": "id", "row": 0}]}
    assert session.execute(recipe, "read")["value"] == "001"
    source.write_bytes(source.read_bytes().replace(b"001", b"009"))
    os.utime(source, ns=(initial.st_atime_ns, initial.st_mtime_ns))
    assert session.execute(recipe, "read")["error"] == "input_changed"
    fresh = session.bind("sales.csv")["input_ref"]
    assert session.execute(dict(recipe, input=fresh), "new")["value"] == "009"


def test_xlsx_text_safety_and_leading_zero_preservation(tmp_path, work):
    from xml.etree import ElementTree as ET
    from zipfile import ZipFile

    pytest.importorskip("xlsxwriter")
    (work / "sales.csv").write_text(
        "id,team,rate\n001,=1+2,0.100\n002,https://example.org,1.250\n",
        encoding="utf-8",
    )
    session = engine(tmp_path, write_paths=["result.xlsx"])
    ref = session.bind("sales.csv")["input_ref"]
    result = session.execute(
        {
            "input": ref,
            "steps": [
                {"op": "export", "format": "xlsx", "path": "result.xlsx"},
            ],
        },
        "workbook",
    )
    assert result["status"] == "succeeded", result
    assert result["total_rows"] == 2
    with ZipFile(work / "result.xlsx") as book:
        sheet = ET.fromstring(book.read("xl/worksheets/sheet1.xml"))
    assert [row.findtext("{*}is/{*}t") for row in sheet.findall(".//{*}c")] == [
        "id",
        "team",
        "rate",
        "001",
        "=1+2",
        "0.100",
        "002",
        "https://example.org",
        "1.250",
    ]
    assert sheet.findall(".//{*}f") == [] and sheet.findall(".//{*}hyperlink") == []


def test_export_receipt_row_count_and_raw_replay(tmp_path, work):
    session = engine(tmp_path)
    ref = session.bind("sales.csv")["input_ref"]
    recipe = {
        "input": ref,
        "steps": [
            {"op": "export", "format": "json", "path": "records.json"},
        ],
    }
    result = session.execute(recipe, "json")
    assert result["total_rows"] == 4
    assert session.execute(recipe, "json")["summary"]["row_count"] == 4
    assert session.inspect(result["result_ref"])["total_rows"] == 4


def test_nonterminating_group_averages_can_feed_ranking_and_chart(tmp_path, work):
    (work / "sales.csv").write_text("team,v\nA,1\nA,1\nA,2\nB,1\nB,2\nB,2\n", encoding="utf-8")
    session = engine(tmp_path)
    ref = session.bind("sales.csv")["input_ref"]
    result = session.execute(
        {
            "input": ref,
            "steps": [
                {"op": "aggregate", "group_by": ["team"], "metrics": ["avg:v"]},
                {"op": "top_k", "field": "avg:v", "k": 1},
                {"op": "export", "format": "svg", "path": "plot.svg", "x": "team", "y": "avg:v"},
            ],
        },
        "average",
    )
    assert result["status"] == "succeeded", result
    assert result["rows"] == [{"team": "B", "avg:v": "1.666666666666666667"}]


def test_same_size_external_edit_to_output_is_never_overwritten(tmp_path, work):
    import os

    session = engine(tmp_path, modify_paths=["table.csv"])
    ref = session.bind("sales.csv")["input_ref"]

    def run(field):
        return session.execute(
            {
                "input": ref,
                "steps": [
                    {"op": "select", "fields": [field]},
                    {"op": "export", "format": "csv", "path": "table.csv"},
                ],
            },
            field,
        )

    assert run("id")["status"] == "succeeded"
    output = work / "table.csv"
    before = output.stat()
    output.write_bytes(output.read_bytes().replace(b"001", b"777"))
    os.utime(output, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert run("team")["error"] == "output_changed"
    assert output.read_text().splitlines()[1] == "777"


def test_independent_rollups_parallel_then_incremental_refresh(tmp_path, work):
    import threading

    owner = threading.get_ident()

    def guard():
        assert threading.get_ident() == owner

    (work / "sales.csv").write_text("team,v\n" + "East,1.25\n" * 5000, encoding="utf-8")
    more = work / "more.csv"
    more.write_text("team,v\n" + "East,1.50\n" * 5000, encoding="utf-8")
    session = engine(tmp_path, guard=guard)
    first = session.bind("sales.csv")["input_ref"]

    def compare(key):
        second = session.bind("more.csv")["input_ref"]
        rollup = {"op": "aggregate", "group_by": ["team"], "metrics": ["sum:v"]}
        return session.execute(
            {
                "input": first,
                "steps": [
                    {**rollup, "id": "prior"},
                    {**rollup, "id": "latest", "from": second},
                    {"op": "join", "from": "prior", "right": "latest", "key": "team"},
                ],
            },
            key,
        )

    aligned = compare("both")
    assert aligned["rows"] == [{"team": "East", "sum:v": "6250", "right.sum:v": "7500"}]
    assert aligned["parallel_steps"] == 2 and aligned["executed_steps"] == 3
    replayed = compare("both")
    assert replayed["parallel_steps"] == 0 and replayed["reused_steps"] == 3
    more.write_text("team,v\nEast,3.14\n", encoding="utf-8")
    updated = compare("refresh")
    assert updated["rows"] == [{"team": "East", "sum:v": "6250", "right.sum:v": "3.14"}]
    assert updated["parallel_steps"] == 0 and updated["reused_steps"] == 1


def test_parallel_invalid_branch_blocks_publication(tmp_path, work):
    more = work / "more.csv"
    more.write_text("team,score\nEast,1\n", encoding="utf-8")
    session = engine(tmp_path)
    first = session.bind("sales.csv")["input_ref"]
    second = session.bind("more.csv")["input_ref"]
    result = session.execute(
        {
            "input": first,
            "steps": [
                {"op": "aggregate", "metrics": ["sum:score"]},
                {"op": "count", "from": second},
                {"op": "export", "format": "json", "path": "records.json"},
            ],
        },
        "bad",
    )
    assert result["error"] == "invalid_number"
    ok = session.execute(
        {
            "input": second,
            "steps": [
                {"op": "count"},
                {"op": "export", "format": "json", "path": "records.json"},
            ],
        },
        "ok",
    )
    assert ok["value"] == 1 and json.loads((work / "records.json").read_text()) == [{"count": "1"}]


def test_export_of_earlier_branch_returns_only_that_branch(tmp_path, work):
    session = engine(tmp_path)
    ref = session.bind("sales.csv")["input_ref"]
    steps = [
        {"id": "raw", "op": "select", "fields": ["id"]},
        {"id": "size", "op": "count"},
        {"op": "export", "from": "raw", "format": "csv", "path": "table.csv"},
    ]
    result = session.execute({"input": ref, "steps": steps}, "rows")
    assert result["total_rows"] == 4 and result["rows"][0] == {"id": "001"}
    assert "value" not in result
    steps = steps[:2] + [
        {"op": "cell", "from": "raw", "column": "id", "row": 0},
        {"op": "export", "from": "size", "format": "json", "path": "records.json"},
    ]
    count = session.execute({"input": ref, "steps": steps}, "count")
    assert count["value"] == 4 and count["rows"] == [{"count": "4"}]


def test_nonempty_column_count_after_left_join(tmp_path, work):
    (work / "more.csv").write_text("id,name\n001,A\n002,\n003,B\n", encoding="utf-8")
    session = engine(tmp_path)
    left = session.bind("sales.csv")["input_ref"]
    right = session.bind("more.csv")["input_ref"]
    outcome = session.execute(
        {
            "input": left,
            "steps": [
                {"op": "join", "right": right, "key": "id", "how": "left"},
                {
                    "op": "aggregate",
                    "group_by": ["team"],
                    "metrics": [
                        "count",
                        "count:right.name",
                        {"op": "count", "field": "id", "as": "records"},
                    ],
                },
            ],
        },
        "joined-count",
    )
    assert outcome["rows"] == [
        {"team": "北", "count": "2", "count:right.name": "1", "records": "2"},
        {"team": "南", "count": "2", "count:right.name": "1", "records": "2"},
    ]


@pytest.mark.parametrize(
    ("records", "metric", "expected"),
    [
        ("A,9e29\nA,9e29\nB,1\n", "sum:v", {"g": "A", "sum:v": "1800000000000000000000000000000"}),
        ("A,0\nA,0\nB,0\nB,1e-18\n", "avg:v", {"g": "B", "avg:v": "0.0000000000000000005"}),
    ],
)
def test_extreme_numeric_rank_preserves_true_order(tmp_path, work, records, metric, expected):
    (work / "sales.csv").write_text("g,v\n" + records, encoding="utf-8")
    session = engine(tmp_path)
    ref = session.bind("sales.csv")["input_ref"]
    outcome = session.execute(
        {
            "input": ref,
            "steps": [
                {"op": "aggregate", "group_by": ["g"], "metrics": [metric]},
                {"op": "top_k", "field": metric, "k": 1},
            ],
        },
        "rank",
    )
    assert outcome["status"] == "succeeded", outcome
    assert outcome["rows"] == [expected]


def test_report_summary_tracks_only_cleaning_on_selected_branch(tmp_path, work):
    session = engine(tmp_path)
    ref = session.bind("sales.csv")["input_ref"]
    steps = [
        {"id": "clean", "op": "drop_invalid", "numeric": ["score"]},
        {
            "op": "aggregate",
            "group_by": ["team"],
            "metrics": [{"op": "sum", "field": "score", "as": "total"}, "count"],
        },
        {"id": "best", "op": "top_k", "field": "total", "k": 1},
        {"op": "drop_invalid", "from": ref, "numeric": ["team"]},
        {"op": "select", "from": "best", "fields": ["team", "total"]},
    ]
    plan = {"input": ref, "steps": steps}
    for result in (session.execute(plan, "best"), engine(tmp_path).execute(plan, "best")):
        assert result["rows"] == [{"team": "南", "total": "1.2"}]
        assert result["excluded_rows"] == 1
        summary = engine(tmp_path).inspect(result["result_ref"])["summary"]
        assert summary["excluded_rows"] == 1 and summary["metrics"] == ["total"]


def test_shared_cleaning_counted_once_when_report_branches_rejoin(tmp_path, work):
    session = engine(tmp_path)
    ref = session.bind("sales.csv")["input_ref"]
    steps = [
        {"id": "clean", "op": "drop_invalid", "numeric": ["score"]},
        {"id": "n", "op": "aggregate", "group_by": ["team"], "metrics": ["count"]},
        {"op": "aggregate", "from": "clean", "group_by": ["team"], "metrics": ["sum:score"]},
        {"op": "join", "right": "n", "key": "team"},
    ]
    table = session.execute({"input": ref, "steps": steps}, "both")["result_ref"]
    page = engine(tmp_path).inspect(table)
    assert page["rows"][0] == {"team": "北", "sum:score": "0.3", "right.count": "2"}
    assert page["summary"]["metrics"] == ["sum:score", "right.count"]
    assert page["summary"]["excluded_rows"] == 1
