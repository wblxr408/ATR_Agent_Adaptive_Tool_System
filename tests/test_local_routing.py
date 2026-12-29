"""Discovery and natural-language task routing at consumer boundaries."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

from atr.hook import hint
from atr.models import Intent
from atr.native import NativeSession


def test_real_mcp_domain_discovery_and_execution(tmp_path: Path) -> None:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    async def scenario():
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "atr.mcp_server", "--home", str(tmp_path / "control"), "--client", "codex"],
        )
        async with stdio_client(params) as (r, w), ClientSession(r, w) as client:
            await client.initialize()

            async def call(name, **kwargs):
                response = await client.call_tool(name, kwargs)
                assert not response.is_error, response.content
                data = response.structured_content
                return data.get("result", data)

            for query, tool, inputs, expected in [
                (
                    "去重",
                    "native.text",
                    {"operation": "unique_lines", "text": "A\nB\nA"},
                    ["A", "B"],
                ),
                (
                    "CSV转JSON",
                    "native.csv",
                    {"operation": "parse", "text": "code\n001"},
                    [{"code": "001"}],
                ),
                (
                    "按团队分组汇总销售额",
                    "native.table",
                    {
                        "operation": "aggregate",
                        "text": "团队,销售额\n甲,2\n甲,8\n乙,3\n",
                        "group_by": ["团队"],
                        "metrics": [{"op": "sum", "field": "销售额", "as": "total"}],
                    },
                    {
                        "aggregates": [{"团队": "甲", "total": 10}, {"团队": "乙", "total": 3}],
                        "total_rows": 3,
                        "matched_count": 3,
                    },
                ),
            ]:
                tools = (await call("atr_search", query=query, compact=True))["tools"]
                assert tools and tools[0]["tool_id"] == tool, (query, tools)
                result = await call(
                    "atr_run",
                    tool_id=tools[0]["tool_id"],
                    version=tools[0]["version"],
                    inputs=inputs,
                    business_key=tool,
                )
                assert result["output"]["value"] == expected
            assert not (await call("atr_search", query="native.table@v99"))["tools"]
            assert not (
                await call("atr_search", query="去重", inputs={"operation": "unique_lines"})
            )["tools"]

    asyncio.run(asyncio.wait_for(scenario(), 100))


@pytest.fixture(scope="module")
def session(tmp_path_factory):
    with NativeSession(tmp_path_factory.mktemp("p1") / "control") as native:
        yield native


@pytest.mark.parametrize(
    ("query", "tool"),
    [
        ("CSV 转 JSON", "native.csv"),
        ("Convert CSV to JSON", "native.csv"),
        ("保留顺序去重", "native.text"),
        ("remove duplicate lines", "native.text"),
        ("从 CSV 提取第二行的 score", "native.table"),
        ("group CSV by team and sum sales", "native.table"),
        ("比较两个 JSON 的差异", "native.diff"),
        ("找两个表中金额不一致的记录", "native.diff"),
        ("native.csv-json@v1", "native.csv-json"),
    ],
)
def test_discovery_ranks_by_operation(session, query, tool):
    hits = session.search(query)
    assert hits and hits[0]["tool_id"] == tool


def test_registry_contract_and_scope_are_applied_before_fuzzy_results(session):
    registry = session.runtime.registry
    assert not registry.search("去重", tool_versions={"native.csv": "v1"})
    assert not session.search("比较 JSON 差异", output_schema={"type": "string"})
    assert not session.search("去重", inputs={"operation": "sort_lines"})
    assert not session.search("请不要处理 CSV")
    assert not session.search("what is a CSV?")
    assert not session.search("CSVish")
    assert not session.search("native.csv@v777")
    assert session.search("native.csv@v1")[0]["tool_id"] == "native.csv"


def test_runtime_and_mcp_route_same_intent(session):
    arg = dict(
        operation="aggregate",
        rows=[{"team": "A", "score": 7}],
        group_by=["team"],
        metrics=[{"op": "sum", "field": "score", "as": "sum"}],
    )
    query = "按 team 汇总 score"
    decision = session.runtime.route(
        Intent(summary=query, inputs=arg, root_task_id=session.context.root_task_id),
        context=session.context,
    )
    assert decision.decision == "REUSE" and decision.selected == "native.table"
    assert decision.model_calls == 0
    assert session.search(query, inputs=arg)[0]["tool_id"] == decision.selected


def test_hook_skips_tiny_composite_requests_and_handles_larger_tables(session):
    short = "解析 CSV 并提取第二行的 score\nname,score\na,8\nb,41"
    assert hint({"prompt": short}, session.home) == {}
    assert hint({"prompt": "parse and select CSV\nid\n01"}, session.home) == {}
    prompt = "按团队分组汇总 CSV 销售额\n团队,销售额\n" + "甲,20\n" * 20
    answer = hint({"prompt": prompt}, session.home)["hookSpecificOutput"]["additionalContext"]
    assert len(answer) <= 150 and "native.table" in answer
    assert "甲,20" not in answer
    assert "atr_search" not in answer


def test_search_discovery_does_not_execute_and_never_changes_approval(session):
    prior = session.runtime.store.rows("SELECT id FROM runs WHERE review_run=0")
    saved = session.rules.pop("native.text")
    try:
        assert session.search("去重") == []
    finally:
        session.rules["native.text"] = saved
    assert session.runtime.store.rows("SELECT id FROM runs WHERE review_run=0") == prior


@pytest.mark.parametrize(
    "text",
    [
        "什么是 CSV 转 JSON？",
        "请不要去重",
        "explain how to sum sales by region",
        "Please do not analyze test failures",
        "只讲解一下如何按团队汇总销售额",
    ],
)
def test_bound_input_never_overrides_a_concept_or_refusal(text):
    from atr.local_routing import route_local

    result = route_local(text, refs=["input"])
    assert result["decision"] == "DIRECT" and result["inputs"] == {}


@pytest.mark.parametrize(
    "text",
    [
        "第 0 行的金额",
        "取第二行的不存在列",
        "按门店汇总金额",
        "按地区汇总",
        "按地区汇总金额并发送到邮箱",
        "按地区汇总金额并删除文件",
        "按地区汇总金额，导出 output.csv",
        "按地区汇总金额并分析下降的原因",
        "按地区汇总金额，筛选去年数据",
        "按地区汇总金额，排序倒数三名",
    ],
)
def test_incomplete_or_unsupported_requests_do_not_run_partial_plans(text):
    from atr.local_routing import route_local

    result = route_local(text, refs=["source"], columns=["地区", "金额"])
    assert result["decision"] in ("DIRECT", "DEFER") and result["inputs"] == {}


def test_no_selection_outside_bound_inputs_or_guessed_join_key():
    from atr.local_routing import route_local

    for text in ("按地区汇总金额", "比较两份表格", "取第二行的金额"):
        result = route_local(text, refs=["one", "two"], columns=["地区", "金额", "id"])
        assert result["decision"] == "DEFER"
    call = route_local(
        "读取 b.csv 的第 2 行金额",
        refs=["one", "two"],
        columns=["地区", "金额"],
        filenames=["a.csv", "b.csv"],
    )
    assert call["inputs"]["input"] == "two"


def test_top_k_and_allowed_export_use_only_the_bound_target():
    from atr.local_routing import route_local

    call = route_local(
        "按地区汇总金额，取金额最高的前 5 名，导出 CSV",
        refs=["one"],
        columns=["地区", "金额"],
        output="stats.csv",
    )
    assert call["decision"] == "COMPOSE"
    assert call["inputs"]["steps"] == [
        {"op": "aggregate", "group_by": ["地区"], "metrics": ["sum:金额"]},
        {"op": "top_k", "field": "sum:金额", "k": 5},
        {"op": "export", "format": "csv", "path": "stats.csv"},
    ]
    blocked = route_local("导出 JSON", refs=["one"], output="stats.csv")
    assert blocked["decision"] == "DEFER"


def test_history_is_not_an_authorization_and_can_veto_regressions():
    from atr.local_routing import route_local

    task = "按团队汇总金额"
    good = {"direct_tokens": 400, "atr_tokens": 100, "direct_success": 1, "atr_success": 1}
    assert route_local(task, history=good)["decision"] == "DIRECT"
    choices = {"refs": ["a"], "columns": ["团队", "金额"]}
    assert route_local(task, **choices, history=good)["decision"] == "LOCAL"
    for bad in ({"atr_tokens": 500}, {"atr_success": 0.7}, {"atr_tokens": float("nan")}):
        outcome = route_local(task, **choices, history={**good, **bad})
        assert outcome["decision"] == "DIRECT"


def test_natural_language_file_tasks_are_consumed_by_real_executor(tmp_path):
    from xml.etree import ElementTree

    from atr.local_routing import route_local
    from atr.local_workflows import LocalWorkflows

    root = tmp_path / "data"
    root.mkdir()
    (root / "sales.csv").write_text(
        "id,地区,金额,数量\n001,南,0.1,2\n002,北,3,1\n003,南,0.2,4\n", encoding="utf8"
    )
    api = LocalWorkflows(
        tmp_path / "state",
        root,
        task_id="nl",
        read_paths=["sales.csv"],
        write_paths=["top.json", "plot.svg"],
    )
    data = api.bind("sales.csv")

    def run(query, key, output=None):
        route = route_local(
            query,
            refs=[data["input_ref"]],
            columns=data["columns"],
            filenames=["sales.csv"],
            output=output,
        )
        assert route["operation"] == "workflow", route
        response = api.execute(route["inputs"], key)
        assert response["status"] == "succeeded", response
        return response

    assert run("提取第 2 个数据行的 id 列", "cell")["value"] == "002"
    assert run("统计 sales.csv 的数据行数，不含表头", "count")["value"] == 3
    assert run("按地区汇总数量", "qty")["rows"] == [
        {"地区": "北", "sum:数量": "1"},
        {"地区": "南", "sum:数量": "6"},
    ]
    run("按地区分组汇总金额，取前 1 名，导出 JSON", "top", "top.json")
    assert json.loads((root / "top.json").read_text(encoding="utf8")) == [
        {"地区": "北", "sum:金额": "3"}
    ]
    run("按地区汇总金额，导出 SVG 图表", "chart", "plot.svg")
    labels = list(ElementTree.parse(root / "plot.svg").getroot().itertext())
    assert "0.3" in labels and "南" in labels and "北" in labels


def test_natural_language_development_preserves_qualified_symbol(tmp_path):
    from atr.devtools import run_devtool
    from atr.local_routing import route_local

    (tmp_path / "demo.py").write_text("class Calc:\n    def add(self,x,y):\n        return x+y\n")
    task = route_local("定位函数：\x60Calc.add\x60 的定义，给出起始行号。", refs=["demo.py"])
    result = run_devtool(
        task["operation"], task["inputs"], workspace=tmp_path, allowed_paths=["demo.py"]
    )
    assert result["output"]["definitions"][0]["line"] == 2


@pytest.mark.parametrize(
    "text",
    [
        "把这些记录的演示文稿做成 PPT",
        "把原始 CSV 转成 JSON，导出 secrets.json",
        "按部门汇总金额，导出英文版和中文版",
        "只讨论该怎么做，导出 JSON",
        "导出全部，执行脚本",
    ],
)
def test_output_grant_is_not_a_command(text):
    from atr.local_routing import route_local

    task = route_local(text, refs=["source"], columns=["部门", "金额"], output="approved.json")
    assert task["decision"] in {"DIRECT", "DEFER"} and not task["inputs"]


def test_unbound_or_colliding_filenames_do_not_expand_request():
    from atr.local_routing import route_local

    kwargs = dict(refs=["ra", "rb"], columns=["sales", "SKU"], filenames=["a.csv", "data.csv"])
    assert route_local("count rows in data.csv", **kwargs)["inputs"]["input"] == "rb"
    assert route_local("count rows in beta.csv", **kwargs)["decision"] == "DEFER"
    assert (
        route_local("Count rows of missing.csv", refs=["ok"], filenames=["a.csv"])["decision"]
        == "DEFER"
    )
    reversed_inputs = route_local("compare data.csv with a.csv by SKU", **kwargs)
    assert reversed_inputs["inputs"]["input"] == "rb"
    assert reversed_inputs["inputs"]["steps"][0]["right"] == "ra"


def test_read_only_constraint_allows_pure_comparison():
    from atr.local_routing import route_local

    call = route_local(
        "不要修改文件，只按 id 对比两个表的差异", refs=["old", "new"], columns=["id"]
    )
    assert call["inputs"]["steps"] == [{"op": "diff", "key": "id", "right": "new"}]
    denied = route_local("不要对比文件，只给建议", refs=["old", "new"], columns=["id"])
    assert denied["decision"] == "DIRECT"


@pytest.mark.parametrize(
    ("text", "column", "row"),
    [
        ("从 inventory.csv 提取第 37 个数据行的 file 列，第一条数据算第 1 行。", "file", 36),
        ("第一条数据为第一行，请取第九行的金额", "金额", 8),
        ("请提取第 100 个数据行的 SKU；首条记录记为第 1 行，表头不算。", "SKU", 99),
    ],
)
def test_explicit_one_based_definition_is_not_an_extra_row_request(text, column, row):
    from atr.local_routing import route_local

    plan = route_local(
        text, refs=["A"], filenames=["inventory.csv"], columns=["file", "金额", "SKU"]
    )
    assert plan["inputs"]["steps"] == [{"op": "cell", "column": column, "row": row}]
    for other in ("第一条数据为第 0 行，取第九行的金额", "取第 5 行和第 1 行的金额"):
        assert route_local(other, refs=["A"], columns=["金额"])["decision"] == "DEFER"


def test_selected_source_owns_its_schema():
    from atr.local_routing import route_local

    kwargs = dict(
        refs=["r1", "r2"], filenames=["cash.csv", "hours.csv"], columns=["amount", "team"]
    )
    prompt = "按 team 汇总 hours.csv 的 hours 列"
    result = route_local(prompt, **kwargs)
    assert result["decision"] == "DEFER"
    result = route_local(
        prompt, **kwargs, columns_by_ref={"r1": ["amount", "team"], "r2": ["team", "hours"]}
    )
    assert result["inputs"] == {
        "input": "r2",
        "steps": [{"op": "aggregate", "group_by": ["team"], "metrics": ["sum:hours"]}],
    }


def test_schema_words_are_not_discovery_intents(session):
    assert not session.search("object")
    assert not session.search("properties array string")
    assert session.search("解析 CSV 并提取第二行的 score")[0]["tool_id"] == "native.table"
    assert session.search("分组统计平均数")[0]["tool_id"] == "native.table"
    assert not session.search("native.csv@future")


@pytest.mark.parametrize(
    "prompt",
    [
        "按团队汇总金额，并预测未来趋势",
        "汇总金额，换成美元",
        "按团队汇总金额，取前十名",
        "按团队汇总金额，取金额大于50的行",
        "汇总金额，只要华北地区",
        "汇总金额，保留两位小数",
        "按团队汇总金额，然后发邮件",
        "按团队和日期汇总金额",
    ],
)
def test_unsupported_constraints_never_silently_disappear(prompt):
    from atr.local_routing import route_local

    route = route_local(prompt, refs=["x"], columns=["金额", "团队", "地区", "日期"])
    assert route["decision"] in {"DIRECT", "DEFER"} and not route["inputs"]


def test_routing_respects_input_labels_and_export_request_separately():
    from atr.local_routing import route_local

    kwargs = dict(
        refs=["r"],
        columns=["report", "area", "bytes", "file", "sum"],
        filenames=["report.csv"],
        output="summary.xlsx",
    )
    for query in ["将 report.csv 按 area 分组汇总 bytes", "sum bytes by area in report.csv"]:
        call = route_local(query, **kwargs)
        assert call["inputs"]["steps"] == [
            {"op": "aggregate", "group_by": ["area"], "metrics": ["sum:bytes"]}
        ]
    for query in [
        "把 report.csv 转换成 XLSX",
        "convert report.csv to Excel",
        "导出为 summary.xlsx",
    ]:
        call = route_local(query, **kwargs)
        assert call["inputs"]["steps"] == [
            {"op": "export", "format": "xlsx", "path": "summary.xlsx"}
        ]
    for query in ["导出其它报表.xlsx", "导出 another.xlsx", "导出 SVG 并配置标题", "生成报告"]:
        assert not route_local(query, **kwargs)["inputs"]


def test_chinese_and_spaced_file_identification_never_uses_the_wrong_snapshot():
    from atr.local_routing import route_local

    kwargs = dict(refs=["r1", "r2", "r3"], filenames=["明细.csv", "成本.csv", "North Sales.csv"])
    for query, source in [
        ("请统计明细.csv 的数据行数", "r1"),
        ("Count rows of North Sales.csv", "r3"),
    ]:
        result = route_local(query, **kwargs)
        assert result["inputs"] == {"input": source, "steps": [{"op": "count"}]}
    for query in ("统计错误.csv 的行数", "count rows in ../sales.csv"):
        assert route_local(query, refs=["r1"], filenames=["sales.csv"])["decision"] == "DEFER"


def test_partial_plan_never_publishes_or_masks_other_conditions():
    from atr.local_routing import route_local

    for task in ("比较两个表，以 id 为主键并按部门汇总金额", "按 id 对比两表并去重"):
        route = route_local(task, refs=["A", "B"], columns=["id", "部门", "金额"])
        assert not route["inputs"]
    for task in ("导出每年第一季度的统计结果", "导出 token 数量并绘制散点图"):
        route = route_local(task, refs=["A"], columns=["id", "部门", "金额"], output="out.csv")
        assert not route["inputs"]


def test_real_desk_mixed_sources_do_not_consume_unrelated_records(tmp_path):
    from atr.desk import Desk

    root = tmp_path / "project"
    root.mkdir()
    (root / "app.log").write_text("ERROR disk unavailable\nWARNING high load\n", encoding="utf8")
    (root / "metrics.csv").write_text("team,score\nA,1\nB,2\n", encoding="utf8")
    (root / "api.py").write_text("def purchase(): return True\n", encoding="utf8")
    desk = Desk(
        tmp_path / "state", root, task_id="mixed", read_paths=["metrics.csv", "app.log", "api.py"]
    )
    result = desk.ask("分析日志错误", business_key="logs")
    assert result["output"]["lines"] == 2
    symbol = desk.ask("查找函数 purchase 的定义", business_key="symbol")
    assert symbol["output"]["files_analyzed"] == 1 and not symbol["output"]["skipped"]
    assert desk.ask("统计 CSV 数据行数", business_key="rows")["value"] == 2
    assert not desk.route("统计数据行数")["inputs"]
    assert not desk.route("分析 metrics.csv 中的日志错误")["inputs"]


def test_read_only_contract_does_not_cancel_the_requested_computation(tmp_path):
    from atr.desk import Desk

    root = tmp_path / "sales"
    root.mkdir()
    (root / "orders.csv").write_text("city,units,count\nBJ,1,10\nBJ,4,9\n", encoding="utf8")
    desk = Desk(
        tmp_path / "state",
        root,
        task_id="summary",
        read_paths=["orders.csv"],
        write_paths=["allowed.json"],
    )
    for i, query in enumerate(
        [
            "按 city 汇总 units。只输出 JSON。禁止联网和写文件。",
            "不要修改任何文件，按 city 汇总 units；不要联网。",
            "禁止写入文件、联网。按 city 汇总 units，结果以 JSON 格式返回。",
            "SUM units BY city. Return JSON only. Do not modify files or access the internet.",
        ]
    ):
        result = desk.ask(query, business_key=f"read-{i}")
        assert result.get("rows") == [{"city": "BJ", "sum:units": "5"}], result
    result = desk.ask(
        '统计数据行数。只返回 JSON {"count": 整数}。禁止联网或修改文件。', business_key="n"
    )
    assert result.get("value") == 2, result


@pytest.mark.parametrize(
    "request_text",
    [
        "按地区汇总收入并导出 JSON。禁止联网和写文件。",
        "不要按地区汇总收入，禁止联网。",
        "禁止联网和按地区汇总收入。",
        "禁止联网、写文件及汇总收入。",
        "按地区汇总收入，禁止读取文件，不要联网。",
        "Do not modify files or sum sales by city.",
        "Do not sum sales by city. Return only JSON.",
        "禁止联网和写文件。按地区汇总收入，只返回 JSON 并上传。",
        "不要修改文件，不要按地区汇总收入。",
    ],
)
def test_no_execution_or_export_when_negative_targets_the_action(request_text):
    from atr.local_routing import route_local

    result = route_local(
        request_text, refs=["x"], columns=["地区", "收入", "city", "sales"], output="allowed.json"
    )
    assert not result["inputs"]


def test_patch_summary_counts_added_and_deleted_lines_as_read_only_nouns(tmp_path):
    from atr.desk import Desk

    root = tmp_path / "code"
    root.mkdir()
    (root / "update.patch").write_text(
        "--- a/api.py\n+++ b/api.py\n@@ -1,2 +1,3 @@\n def ok():\n"
        "-    return False\n+    ready = True\n+    return ready\n",
        encoding="utf8",
    )
    (root / "metrics.csv").write_text("name\na\nb\nc\n", encoding="utf8")
    desk = Desk(
        tmp_path / "state", root, task_id="delta", read_paths=["update.patch", "metrics.csv"]
    )
    for i, text in enumerate(
        [
            "统计 update.patch 的新增行数和删除行数。禁止联网和写文件。",
            "请统计该补丁的新增、删除行数。只输出 JSON。",
            "Count lines added and removed in update.patch.",
        ]
    ):
        result = desk.ask(text, business_key=f"diff-{i}")
        assert result.get("output", {}).get("additions") == 2, result
        assert result["output"]["deletions"] == 1
    for text in [
        "删除 update.patch 文件。",
        "统计新增行数和删除行数，再删除补丁。",
        "统计更新，删除行数大于 3 的文件。",
        "统计 metrics.csv 的新增行数和删除行数。",
        "不要统计补丁的新增行数和删除行数。",
        "删除行数。",
    ]:
        assert not desk.route(text)["inputs"], text


def test_inline_samples_are_not_read_from_a_granted_file(tmp_path):
    from atr.desk import Desk

    root = tmp_path / "inventory"
    root.mkdir()
    (root / "source.csv").write_text("id,price\nA,400\nB,80\n", encoding="utf8")
    desk = Desk(tmp_path / "state", root, task_id="inline", read_paths=["source.csv"])
    for text in [
        "去重\nAlpha\nBeta\nGamma",
        "Deduplicate lines:\nAA\nBB",
        "读取第二行的 price\nid,price\nA,4\nB,5",
        "统计数据行数\n```csv\nid,price\n31,0\n```",
        "计算以下数据的平均 price：1,2,3,4",
        "去重：蓝、红、黄、蓝",
    ]:
        result = desk.ask(text, business_key="inline-example")
        assert result["status"] == "deferred" and result["model_calls"] == 0, result
    task = "提取 source.csv 第 2 行的 price\n只返回 JSON\n禁止联网和写文件"
    assert desk.ask(task, business_key="explicit-source")["value"] == "80"


@pytest.fixture
def inventory(tmp_path):
    from atr.desk import Desk

    root = tmp_path / "inventory"
    root.mkdir()
    (root / "snapshot.csv").write_text(
        "area,bytes,price\n"
        "A,10000,123\nA,16000,2\nA,2500,-1.01\nA,3500,0.02\n"
        "B,12000,7\nB,11000,1\nB,5000,3\n"
        "C,11500,-1.02\nC,4000,0.11\nC,10000,6\n"
        "D,50,-1.010000000000000001\n",
        encoding="utf8",
    )
    return Desk(tmp_path / "state", root, task_id="filter", read_paths=["snapshot.csv"])


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "筛选 bytes 大于 10000 的记录，按 area 分组汇总 bytes，取前 2 名。",
            [{"area": "B", "sum:bytes": "23000"}, {"area": "A", "sum:bytes": "16000"}],
        ),
        (
            "筛选 bytes >= 10000，按 area 分组统计行数。",
            [{"area": "A", "count": "2"}, {"area": "B", "count": "2"}, {"area": "C", "count": "2"}],
        ),
        (
            "筛选 bytes 小于 5000，按 area 分组计算 bytes 最大值。",
            [
                {"area": "A", "max:bytes": "3500"},
                {"area": "C", "max:bytes": "4000"},
                {"area": "D", "max:bytes": "50"},
            ],
        ),
        (
            "从 snapshot.csv 中筛选 price ≤ -1.01 的行；按 area 汇总 bytes。只返回 JSON。",
            [
                {"area": "A", "sum:bytes": "2500"},
                {"area": "C", "sum:bytes": "11500"},
                {"area": "D", "sum:bytes": "50"},
            ],
        ),
        (
            "Filter rows where price < -1.010000000000000001, group by area and sum bytes.",
            [{"area": "C", "sum:bytes": "11500"}],
        ),
        (
            "筛选 bytes 大于等于 10000，按 area 统计 price 平均值，前 1 名。禁止联网和写文件。",
            [{"area": "A", "avg:price": "62.5"}],
        ),
    ],
)
def test_desk_applies_numeric_filter_before_grouping_and_ranking(inventory, text, expected):
    result = inventory.ask(text, business_key="summary")
    assert result.get("rows") == expected, result
    assert result["status"] == "succeeded"


@pytest.mark.parametrize(
    "text",
    [
        "筛选 missing 大于 1，按 area 统计行数",
        "筛选 bytes 大于等于 10 MB，按 area 统计行数",
        "筛选 bytes 大于 10,000，按 area 统计行数",
        "筛选 bytes > 10 或 price > 15，按 area 统计行数",
        "筛选 bytes 大于 10 且低于 20，按 area 汇总 bytes",
        "筛选 bytes > 10，按 area 统计行数，只看 A 区",
        "筛选 bytes > 10，按 area 汇总 bytes，忽略空行",
        "筛选 bytes > 10，按 area 汇总 bytes，取前 K 名",
        "筛选 bytes > 10，按 area 汇总 bytes，取前 3.5 名",
        "筛选 bytes > 10，按 area 汇总 bytes，取前 2 名并去重",
        "筛选 bytes > 10，按 area 分组求和",
        "筛选 bytes > NaN，按 area 分组汇总 bytes",
        "筛选 price < 1.0000000000000000001，按 area 统计行数",
        "筛选 price 大于 10，按 area 统计行数，且仅计算周一",
        "按 area 汇总 bytes，再筛选 bytes 大于 10",
        "不要筛选 bytes 大于 10 的记录，按 area 统计行数",
        "筛选 bytes 大于 10，定位函数 find 的定义",
        "Filter price > 1, group by area and count only active rows",
    ],
)
def test_unresolved_conditions_cannot_fall_through_to_partial_execution(inventory, text):
    result = inventory.route(text)
    assert not result["inputs"], result


def test_filtered_reports_bind_only_granted_data_and_preserve_distinct_code_requests(tmp_path):
    from atr.desk import Desk

    root = tmp_path / "shop"
    root.mkdir()
    (root / "sales.csv").write_text("门店,金额,数量\n甲,5,2\n乙,6,0\n甲,7,4\n", encoding="utf8")
    (root / "code.py").write_text("def filter(): return 10\n", encoding="utf8")
    desk = Desk(tmp_path / "state", root, task_id="shop", read_paths=["sales.csv", "code.py"])
    result = desk.ask(
        "在 sales.csv 中筛选数量不少于2的记录，按门店计算金额均值", business_key="mean"
    )
    assert result.get("rows") == [{"门店": "甲", "avg:金额": "6"}], result
    assert not desk.route("筛选数量>2，按门店汇总金额，再定位函数 filter 的定义")["inputs"]
    assert not desk.route("在 code.py 中筛选数量大于2，按门店统计行数")["inputs"]
    definition = desk.ask("定位函数 filter 的定义", business_key="def")
    assert definition["output"]["definitions"][0]["line"] == 1
