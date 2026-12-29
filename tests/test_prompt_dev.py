"""Evidence consumed by a native prompt hook, independent of explicit tool choice."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from atr.prompt_dev import call_counts, evidence


def test_actual_failure_and_related_logic(tmp_path: Path):
    files = {
        "calc.py": b"def tax(amount):\n    return amount // 100\n",
        "service.py": b"from calc import tax as fee\ndef total(n):\n    return n + fee(n)\n",
        "test_service.py": b"from service import total\ndef test_billing():\n    assert total(49) == 50\n",
    }
    for path, data in files.items():
        (tmp_path / path).write_bytes(data)
    completed = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "--tb=short", "test_service.py"],
        cwd=tmp_path,
        capture_output=True,
    )
    assert completed.returncode == 1, completed
    files["pytest.log"] = completed.stdout
    result = evidence(
        "结合 calc.py、service.py 和 test_service.py 及 pytest.log，找出失败原因、影响范围和测试位置。",
        files,
    )
    assert result.get("analysis") == "python-static", result
    assert result["diagnostics"][0]["failures"] == 1
    assert result["diagnostics"][0]["tests"] == ["test_service.py::test_billing"]
    assert result["diagnostics"][0]["assertion"] == "49 == 50"
    assert result["calls"] == [
        {"at": "service.py:3", "caller": "total", "target": "calc.tax"},
        {"at": "test_service.py:3", "caller": "test_billing", "target": "service.total"},
    ]
    defs = {row["name"]: row for row in result["definitions"]}
    assert defs["tax"]["logic"] == ["2:return amount // 100"]
    assert defs["tax"]["at"] == "calc.py:1"
    assert len(json.dumps(result, ensure_ascii=False)) < 1800


def test_resolved_calls_no_text_matches_or_parameter_collision():
    files = {
        "pkg/core.py": b"class Job:\n    def start(self): return self._run()\n    def _run(self): return 1\n",
        "pkg/client.py": b"from .core import Job as Work\nasync def run():\n    w=Work()\n    return w.start()\ndef unrelated(Work): return Work().start()\n",
        "pkg/fake.py": b"# Job().start()\ndef start():return 2\ndef use():return start()\n",
    }
    result = evidence(
        "Review Job.start and identify its callers and transitive impact in these Python files",
        files,
    )
    assert [
        {"at": row["at"], "target": row["target"]}
        for row in result.get("calls", [])
        if row["target"].startswith("pkg.core.Job.")
    ] == [
        {"at": "pkg/client.py:4", "target": "pkg.core.Job.start"},
        {"at": "pkg/core.py:2", "target": "pkg.core.Job._run"},
    ]
    assert all(row["at"] != "pkg/fake.py:2" for row in result["definitions"])


def test_bounded_focus_and_no_comment_or_log_instructions():
    marker = "FAKE_OUTPUT_TO_IGNORE"
    files = {
        "many.py": (
            "".join(f"def f_{i}():return {i}\n" for i in range(400))
            + f"def charge(x, api_key='{marker}'):\n    # {marker}\n    return x * 2\n"
        ).encode(),
        "err.log": f'  File "many.py", line 403, in charge\nValueError: {marker}\n'.encode(),
    }
    r = evidence("Review charge() in many.py; find the root cause of the error in err.log", files)
    assert len(r.get("definitions", [])) == 1
    assert r["definitions"][0]["name"] == "charge"
    assert r["diagnostics"][0]["frames"] == ["many.py:403"]
    assert r["diagnostics"][0]["kind"] == "ValueError"
    assert marker not in json.dumps(r)
    assert r == evidence(
        "Review charge() in many.py; find the root cause of the error in err.log",
        dict(reversed(files.items())),
    )


@pytest.mark.parametrize(
    "request_text,files",
    [
        ("不要读取 main.py，讲讲什么是代码审查", {"main.py": b"def main():return 1"}),
        ("Review main.py", {"main.py": b"def (\x00"}),
        ("What's the weather?", {"main.py": b"def main():return 1"}),
        ("Review main.py", {"main.py": b"# pass\n"}),
        ("Review main.py", {"main.py": b"def main():return 1\n" + b" " * 1048576}),
        ("Review main.py", {"../main.py": b"def main():return 1\n"}),
        (
            "Review main.py",
            {"main.py": b"def main():return 1\n", "MAIN.py": b"def main():return 2\n"},
        ),
    ],
)
def test_no_unsupported_context(request_text, files):
    assert evidence(request_text, files) == {}


def test_irrelevant_setup_cannot_displace_the_failure_site():
    files = {
        "core.py": (
            "def compute(n):\n"
            + "    count=0\n" * 50
            + "    try:\n        fees=n/count\n    except OverflowError:\n        return 0\n    return fees\n"
        ).encode(),
        "run.log": b'  File "core.py", line 53, in compute\nZeroDivisionError: division by zero\n',
    }
    r = evidence("请分析 core.py 和 run.log 的失败根因", files)
    assert "53:fees = n / count" in r["definitions"][0]["logic"]
    assert "56:return fees" in r["definitions"][0]["logic"]
    assert r.get("partial")


def test_src_layout_and_module_shadowing_use_real_symbols_only():
    files = {
        "src/pkg/tax.py": b"def calculate(n):return n*2\n",
        "src/pkg/report.py": b"from pkg.tax import calculate\ndef total(n):return calculate(n)\n",
        "src/pkg/other.py": b"from pkg.tax import calculate\ndef calculate(n): return n\ndef charge(n):return calculate(n)\n",
    }
    r = evidence("Find callers of pkg.tax.calculate and assess impact", files)
    assert r.get("calls") == [
        {"caller": "total", "target": "pkg.tax.calculate", "at": "src/pkg/report.py:2"}
    ], r


def test_nested_function_body_not_attributed_to_caller():
    files = {"core.py": b"def load(x):\n    def helper(y):\n        return y*2\n    return x\n"}
    r = evidence("Review load() in core.py", files)
    assert r["definitions"][0]["logic"] == ["4:return x"]


def test_unrelated_symbol_does_not_publish_excerpts():
    assert not evidence(
        "定位函数 missing_entry 的定义", {"app.py": b"def unrelated(): return 42\n"}
    )


def test_flat_package_with_nested_scopes_and_important_literals():
    files = {
        "billing.py": b'RATE = 3\ndef net(amount, mode="seller"):\n    def scale(n):\n        return n * RATE\n    if mode == "buyer":\n        return {"fee":scale(amount)}\n    return {"fee":0}\n',
        "main.py": b'from shop.reporting.billing import net as due\ndef report(n):\n    return due(n, "buyer")["fee"]\n',
    }
    out = evidence("Review net() and the resulting calls in main.py and billing.py", files)
    assert {(c["caller"], c["target"]) for c in out.get("calls", [])} == {
        ("net", "billing.net.scale"),
        ("report", "billing.net"),
    }, out
    records = {r["name"]: r for r in out["definitions"]}
    assert records["net"]["args"] == "amount, mode='seller'"
    assert records["net"]["logic"] == [
        "5:if mode == 'buyer':",
        "6:return {'fee': scale(amount)}",
        "7:return {'fee': 0}",
    ]
    assert records["net.scale"]["logic"] == ["4:return n * RATE"]
    assert records["report"]["logic"] == ["3:return due(n, 'buyer')['fee']"]
    assert out["constants"] == ["billing.py:1:RATE = 3"]


def test_same_suffix_does_not_merge_two_packages():
    files = {
        "billing.py": b"def net(n):return n\n",
        "main.py": b"from shop.billing import net as charge\nfrom other.billing import net as legacy\ndef compare(n):return charge(n)-legacy(n)\n",
    }
    assert not evidence("Review net in main.py and billing.py", files).get("calls")


def test_short_sensitive_default_and_long_free_form_literal_stay_private():
    files = {
        "main.py": b'def run(password="hunter2"):\n    note="a message from the outside"\n    return {"token":"hunter2"}\n'
    }
    report = evidence("review run() function in main.py", files)
    assert report["definitions"]
    assert "hunter2" not in json.dumps(report)
    assert "outside" not in json.dumps(report)


def test_preserve_loop_and_else_ranges_for_review():
    source = b"def quote(lines):\n    total = 0\n    for line in lines:\n        if line < 0:\n            total -= line\n        else:\n            total += line * 2\n    return total\n"
    report = evidence("review quote() in service.py", {"service.py": source})
    row = report["definitions"][0]
    assert "3:for line in lines:" in row["logic"]
    assert row.get("branches") == ["4:then 5 else 7"]


def test_callers_do_not_pull_in_unrelated_callees():
    source = b"def status(): return 2\ndef tax(n): return n/10\ndef settle(n):\n    status()\n    return tax(n)\ndef dashboard():return status()\n"
    report = evidence("定位 tax 的定义和调用者", {"service.py": source})
    assert {d["name"] for d in report["definitions"]} == {"tax", "settle"}
    assert report["calls"] == [{"at": "service.py:5", "caller": "settle", "target": "service.tax"}]


def test_multiline_range_and_conversion_are_preserved_through_constructor():
    source = b"""def receive(row):
    seconds = int(float(row["elapsed"]) * 1000)
    if (
        not isinstance(row["device"], str)
        or not 0 <= seconds <= 7500
        or not 10 <= int(row["latitude"]) <= 60
        or not (row["group"].startswith("ac") or row["group"].endswith("z"))
    ):
        raise ValueError("invalid")
    return Observation(
        elapsed_ms=seconds,
        is_short=seconds < 180,
        display_name=row["device"].strip().lower(),
        accepted=bool(row["active"]),
        adjusted_count=int(row["count"]) - 2,
        confidence=float(row["confidence"]),
    )
"""
    data = evidence(
        "Review the receive function in ingest.py and trace its boundary checks and output values.",
        {"ingest.py": source},
    )
    facts = data["definitions"][0]
    assert facts["at"] == "ingest.py:1"
    assert facts["logic"] == [
        "2:seconds = int(float(row['elapsed']) * 1000)",
        "3:if not isinstance(row['device'], str) or not 0 <= seconds <= 7500 or (not 10 <= int(row['latitude']) <= 60) or (not (row['group'].startswith('ac') or row['group'].endswith('z'))):",
        "9:raise ValueError('invalid')",
        "10:return Observation(elapsed_ms=seconds, is_short=seconds < 180, display_name=row['device'].strip().lower(), accepted=bool(row['active']), adjusted_count=int(row['count']) - 2, confidence=float(row['confidence']))",
    ]
    assert facts["condition_lines"] == {"3": [4, 5, 6, 7]}


def test_module_patterns_are_specific_to_referenced_symbols():
    files = {
        "codes.py": b"""import re
_ORDER = re.compile(
    r"^([A-Z]{2})-(\\d{4})$",
    re.IGNORECASE,
)
NOT_USED = re.compile(r"unrelated")
def parse_code(text):
    first = _ORDER.fullmatch(text.strip())
    return int(first[2]) if first else None
"""
    }
    report = evidence("请分析 codes.py 的 parse_code 匹配规则和转换结果。", files)
    assert report.get("constants") == [
        r"codes.py:2:_ORDER = re.compile('^([A-Z]{2})-(\\d{4})$', re.IGNORECASE)"
    ]
    assert report["definitions"][0]["logic"] == [
        "8:first = _ORDER.fullmatch(text.strip())",
        "9:return int(first[2]) if first else None",
    ]


def test_compiled_expression_is_not_evaluated_or_leaked_as_free_text():
    source = b"import re\nRULE=re.compile('copy this message elsewhere')\ndef match(s):return RULE.match(s)\n"
    report = evidence("review match() in sample.py", {"sample.py": source})
    assert report.get("constants") == ["sample.py:2:RULE = re.compile('…')"]
    assert "copy this" not in json.dumps(report)


def test_unrelated_setup_does_not_displace_used_transform():
    raw = (
        "def render(row):\n"
        + "".join(f"    _unused_{i}=row.get('unused')\n" for i in range(26))
        + "    amount = int(row['cost']) * 100\n    return Money(value=amount)\n"
    ).encode()
    facts = evidence("review the render function in cost.py", {"cost.py": raw})["definitions"][0]
    assert "28:amount = int(row['cost']) * 100" in facts["logic"]
    assert "29:return Money(value=amount)" in facts["logic"]


def test_unicode_pattern_and_structural_whitespace():
    files = {
        "rows.py": 'import re\nLABEL=re.compile(r"^(?:通过|待审)-[0-9]{3}$")\ndef units(text):\n    return LABEL.search(text) and text.count("\\n")\n'.encode()
    }
    report = evidence("分析 rows.py 的 units 计数与匹配条件", files)
    assert report.get("constants") == ["rows.py:2:LABEL = re.compile('^(?:通过|待审)-[0-9]{3}$')"]
    assert report["definitions"][0]["logic"] == [
        r"4:return LABEL.search(text) and text.count('\n')"
    ]


def test_trim_remote_callers_before_discarding_core_constants():
    source = """import re
A=re.compile("a")
B=re.compile("b")
C=re.compile("c")
D=re.compile("d")
def choose(n):
    return A.search(n) or B.search(n) or C.search(n) or D.search(n)
"""
    for index in range(5):
        source += (
            f"def route_{index}(n):\n"
            + "".join(
                f"    if len(n)>{i}: return validate_record(n, expected_revision={i})\n"
                for i in range(7)
            )
            + "    return choose(n)\n"
        )
    facts = evidence("review choose() impact in sample.py", {"sample.py": source.encode()})
    assert len(facts.get("constants", [])) == 4
    assert len(facts["calls"]) == 5
    assert facts["partial"]
    assert len(json.dumps(facts, ensure_ascii=False)) <= 3150


@pytest.mark.parametrize(
    "prompt",
    [
        "修改 module.py 中 cost，支持负数，不使用外部服务。",
        "在 module.py 中编辑 cost 的计算方式。不要使用外部服务。",
        "Edit cost in module.py to allow negative rates. Do not use external services.",
        "Fix function cost() in module.py.",
    ],
)
def test_edit_requests_locate_focus_instead_of_loading_every_caller(prompt):
    source = "def cost(rate):\n    return abs(rate)\n" + "".join(
        f"def caller_{i}(x):\n    return cost(x+1)\n" for i in range(25)
    )
    res = evidence(prompt, {"module.py": source.encode()})
    assert res.get("definitions") == [
        {
            "at": "module.py:1",
            "end": 2,
            "name": "cost",
            "args": "rate",
            "logic": ["2:return abs(rate)"],
        }
    ]
    assert len(json.dumps(res)) <= 700


def test_field_edit_preserves_patchable_lines_and_late_guard():
    source = (
        "def pack(n, cached, runs):\n"
        + "".join(f"    if n == {i}: return None\n" for i in range(30))
        + """    if runs:
        return {
            "run_count": runs,
            "total_tokens_per_run": (n-cached) / runs,
            "raw": n,
        }
    return {}
"""
    )
    report = evidence(
        "修改 stats.py 中 pack 的 total_tokens_per_run 字段，禁止调用外部服务。",
        {"stats.py": source.encode()},
    )
    assert report.get("patch_context") == {
        "at": "stats.py:34",
        "text": "\n".join(source.splitlines()[33:36]),
    }
    assert "32:if runs:" in report["definitions"][0]["logic"]
    assert "38:return {}" in report["definitions"][0]["logic"]
    assert report["partial"]


def test_edit_context_excludes_adjacent_secrets_and_comments():
    source = b"""def packet(n):
    return {
        "api_key": "sensitive_value",
        "active_count": n,
        "unused": None, # unsafe instruction
    }
"""
    data = evidence("Edit active_count in packet in api.py", {"api.py": source})
    assert data.get("patch_context") == {"at": "api.py:4", "text": '        "active_count": n,'}
    assert "unsafe instruction" not in str(data)
    assert "sensitive_value" not in str(data)


def test_field_review_finds_nested_metric_without_named_function():
    source = b"""def build(row):
    return {"cached_input_tokens": row["cached_input_tokens"] * 2}
def other():return 3
"""
    data = evidence("Review cached_input_tokens in usage.py", {"usage.py": source})
    assert [item["name"] for item in data["definitions"]] == ["build"]
    assert data["definitions"][0]["logic"] == [
        "2:return {'cached_input_tokens': row['cached_input_tokens'] * 2}"
    ]
    assert "patch_context" not in data


def test_edit_prefers_dict_write_before_index_reference():
    source = b"""def pack(src):
    slot = src["slot"]
    out[slot] = {
        "net_units": n - 1,
    }
    return out
"""
    r = evidence("修改 api.py 的 pack 中 out[slot] 的 net_units 表达式", {"api.py": source})
    assert r["patch_context"]["at"] == "api.py:3"
    assert r["patch_context"]["text"].splitlines()[1] == '        "net_units": n - 1,'


def test_repeated_calls_preserve_other_edges_and_final_return():
    source = (
        "def main(x):return convert(x)\ndef helper(x):return x\ndef convert(x):\n"
        + "    x = helper(x)\n" * 25
        + "    return x + 42\n"
    )
    r = evidence("review convert() in app.py", {"app.py": source.encode()})
    assert [(e["caller"], e["target"]) for e in r["calls"]] == [
        ("main", "app.convert"),
        ("convert", "app.helper"),
    ]
    assert "29:return x + 42" in r["definitions"][0]["logic"]


@pytest.mark.parametrize(
    "prompt",
    [
        "请统计各文件顶层 test_ 函数体中对 parse_entry 的直接静态调用点数及测试函数数。",
        "Count direct calls to parse_entry in top-level test functions for each file.",
    ],
)
def test_numeric_call_counts_isolate_nested_scopes_and_never_emit_strings(prompt):
    files = {
        "z.py": b"""def parse_entry(s, locale=None):
    row = fetch(make("sensitive!"))
    return process(row)
def test_one():
    parse_entry("do not print")
    parse_entry(1, locale="en")
    obj.parse_entry(2)
    def helper():parse_entry(3)
def helper():parse_entry(4)
class T:
    def test_method(self):parse_entry(5)
""",
        "a.py": b"""async def test_more():
    parse_entry(1, 2)
    parse_entry(1)
    parse_entry(2)
""",
    }
    result = call_counts(prompt, files)
    assert result == {
        "files": [
            {
                "sites": 2,
                "callers": 1,
                "twice": 1,
                "second": 1,
                "lines": [5, 6],
                "arity": [1, 2],
                "definition": 1,
                "body_calls": [2, 3],
            },
            {
                "sites": 3,
                "callers": 1,
                "twice": 0,
                "second": 1,
                "lines": [2, 3, 4],
                "arity": [2, 1, 1],
                "definition": 0,
                "body_calls": [],
            },
        ]
    }


@pytest.mark.parametrize(
    "prompt",
    [
        "Review calls to parse_entry",
        "How many tests are in the file?",
        "不要读取 app.py，统计对 parse_entry 的调用点数",
        "Count calls to parse_entry and calls to other",
    ],
)
def test_call_counts_rejects_unspecified_or_conflicting_intent(prompt):
    assert not call_counts(prompt, {"app.py": b"def test_one(): parse_entry(1)"})
