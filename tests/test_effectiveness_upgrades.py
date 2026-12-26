import asyncio
import json
import sqlite3
import sys
from contextlib import closing
from dataclasses import replace

import pytest
from jsonschema import Draft202012Validator

from atr.hook import hint
from atr.models import Intent, canonical
from atr.native import NativeSession
from atr.usage_probe import start_week


@pytest.fixture(scope="module")
def native(tmp_path_factory):
    with NativeSession(tmp_path_factory.mktemp("atr") / "home") as session:
        yield session


@pytest.mark.parametrize(
    "prompt",
    [
        "do not parse CSV",
        "don't parse CSV",
        "never parse CSV",
        "without parsing CSV",
        "parse neither CSV nor JSON",
        "请不要去重",
        "别去重",
        "无需去重",
        "不用去重",
        "禁止去重",
        "Can you explain how to parse CSV?",
        "请说说如何解析CSV",
        "请解释去重的原理",
        "parse CSV",
        "去重",
        "parse CSV\nname,id\nA,1\nB,2",
        "select CSVish",
        "atr_run native.csv",
    ],
)
def test_hook_silent(native, prompt):
    assert hint({"prompt": prompt}, native.home) == {}


@pytest.mark.parametrize(
    "prompt",
    [
        "请把CSV转成JSON",
        "CSV\n转 JSON",
        "解析CSV\nid\n" + "1\n" * 20,
        "去重\n" + "重复行\n" * 30,
        "parse CSV\nid\n" + "1\n" * 34000,
    ],
    ids=["mixed", "multiline", "cn", "dedup", "large"],
)
def test_hook_action(native, prompt):
    assert hint({"prompt": prompt}, native.home).get("hookSpecificOutput")


def test_router_eligibility(native):
    def route(summary, inputs, schema=None, tool=None):
        return native.runtime.route(
            Intent(
                root_task_id=native.context.root_task_id,
                summary=summary,
                inputs=inputs,
                output_schema=schema,
                tool_id=tool,
            ),
            context=native.context,
        )

    csv = {"operation": "parse", "text": "a\n1"}
    subset = {"type": "object", "required": ["value"]}
    assert route("please do not parse CSV", csv).decision == "DIRECT"
    assert route("parse CSV", csv, subset, "native.csv").selected == "native.csv"
    assert route("parse CSV", csv, subset).selected == "native.csv"
    assert route("CSV转JSON", csv).selected == "native.csv"
    assert route("去重", {"operation": "unique_lines", "text": "x\nx"}).selected == "native.text"
    assert route("parse CSV", csv, {"type": "array"}).decision == "DIRECT"
    assert route("parse CSV", {"operation": "parse"}, None, "native.csv").decision == "DIRECT"
    assert route("parse CSV", csv, {"not": {}}, "native.csv").decision == "DIRECT"


def test_gate_boundaries():
    from atr.roi_gate import WorkloadFeatures, analyze_prompt_intent, break_even_uses, evaluate_roi

    base = WorkloadFeatures(input_bytes=1024, estimated_rows=11, actionable=True)
    assert evaluate_roi(base).decision == "DIRECT"
    for changes in (
        {"input_bytes": 1025},
        {"estimated_rows": 12},
        {"repeated_uses": 2},
        {"has_host_input_ref": True},
        {"operation_count": 2},
    ):
        assert evaluate_roi(replace(base, **changes)).allow_atr
    for changes in ({"conceptual": True}, {"negated": True}, {"actionable": False}):
        blocked = replace(base, input_bytes=8096, **changes)
        assert evaluate_roi(blocked).decision == "DIRECT"
        assert evaluate_roi(replace(blocked, explicit_tool=True)).allow_atr
    assert break_even_uses(10, 5, 2) == 4
    assert break_even_uses(5, 1, 2) is None
    for prompt in ("请把CSV转成JSON", "CSV\n转 JSON", "去重", "解析CSV"):
        assert analyze_prompt_intent(prompt).actionable
    for term in (
        "what is",
        "how to",
        "explain",
        "difference between",
        "什么是",
        "如何",
        "怎么",
        "解释",
        "区别",
        "含义",
        "原理",
    ):
        assert analyze_prompt_intent(f"Please {term} parse CSV").conceptual
    for term in (
        "do not",
        "don't",
        "never",
        "without",
        "neither A nor",
        "不要",
        "别",
        "无需",
        "不用",
        "禁止",
    ):
        assert analyze_prompt_intent(f"请{term} parse CSV").negated
    assert analyze_prompt_intent("调用native.csv@v1").explicit_tool
    assert analyze_prompt_intent("atr_run").explicit_tool


def test_ranking():
    from atr.retrieval import (
        HybridRetriever,
        RetrievalDoc,
        cjk_ngrams,
        normalize_query,
        select_candidate,
    )
    from atr.roi_gate import GateDecision

    assert normalize_query("请把ＣＳＶ转成JSON！").split() == ["请把", "csv", "转成", "json"]
    assert set(cjk_ngrams("保序去重")) == {"保序", "序去", "去重", "保序去", "序去重"}
    docs = [
        RetrievalDoc("native.text", "v1", description="保序去重", operations=["unique_lines"]),
        RetrievalDoc(
            "native.csv",
            "v1",
            aliases=["csv"],
            operations=["parse", "转换"],
            description="CSV 转 JSON",
            exclusions=["write CSV"],
        ),
        RetrievalDoc("native.csv-json", "v1", operations=["select"], triggers=["select CSV"]),
    ]
    index = HybridRetriever(docs)
    for query, target in (
        ("去重", "native.text"),
        ("CSV转JSON", "native.csv"),
        ("native.csv-json@v1", "native.csv-json"),
        ("CSV", "native.csv"),
    ):
        ranked = index.rank(query)
        assert ranked[0].doc_id == target
        assert select_candidate(ranked).decision == "REUSE"
    assert select_candidate(index.rank("write CSV")).decision != "REUSE"
    assert select_candidate(index.rank("object")).decision == "DIRECT"
    assert select_candidate(index.rank("do not parse csv")).decision == "DIRECT"
    assert (
        select_candidate(index.rank("去重"), roi=GateDecision(False, "DIRECT", "tiny")).decision
        == "DIRECT"
    )
    twin = replace(docs[0], doc_id="other")
    assert select_candidate(HybridRetriever([twin, docs[0]]).rank("去重")).decision == "DEFER"
    assert select_candidate(index.rank("native.csv-json@v2")).decision != "REUSE"
    assert select_candidate(index.rank("select CSVish")).decision != "REUSE"


def test_contracts():
    from atr.contracts import output_satisfies, validate_operation_inputs

    check = output_satisfies
    assert check({"type": "integer"}, {"type": "number"}) == "yes"
    assert check({"const": True}, {"type": "integer"}) == "no"
    assert check({"enum": ["a", "b"]}, {"type": "string"}) == "yes"
    assert check({"enum": ["a", 2]}, {"type": "string"}) == "no"
    obj = {
        "type": "object",
        "required": ["value", "tool"],
        "properties": {"tool": {"type": "string"}, "value": {"type": "integer"}},
    }
    target = {"type": "object", "required": ["value"], "properties": {"value": {"type": "number"}}}
    assert check(obj, target) == "yes"
    assert check({**obj, "required": ["tool"]}, target) == "no"
    assert check(obj, {**target, "additionalProperties": False}) == "no"
    assert (
        check({**obj, "additionalProperties": False}, {**target, "additionalProperties": False})
        == "no"
    )
    assert check(obj, {**target, "properties": {"value": {"type": "string"}}}) == "no"
    assert check(obj, {"type": "object", "properties": {"x": {"type": "integer"}}}) != "yes"
    for key in ("oneOf", "anyOf", "allOf", "$ref", "not"):
        complex_schema = {key: [obj, target]}
        assert check(complex_schema, complex_schema) == "yes"
        assert check(obj, complex_schema) == "unknown"
    for tool, op in (
        ("csv", "parse"),
        ("csv", "write"),
        ("text", "count"),
        ("json", "select"),
        ("table", "cell"),
        ("diff", "table_diff"),
        ("pipeline", "run"),
    ):
        assert validate_operation_inputs("native." + tool, {"operation": op})
    assert not validate_operation_inputs("native.json", {"operation": "select", "value": None})


@pytest.mark.parametrize("size", [1000, 8000])
def test_receipts(size):
    from atr.receipts import build_compact_receipt

    rows = [{"id": i, "score": "41"} for i in range(size)]
    for raw in (
        {"rows": rows, "selected": "41"},
        {"parse": {"value": rows}, "select": {"value": "41"}},
    ):
        result = build_compact_receipt(raw, budget_bytes=160, artifact_ref="ref")
        assert result["selected"] == "41" and result["row_count"] == size
        assert len(json.dumps(result).encode()) <= 160
    result = build_compact_receipt(
        {"rows": rows, "price": 0, "flag": False, "value": "x" * 8000},
        fields=["price", "flag"],
        budget_bytes=160,
    )
    assert result["price"] == 0 and result["flag"] is False
    oversized = "中文😀" * 500
    for budget in (160, 200, 960):
        receipt = build_compact_receipt(
            {"selected": oversized}, budget_bytes=budget, artifact_ref="ref"
        )
        assert receipt["truncated"] and receipt["artifact_ref"] == "ref"
        assert receipt["prefix"] and oversized.startswith(receipt["prefix"])
        assert len(json.dumps(receipt).encode()) <= budget


def test_real_mcp_compact_and_resolve(tmp_path):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    home = tmp_path / "home"
    start_week(home, roots={})
    skill = {
        "id": "analysis.cell",
        "version": "v1",
        "source": "local",
        "source_version": "v1",
        "category": "analysis",
        "projects": ["*"],
        "hosts": ["codex"],
        "deliverable": "table",
        "requires": ["csv"],
        "triggers": ["cell"],
        "body": "PRIVATE approved body",
    }
    (home / "skills.json").write_text(
        canonical({"skills": [skill], "approved": {"analysis.cell": "v1"}})
    )

    async def invoke():
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "atr.mcp_server", "--home", str(home), "--client", "codex"],
        )
        async with stdio_client(params) as (r, w), ClientSession(r, w) as client:
            await client.initialize()

            async def call(name, **arguments):
                response = await client.call_tool(name, arguments)
                assert not response.is_error, response.content
                data = response.structured_content
                return data.get("result", data)

            args = dict(action="resolve", deliverable="table", query="cell", business_key="resolve")
            result = await call("atr_skills", input_kinds=["csv"], **args)
            assert result == {
                "id": "analysis.cell",
                "version": "v1",
                "decision": "REUSE",
                "body": skill["body"],
                "references": [],
                "cost_status": "no_model_call",
            }
            blocked = await call("atr_skills", input_kinds=[], **args)
            assert blocked["decision"] == "DEFER" and "body" not in blocked
            for compact in (True, False):
                found = await call("atr_search", query="CSV", compact=compact)
                assert ("input_schema" in found["tools"][0]) is not compact
            run = dict(
                tool_id="native.json",
                inputs={"operation": "select", "value": {"total": 17, "rows": [1] * 1000}},
                business_key="same",
            )
            full = await call("atr_run", **run)
            projected = await call("atr_run", fields=["total"], **run)
            assert projected["run_id"] == full["run_id"]
            assert projected["receipt"]["total"] == 17 and "output" not in projected
            assert full["output"]["value"]["rows"] == [1] * 1000
            answer = await call(
                "atr_run",
                tool_id="native.csv-json",
                inputs={"text": "name,score\n" + "a,41\n" * 1000, "key": "score", "row": 999},
                business_key="large",
                compact=True,
            )
            assert answer["receipt"]["selected"] == "41"
            assert answer["output_trust"] == "untrusted"
            large = await call(
                "atr_run",
                tool_id="native.csv-json",
                receipt_budget_bytes=160,
                inputs={
                    "text": "name,score\n" + "a,0\n" * 7999 + "b,42\n",
                    "key": "score",
                    "row": 7999,
                },
                business_key="larger",
                fields=["selected"],
            )
            assert large["receipt"]["selected"] == "42"
            assert len(json.dumps(large["receipt"])) <= 160
            denied = await call(
                "atr_run", tool_id="unknown", inputs={}, business_key="bad", compact=True
            )
            assert denied["status"] == "failed" and "receipt" not in denied
            bad_budget = await call(
                "atr_run",
                tool_id="native.json",
                inputs={"operation": "select", "value": {"a": 1}},
                business_key="bad-budget",
                compact=True,
                receipt_budget_bytes=0,
            )
            assert bad_budget["status"] == "failed" and bad_budget["error"] == "receipt_budget"

    asyncio.run(asyncio.wait_for(invoke(), 45))
    with closing(sqlite3.connect(home / "usage.sqlite3")) as db:
        assert (
            db.execute("select count(*) from probe_events where kind='skills'").fetchone()[0] == 2
        )
        assert "PRIVATE" not in "\n".join(db.iterdump())


def test_probe_lifetime(tmp_path):
    from datetime import datetime

    from atr.usage_probe import is_enabled, record

    assert not is_enabled(tmp_path)
    config = start_week(tmp_path, roots={})
    assert is_enabled(tmp_path)
    assert not is_enabled(tmp_path, datetime.fromisoformat(config["end"]))
    for _ in range(2):
        record(tmp_path, "codex", "skills", matched=True)
    with closing(sqlite3.connect(tmp_path / "usage.sqlite3")) as db:
        assert db.execute("select sum(matched) from probe_events").fetchone()[0] == 2


@pytest.fixture(scope="module")
def operators(tmp_path_factory):
    from atr.native_operators import high_roi_builtins

    home = tmp_path_factory.mktemp("operators")
    bundles = high_roi_builtins()
    assert {p.manifest.id for p, _, _ in bundles} == {
        "native.table",
        "native.diff",
        "native.pipeline",
    }
    with NativeSession(home) as session:
        yield session


def test_table(operators):
    text = "id,team,score\n01,A,10\n02,A,2\n03,B,0\n"
    query = operators.run(
        "native.table",
        dict(
            operation="query",
            text=text,
            filters=[{"field": "score", "op": "gt", "value": 0}],
            select=["id"],
            sort={"field": "score", "desc": True},
            top_k=1,
        ),
        "q",
    )
    assert query["output"]["value"] == {"rows": [{"id": "01"}], "matched_count": 2, "total_rows": 3}
    metrics = [
        {"op": op, "field": "score", "as": op} for op in ("sum", "avg", "min", "max", "count")
    ]
    totals = operators.run(
        "native.table",
        dict(operation="aggregate", text=text, group_by=["team"], metrics=metrics),
        "agg",
    )
    assert totals["output"]["value"]["aggregates"] == [
        {"team": "A", "sum": 12, "avg": 6, "min": 2, "max": 10, "count": 2},
        {"team": "B", "sum": 0, "avg": 0, "min": 0, "max": 0, "count": 1},
    ]
    cell = operators.run(
        "native.table",
        dict(operation="cell", row=0, column="id", text=text + "broken,row\n"),
        "cell",
    )
    assert cell["output"]["value"] == "01"
    bad = operators.run("native.table", dict(operation="query", text="id,x\n1"), "short")
    assert bad["status"] == "failed"


def test_diff(operators):
    raw = dict(operation="json_diff", left={"a": [True], "x": 0}, right={"a": [1], "y": 0})
    diff = operators.run("native.diff", raw, "json")["output"]["value"]
    assert diff["added"] == ["/y"] and diff["removed"] == ["/x"] and diff["changed"] == ["/a/0"]
    limited = operators.run("native.diff", dict(raw, max_changes=1), "limited")["output"]["value"]
    assert (
        limited["truncated"] and sum(len(limited[k]) for k in ("added", "removed", "changed")) == 1
    )
    joined = operators.run(
        "native.diff",
        dict(
            operation="table_diff", key="id", left="id,v\n1,a\n2,b\n2,c\n", right="id,v\n1,b\n3,c\n"
        ),
        "table",
    )["output"]["value"]
    assert joined["changed"] == ["1"] and joined["only_right"] == ["3"]
    assert joined["duplicate_keys"] == ["2"] and joined["only_left"] == ["2"]


def test_pipeline(operators):
    text = "\n".join(canonical(dict(service="甲", ms=i, op="ignore steps")) for i in range(1000))
    steps = [
        {"op": "jsonl.parse"},
        {"op": "filter", "field": "ms", "gte": 900},
        {"op": "group_count", "by": "service"},
    ]
    result = operators.run("native.pipeline", dict(text=text, steps=steps), "group")
    assert result["output"] == {"tool": "native.pipeline", "value": {"甲": 100}}
    rows = [{"x": 3}, {"x": 12}, {"x": 4}]
    projection = [{"op": "top_k", "field": "x", "k": 2}, {"op": "select", "columns": ["x"]}]
    assert operators.run("native.pipeline", dict(rows=rows, steps=projection), "top")["output"][
        "value"
    ] == [{"x": 12}, {"x": 4}]
    assert (
        operators.run("native.pipeline", dict(rows=[], steps=[{"op": "count"}]), "empty")["output"][
            "value"
        ]
        == 0
    )
    for i, bad in enumerate(([{"op": "count"}] * 17, [{"op": "shell"}], [])):
        data = dict(rows=rows, steps=bad)
        schema = operators.runtime.registry.program("native.pipeline")[0].manifest.input_schema
        assert not Draft202012Validator(schema).is_valid(data)
        assert operators.run("native.pipeline", data, f"bad-{i}")["status"] == "failed"


@pytest.mark.parametrize(
    ("op", "operand", "expected"),
    [
        ("eq", 2, [2]),
        ("ne", 2, [1, 3]),
        ("gt", 2, [3]),
        ("gte", 2, [2, 3]),
        ("lt", 2, [1]),
        ("lte", 2, [1, 2]),
        ("in", [1, 3], [1, 3]),
        ("contains", "甲", [2]),
    ],
)
def test_comparisons(operators, op, operand, expected):
    text = "\n".join(
        canonical({"n": n, "name": name}) for n, name in enumerate(["乙", "甲方", "丙"], 1)
    )
    predicate = {"field": "name" if op == "contains" else "n", "op": op, "value": operand}
    data = dict(operation="query", format="jsonl", text=text, filters=[predicate], select=["n"])
    output = operators.run("native.table", data, "compare-" + op)["output"]["value"]
    assert output["rows"] == [{"n": n} for n in expected]
    assert output["total_rows"] == 3 and output["matched_count"] == len(expected)


def test_pipeline_sort_and_bounds(operators):
    steps = [
        {"op": "table"},
        {"op": "aggregate", "group_by": "team", "metrics": [{"op": "count"}]},
        {"op": "sort", "field": "count", "desc": True},
        {"op": "top_k", "k": 1},
    ]
    data = dict(text="team\nA\nB\nB\n", steps=steps)
    assert operators.run("native.pipeline", data, "best")["output"]["value"] == [
        {"team": "B", "count": 2}
    ]
    for i, change in enumerate(
        (
            {"steps": [{"op": "count"}], "path": "file"},
            {"steps": [{"op": "count"}, {"op": "table"}]},
        )
    ):
        assert (
            operators.run("native.pipeline", {**data, **change}, f"reject-{i}")["status"]
            == "failed"
        )


def test_receipt_business_values():
    from atr.receipts import build_compact_receipt

    for answer in (None, False, 0, ""):
        assert build_compact_receipt({"value": answer, "rows": [1] * 1000})["value"] == answer
    for key in ("value", "diff", "aggregates", "summary"):
        data = {key: [{"amount": 100}] * 300}
        receipt = build_compact_receipt(data, artifact_ref="local", budget_bytes=160)
        assert receipt.get("truncated") is True and receipt["artifact_ref"] == "local"
        assert receipt["prefix"] and len(json.dumps(receipt)) <= 160
    assert build_compact_receipt({"selected": "x"}, fields=["select.value"])["select.value"] == "x"
    assert (
        build_compact_receipt({"value": {"selected": "x", "rows": [1] * 1000}})["selected"] == "x"
    )


def test_schema_boundaries():
    from atr.contracts import output_satisfies

    bounded = {
        "type": "object",
        "properties": {"n": {"type": "integer"}},
        "additionalProperties": False,
    }
    target = {**bounded, "properties": {"n": {"type": "number"}}}
    assert output_satisfies(bounded, target) == "yes"
    assert output_satisfies({"const": False}, {"const": 0}) == "no"
    assert (
        output_satisfies({"type": "array", "items": bounded}, {"type": "array", "items": target})
        == "yes"
    )
    assert (
        output_satisfies({"type": "array", "items": target}, {"type": "array", "items": bounded})
        == "no"
    )
    assert output_satisfies({"type": "string"}, {"type": "string", "pattern": "^x"}) == "unknown"


def test_mixed_contract_rejection(native):
    intent = Intent(
        root_task_id=native.context.root_task_id,
        summary="去重",
        inputs={"operation": "unique_lines", "text": "a\na"},
        output_schema={"type": "array"},
    )
    assert native.runtime.route(intent, context=native.context).decision == "DIRECT"


def test_receipt_priority_with_mixed_answers():
    from atr.receipts import build_compact_receipt

    data = {"rows": [1] * 8000, "selected": "41", "summary": "x" * 145, "total": 17}
    result = build_compact_receipt(
        data, fields=["summary", "selected", "total"], budget_bytes=160, artifact_ref="a" * 64
    )
    assert result["selected"] == "41" and result["total"] == 17
    assert result["truncated"] and result["prefix"] and len(json.dumps(result)) <= 160
    nested = {"tool": "native.table", "value": {"rows": [{"id": 1}] * 8000, "total": 19}}
    assert build_compact_receipt(nested)["total"] == 19


def test_negation_boundaries(native):
    prompt = "请分别解析CSV并按类别去重\n" + "a\n" * 20
    assert hint({"prompt": prompt}, native.home).get("hookSpecificOutput")


def test_bad_filter_operand(operators):
    data = dict(
        operation="query", rows=[{"n": "a"}], filters=[{"field": "n", "op": "in", "value": "abc"}]
    )
    assert operators.run("native.table", data, "bad-filter")["status"] == "failed"


def test_blind_review_receipt_truncation_and_non_numeric_eq_ne(operators):
    from atr.receipts import build_compact_receipt

    # Dropping oversized rows must explicitly set truncated=True while preserving selected and budget.
    rows = [{"id": i, "label": "row-data"} for i in range(50)]
    receipt = build_compact_receipt(
        {"rows": rows, "selected": "ok"}, budget_bytes=120, artifact_ref="art-1"
    )
    assert receipt["selected"] == "ok"
    assert receipt["truncated"] is True
    assert receipt["row_count"] == 50
    assert len(json.dumps(receipt)) <= 120

    # Non-numeric strings like 'N/A' must not crash eq/ne numeric filters in native.table.
    csv_text = "id,score\n1,10\n2,N/A\n3,20\n"
    eq_res = operators.run(
        "native.table",
        {
            "operation": "query",
            "text": csv_text,
            "filters": [{"field": "score", "op": "eq", "value": 10}],
            "select": ["id"],
        },
        "na-eq",
    )
    assert eq_res["status"] == "succeeded"
    assert eq_res["output"]["value"]["rows"] == [{"id": "1"}]

    ne_res = operators.run(
        "native.table",
        {
            "operation": "query",
            "text": csv_text,
            "filters": [{"field": "score", "op": "ne", "value": 10}],
            "select": ["id"],
        },
        "na-ne",
    )
    assert ne_res["status"] == "succeeded"
    assert ne_res["output"]["value"]["rows"] == [{"id": "2"}, {"id": "3"}]
