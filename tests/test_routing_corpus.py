"""90 natural paraphrases. These test routing decisions, not model savings."""

import pytest


@pytest.mark.parametrize(
    "request_text",
    [
        "19+23 等于多少？",
        "What's 6 times 7?",
        "把 3.5 小时换算成分钟。",
        "今天是哪一天",
        "Translate 'failure' into Chinese.",
        "写个项目介绍。",
        "帮我起一个工程名字",
        "把这句话翻译成英语：去重",
        "解释一次失败的原因一般有哪些",
        "What is a CSV?",
        "CSV 和 JSON 的区别",
        "怎么用 Python 去重？",
        "如何按团队统计销售额？",
        "What is group by?",
        "Explain what a left join means",
        "不要导出 CSV。",
        "Do not process the attached file",
        "只讨论可行性，先不要处理数据",
        "只分析方案，不要汇总",
        "别去重，保留原始顺序。",
        "去重的原理是什么？",
        "请解释一下日志级别。",
        "Define an aggregation function.",
        "帮我总结这段文字",
        "Compare Python and Rust",
        "Please format my paragraph.",
        "CSV 只是标签，计算 7 + 12",
        "git status",
        "What are the differences between two tables?",
        "为什么要关注测试失败？",
        "Give examples of failing tests.",
        "How do I debug a failed build?",
        "我正在学习 JSON",
        "翻译一段关于 CSV 的介绍",
        "帮我写个关于数据的故事",
        "sort these numbers: 5, 2, 4",
        "算出 10 和 30 的平均数",
        "Tell me the time in Paris",
        "No file access; just explain regex.",
        "格式化 2026 年 12 月 29 日这个日期",
        "compare 2 and 5",
        "给我 CSV 转 JSON 的代码，不用执行",
        "去重\nA\nB\nA",
        "解析 CSV\nid,name\n1,小王",
        "从 CSV 提取第二行的 score\nname,score\na,8\nb,41",
        "Compute 19+23. CSV is an unrelated label.",
        "为何数组从 0 开始计数？",
        "讲解一下 Top K 算法",
        "Please summarize this conversation.",
        "Never call tools to find the answer.",
    ],
)
def test_small_requests_need_no_local_execution(request_text):
    from atr.local_routing import route_local

    result = route_local(request_text)
    assert result["decision"] == "DIRECT" and result["inputs"] == {}
    # A standing grant should not turn a short standalone or inline task
    # into processing an unrelated file or publishing an artifact.
    with_grant = route_local(
        request_text,
        refs=["orders"],
        filenames=["orders.csv"],
        columns=["name", "score", "销售额", "团队"],
        output="report.json",
    )
    assert not with_grant["inputs"], with_grant


@pytest.mark.parametrize(
    ("text", "row", "column"),
    [
        ("从 CSV 提取第二行的 score", 1, "score"),
        ("读取第 7 行商品名称", 6, "商品名称"),
        ("查第十二行的 SKU", 11, "SKU"),
        ("取第100行金额", 99, "金额"),
        ("select score from row 4", 3, "score"),
        ("Look up the SKU of the second data row.", 1, "SKU"),
        ("First row, column score", 0, "score"),
        ("请把第３行的 SKU 取出来", 2, "SKU"),
    ],
)
def test_cell_lookups(text, row, column):
    from atr.local_routing import route_local

    call = route_local(text, refs=["A"], columns=["score", "商品名称", "SKU", "金额"])
    assert call["operation"] == "workflow"
    assert call["inputs"]["input"] == "A"
    assert call["inputs"]["steps"] == [{"op": "cell", "row": row, "column": column}]


@pytest.mark.parametrize(
    ("text", "groups", "metrics"),
    [
        ("按团队分组汇总销售额", ["团队"], ["sum:销售额"]),
        ("根据商品统计总金额", ["商品"], ["sum:金额"]),
        ("按区域统计订单数", ["区域"], ["count"]),
        ("每个商品的平均单价", ["商品"], ["avg:单价"]),
        ("按商品计算金额最大值", ["商品"], ["max:金额"]),
        ("按区域统计最低单价", ["区域"], ["min:单价"]),
        ("group by team and sum sales", ["team"], ["sum:sales"]),
        ("average price by product", ["product"], ["avg:price"]),
        ("COUNT rows per region", ["region"], ["count"]),
        ("group CSV by team, calculate total sales", ["team"], ["sum:sales"]),
        ("按 team 汇总 sales", ["team"], ["sum:sales"]),
        ("sum sales", [], ["sum:sales"]),
    ],
)
def test_grouped_or_scalar_metrics(text, groups, metrics):
    from atr.local_routing import route_local

    call = route_local(
        text,
        refs=["source"],
        columns=[
            "团队",
            "销售额",
            "商品",
            "金额",
            "区域",
            "单价",
            "team",
            "sales",
            "product",
            "price",
            "region",
        ],
    )
    assert call["operation"] == "workflow"
    assert call["inputs"]["steps"] == [{"op": "aggregate", "group_by": groups, "metrics": metrics}]


@pytest.mark.parametrize(
    ("text", "refs", "step"),
    [
        ("对比两个 CSV 的差异，按 id 匹配", ["a", "b"], {"op": "diff", "right": "b", "key": "id"}),
        (
            "Compare both tables by SKU",
            ["left", "right"],
            {"op": "diff", "right": "right", "key": "SKU"},
        ),
        ("CSV行去重，保持原顺序", ["a"], {"op": "unique"}),
        ("保留每个 SKU 的第一条记录，按 SKU 去重", ["a"], {"op": "unique", "fields": ["SKU"]}),
        ("remove duplicate rows", ["a"], {"op": "unique"}),
        ("count all rows", ["a"], {"op": "count"}),
        ("统计数据行数", ["a"], {"op": "count"}),
        ("合并两份表格，追加行", ["a", "b"], {"op": "union", "right": "b"}),
    ],
)
def test_table_operations(text, refs, step):
    from atr.local_routing import route_local

    call = route_local(text, refs=refs, columns=["id", "SKU"])
    assert call["inputs"] == {"input": refs[0], "steps": [step]}


@pytest.mark.parametrize(
    ("text", "filename", "operation", "params"),
    [
        ("分析 pytest 测试失败", "run.log", "test.diagnose", {}),
        ("Diagnose failed tests", "ci.log", "test.diagnose", {}),
        ("汇总日志中的异常", "app.log", "log.analyze", {}),
        ("Find repeated log errors", "a.log", "log.analyze", {}),
        ("定位构建失败", "build.txt", "build.diagnose", {}),
        ("Why did this build fail?", "make.log", "build.diagnose", {}),
        ("查找函数 parse_csv 的定义", "code.py", "repo.symbol", {"symbol": "parse_csv"}),
        (
            "Find definition of NativeSession.run",
            "native.py",
            "repo.symbol",
            {"symbol": "NativeSession.run"},
        ),
        (
            "修改函数 calculate_total 会影响哪些调用？",
            "orders.py",
            "repo.impact",
            {"symbol": "calculate_total"},
        ),
        ("Find references to User.read", "handle.py", "repo.impact", {"symbol": "User.read"}),
        ("读取第 42 到 57 行", "code.py", "context.retrieve", {"start_line": 42, "end_line": 57}),
        ("Show lines 2-12", "result.log", "context.retrieve", {"start_line": 2, "end_line": 12}),
    ],
)
def test_development_operations(text, filename, operation, params):
    from atr.local_routing import route_local

    call = route_local(text, refs=["opaque"], filenames=[filename])
    assert call["operation"] == operation
    assert call["inputs"] == {"paths": ["opaque"], **params}
