import os
import subprocess
import sys
from pathlib import Path

import pytest

from atr.devtools import run_devtool


def inspect_files(root, op, files, **params):
    reply = run_devtool(op, params, workspace=root, allowed_paths=files)
    assert reply["status"] == "succeeded", reply
    assert reply["output_trust"] == "untrusted"
    return reply["output"]


def test_diagnose_real_pytest_failure_and_read_evidence(tmp_path):
    (tmp_path / "test_result.py").write_text(
        'import pytest\n\ndef parse():\n    raise ValueError("missing team")\n'
        '@pytest.mark.parametrize("n", [1,2])\ndef test_input(n):\n    parse()\n'
        "def test_ok():\n    assert 2 + 2 == 4\n"
    )
    # Run only our own fixture, in an isolated interpreter, not repository tests.
    result = subprocess.run(
        [sys.executable, "-I", "-m", "pytest", "-q", "--tb=short", "--color=yes", "test_result.py"],
        cwd=tmp_path,
        capture_output=True,
        env={**os.environ, "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1", "PYTEST_ADDOPTS": ""},
        timeout=45,
        check=False,
    )
    assert result.returncode == 1, result.stderr
    (tmp_path / "test.log").write_bytes(result.stdout)
    out = inspect_files(tmp_path, "test.diagnose", ["test.log"], exit_code=result.returncode)
    assert (out["outcome"], out["exit_code"], out["passed"], out["failures"]) == (
        "failed",
        1,
        1,
        2,
    )
    assert out["group_count"] == 1
    group = out["groups"][0]
    assert (group["kind"], group["message"], group["count"]) == ("ValueError", "missing team", 2)
    assert group["tests"] == ["test_result.py::test_input[1]", "test_result.py::test_input[2]"]
    assert group["location"] == "test_result.py:4"
    assert out["first_error"]["path"] == "test.log"
    line = out["first_error"]["line"]
    context = inspect_files(
        tmp_path, "context.retrieve", ["test.log"], start_line=line, end_line=line
    )
    assert context["text"] == result.stdout.decode().splitlines()[line - 1]


@pytest.mark.parametrize("traceback", ["short", "line"])
def test_pytest_does_not_count_diff_hints_or_chained_causes_as_extra_cases(tmp_path, traceback):
    (tmp_path / "test_sample.py").write_text(
        "def test_success(): assert 1 == 1\n"
        "def test_failure(): assert [1,2,3] == [1,2,4]\n"
        "def test_error():\n"
        "    try: raise ValueError('missing row')\n"
        "    except ValueError as e: raise RuntimeError('empty input') from e\n"
    )
    result = subprocess.run(
        [sys.executable, "-I", "-m", "pytest", "-q", f"--tb={traceback}", "-rN", "test_sample.py"],
        cwd=tmp_path,
        capture_output=True,
        env={**os.environ, "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1", "PYTEST_ADDOPTS": ""},
        timeout=45,
        check=False,
    )
    assert result.returncode == 1, result.stderr
    (tmp_path / "test.log").write_bytes(result.stdout)
    out = inspect_files(tmp_path, "test.diagnose", ["test.log"])
    assert (out["failures"], out["passed"], out["errors"]) == (2, 1, 0)
    assert [g["kind"] for g in out["groups"]] == ["AssertionError", "RuntimeError"]
    assert out["groups"][0]["location"].endswith("test_sample.py:2")
    assert out["groups"][1]["location"].endswith("test_sample.py:5")
    assert out["groups"][1]["message"] == "empty input"
    assert out["first_error"]["kind"] == "AssertionError"


def test_real_unittest_reports_failed_and_errored_cases_separately(tmp_path):
    (tmp_path / "cases.py").write_text(
        "import unittest\n"
        "class Tests(unittest.TestCase):\n"
        "    def test_success(self): self.assertEqual(1, 1)\n"
        "    def test_failure(self): self.assertEqual(1, 2)\n"
        "    def test_error(self): raise ValueError('missing input')\n"
        "    @unittest.skip('offline')\n"
        "    def test_remote(self): pass\n"
        "unittest.main()\n"
    )
    result = subprocess.run(
        [sys.executable, "-I", "cases.py"], cwd=tmp_path, capture_output=True, timeout=45
    )
    assert result.returncode == 1, result.stderr
    (tmp_path / "cases.log").write_bytes(result.stderr)
    out = inspect_files(tmp_path, "test.diagnose", ["cases.log"])
    assert (out["failures"], out["passed"], out["errors"], out["skipped"]) == (1, 1, 1, 1)
    assert out["outcome"] == "failed"
    assert out["first_error"]["kind"] == "ValueError"
    assert [(g["kind"], g["tests"]) for g in out["groups"]] == [
        ("ValueError", ["__main__.Tests.test_error"]),
        ("AssertionError", ["__main__.Tests.test_failure"]),
    ]


def test_passed_unittest_with_expected_failures_and_skips(tmp_path):
    (tmp_path / "test.log").write_text(
        ".xs\nRan 3 tests in 0.004s\n\nOK (skipped=1, expected failures=1)\n"
    )
    out = inspect_files(tmp_path, "test.diagnose", ["test.log"])
    assert (out["outcome"], out["passed"], out["skipped"]) == ("passed", 1, 1)
    assert out["groups"] == []


def test_multiple_logs_bounded_groups_and_failure_survives_final_success(tmp_path):
    (tmp_path / "a.log").write_text(
        "FAILED tests/a.py::test_one - TypeError: invalid type\n"
        "FAILED tests/a.py::test_two - ValueError: missing\n"
        "ERROR tests/a.py::test_setup - RuntimeError: bad fixture\n"
        "2 failed, 6 passed, 1 warning, 1 error in 1.3s\n"
        "Process exited with code 1\n"
    )
    (tmp_path / "b.log").write_text("4 passed in 0.1s\nexit code: 0\n")
    out = inspect_files(tmp_path, "test.diagnose", ["a.log", "b.log"], limit=1)
    assert out["failures"] == 2 and out["passed"] == 10 and out["errors"] == 1
    assert out["warnings"] == 1 and out["outcome"] == "failed" and out["exit_code"] == 1
    assert out["group_count"] == 3 and len(out["groups"]) == 1 and out["truncated"]
    assert out["first_error"]["kind"] == "TypeError"


def test_build_positions_real_world_formats(tmp_path):
    (tmp_path / "build.log").write_text(
        "src/main.cpp:13:4: warning: unused value\n"
        "src/main.cpp:22:8: error: cannot convert int to string\n"
        "src/main.cpp:22:8: error: cannot convert int to string\n"
        "src/main.ts(10,3): error TS2322: Type 'string' is not assignable\n"
        "error[E0308]: mismatched types\n  --> src/lib.rs:23:8\n"
        "module.py:90: error: incompatible types  [assignment]\n"
        "exit code 2\n"
    )
    out = inspect_files(tmp_path, "build.diagnose", ["build.log"])
    assert (out["failures"], out["warnings"], out["exit_code"]) == (5, 1, 2)
    assert out["first_error"]["location"] == "src/main.cpp:22:8"
    assert out["first_error"]["line"] == 2
    assert out["groups"][0]["count"] == 2
    assert {g["location"] for g in out["groups"]} == {
        "src/main.cpp:22:8",
        "src/main.ts:10:3",
        "src/lib.rs:23:8",
        "module.py:90",
    }


def test_log_counts_and_ranges_under_load(tmp_path):
    with (tmp_path / "server.log").open("w", encoding="utf-8") as f:
        f.write("INFO ready\n" * 30000)
        f.write("INFO " + "x" * 200000 + "\n")
        f.write("[ERROR] missing customer token=abc456\n" * 4000)
        f.write("WARN retry slow\n")
        f.write('{"level":"ERROR","message":"联系超时","timestamp":123}\n')
    out = inspect_files(tmp_path, "log.analyze", ["server.log"])
    assert out["first_error"]["line"] == 30002 and out["failures"] == 4001
    assert out["groups"][0]["count"] == 4000
    assert out["groups"][1]["message"] == "联系超时"
    assert out["warnings"] == 1 and out["truncated"]
    assert "abc456" not in str(out)
    page = inspect_files(
        tmp_path, "context.retrieve", ["server.log"], start_line=30002, end_line=30004, limit=2
    )
    assert page["next_line"] == 30004 and page["truncated"]
    assert "abc456" not in page["text"]
    assert [line.partition("=")[0] for line in page["text"].splitlines()] == [
        "[ERROR] missing customer token",
        "[ERROR] missing customer token",
    ]


def test_no_invented_pass_empty_summary_or_exit(tmp_path):
    path = tmp_path / "result.log"
    path.write_text("Begin build\n")
    assert inspect_files(tmp_path, "build.diagnose", [path.name])["outcome"] == "unknown"
    assert (
        inspect_files(tmp_path, "build.diagnose", [path.name], exit_code=7)["outcome"] == "failed"
    )
    path.write_text("12 passed, 2 skipped in 0.13s\n")
    out = inspect_files(tmp_path, "test.diagnose", [path.name])
    assert out["outcome"] == "passed" and out["passed"] == 12 and out["skipped"] == 2
    assert out["exit_code"] is None and not out["groups"] and out["first_error"] is None


def test_code_impact_with_alias_and_no_textual_false_positives(tmp_path):
    (tmp_path / "metrics.py").write_text(
        "def add(a: int, b: int = 0) -> int:\n    return a + b\n"
        "class Stats:\n    def add(self, x):\n        return x + 1\n"
        "raise RuntimeError('never import workspace code')\n"
    )
    (tmp_path / "test_metrics.py").write_text(
        "from metrics import add as plus\n"
        "def test_one():\n    assert plus(1, 2) == 3\n"
        'def test_two():\n    assert "add" != "other"\n'
    )
    files = ["metrics.py", "test_metrics.py"]
    out = inspect_files(tmp_path, "repo.symbol", files, symbol="Stats.add")
    assert len(out["definitions"]) == 1
    d = out["definitions"][0]
    assert (d["name"], d["line"], d["end_line"]) == ("Stats.add", 4, 5)
    assert d["signature"] == "def add(self, x)"
    out = inspect_files(tmp_path, "repo.impact", files, symbol="metrics.add")
    assert out["affected_tests"] == ["test_metrics.py::test_one"]
    assert any(
        r["scope"] == "test_one" and r["line"] == 3 and r["kind"] == "call"
        for r in out["references"]
    )
    assert not any(r["scope"] == "test_two" for r in out["references"])


def test_impact_tracks_local_instances_including_reassignment(tmp_path):
    (tmp_path / "metrics.py").write_text("class Stats:\n    def add(self, x): return x + 1\n")
    (tmp_path / "test_metrics.py").write_text(
        "from metrics import Stats as Metrics\n"
        "def test_stats():\n    s = Metrics()\n    assert s.add(1) == 2\n"
        "def test_shadow():\n    s = Metrics()\n    s = set()\n    s.add(2)\n"
        "def test_unrelated(s):\n    s.add(3)\n"
    )
    out = inspect_files(
        tmp_path, "repo.impact", ["metrics.py", "test_metrics.py"], symbol="metrics.Stats.add"
    )
    assert out["affected_tests"] == ["test_metrics.py::test_stats"]
    assert [(r["kind"], r["line"]) for r in out["references"]] == [("call", 4)]


def test_impact_does_not_confuse_parameter_or_assignment_with_import(tmp_path):
    (tmp_path / "test_metrics.py").write_text(
        "from metrics import add as plus\n"
        "def test_callback(plus):\n    plus(1, 2)\n"
        "def test_local():\n    plus = lambda x: x\n    plus(1)\n"
        "def test_actual():\n    assert plus(1, 2) == 3\n"
    )
    out = inspect_files(tmp_path, "repo.impact", ["test_metrics.py"], symbol="metrics.add")
    assert out["affected_tests"] == ["test_metrics.py::test_actual"]


def test_diff_pair_and_unified_patch(tmp_path):
    (tmp_path / "before.py").write_text("def price():\n    return 1\n")
    (tmp_path / "after.py").write_text("def price():\n    return 2\n")
    out = inspect_files(tmp_path, "repo.diff", ["before.py", "after.py"])
    assert (out["additions"], out["deletions"]) == (1, 1)
    assert out["changed_symbols"] == ["price"]
    (tmp_path / "input.patch").write_text(
        "diff --git a/pkg/service.py b/pkg/service.py\n"
        "--- a/pkg/service.py\n+++ b/pkg/service.py\n"
        "@@ -1,2 +1,3 @@ def price():\n def price():\n-    return 1\n"
        "+    total = 2\n+    return total\n"
    )
    patch = inspect_files(tmp_path, "repo.diff", ["input.patch"])
    assert (patch["additions"], patch["deletions"]) == (2, 1)
    assert patch["hunks"][0]["path"] == "pkg/service.py"


@pytest.mark.parametrize("name", ["../outer.log", "other.log", ".env", "a.log:secret", "/abs"])
def test_grants_and_exclusions(tmp_path, name):
    for file in ["other.log", ".env"]:
        (tmp_path / file).write_text("ERROR hidden")
    out = run_devtool(
        "context.retrieve",
        {"paths": [name]},
        workspace=tmp_path,
        allowed_paths=["a.log", ".env", "a.log:secret", "../outer.log", "/abs"],
    )
    assert out["status"] == "failed" and out["error"] == "permission_denied"
    assert "hidden" not in str(out)


def test_inspect_actual_atr_tree():
    out = inspect_files(
        Path(__file__).parents[1],
        "repo.symbol",
        ["atr/native.py", "atr/service.py"],
        symbol="NativeSession.search",
    )
    (d,) = out["definitions"]
    assert d["path"] == "atr/native.py" and d["name"] == "NativeSession.search"
    assert d["end_line"] > d["line"]


def test_no_failure_from_error_mentions_in_healthy_logs(tmp_path):
    (tmp_path / "server.log").write_text(
        "2026-02-03 INFO last error code was 404\n[DEBUG] no warning raised\n"
        "INFO: users can report failed attempts\n"
    )
    out = inspect_files(tmp_path, "log.analyze", ["server.log"], exit_code=0)
    assert (out["failures"], out["warnings"], out["outcome"]) == (0, 0, "passed")


def test_no_false_merge_of_paired_location_errors(tmp_path):
    (tmp_path / "tests.log").write_text(
        "__ first __\na.py:12: in sample\nE   ValueError: bad\n"
        "__ second __\nb.py:63: in sample\nE   ValueError: bad\n"
        "FAILED test_a.py::test_a - ValueError: bad\n"
        "FAILED test_b.py::test_b - ValueError: bad\n2 failed in 0.1s"
    )
    out = inspect_files(tmp_path, "test.diagnose", ["tests.log"])
    assert [(r["location"], r["tests"]) for r in out["groups"]] == [
        ("a.py:12", ["test_a.py::test_a"]),
        ("b.py:63", ["test_b.py::test_b"]),
    ]


def test_unsupported_code_is_disclosed(tmp_path):
    (tmp_path / "fine.py").write_text("def calculate(): return 42\n")
    (tmp_path / "broken.py").write_text("def unfinished(")
    out = inspect_files(tmp_path, "repo.impact", ["fine.py", "broken.py"], symbol="calculate")
    assert out["files_analyzed"] == 1 and out["skipped"] == ["broken.py"]
    assert out["truncated"]


def test_retrieve_only_plain_csv_source(tmp_path):
    (tmp_path / "table.csv").write_text("group,count\nA,2\nB,3\n")
    out = inspect_files(tmp_path, "context.retrieve", ["table.csv"], start_line=2, end_line=3)
    assert out["text"] == "A,2\nB,3"
    (tmp_path / "table.csv").write_text('group,"password"\nA,nonpublic\n')
    blocked = run_devtool(
        "context.retrieve", {"start_line": 2}, workspace=tmp_path, allowed_paths=["table.csv"]
    )
    assert blocked["status"] == "failed" and "nonpublic" not in str(blocked)
