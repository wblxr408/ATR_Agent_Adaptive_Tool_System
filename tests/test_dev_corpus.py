"""Sixty deterministic consumer tasks. Not a model benchmark or confidence estimate."""

import pytest

from atr.devtools import run_devtool


def evaluate(root, operation, files, **inputs):
    for name, text in files.items():
        (root / name).write_text(text, encoding="utf-8")
    result = run_devtool(operation, inputs, workspace=root, allowed_paths=list(files))
    assert result["status"] == "succeeded", result
    return result["output"]


@pytest.mark.parametrize(
    "log,expected",
    [
        ("4 passed in 0.71s", ("passed", 4, 0, 0, 0)),
        ("2 passed, 8 skipped, 1 warning in 1.1s", ("passed", 2, 0, 0, 1)),
        ("ERROR test.py::test_auth - ImportError: no module", ("failed", 0, 0, 1, 0)),
        ("1 failed, 7 passed in 0.12s", ("failed", 7, 1, 0, 0)),
        ("FAILED x.py::test_e - AssertionError: 差异\n1 failed in 0.2s", ("failed", 0, 1, 0, 0)),
        ("E   ValueError: Bad score\napp.py:71: ValueError\n1 failed", ("failed", 0, 1, 0, 0)),
        ("3 passed, 1 xfailed, 2 xpassed, 1 error in 3s", ("failed", 3, 0, 1, 0)),
        ("=========== 14 passed, 2 warnings in 2s =========", ("passed", 14, 0, 0, 2)),
        ("1 passed in 0.12s\nProcess exited with code 2", ("failed", 1, 0, 0, 0)),
        ("ERROR collecting tests/test_app.py\n1 error in 0.7s", ("failed", 0, 0, 1, 0)),
        ("no tests ran in 0.01s", ("unknown", 0, 0, 0, 0)),
        ("1 failed, 3 passed\n2 failed, 10 passed", ("failed", 13, 3, 0, 0)),
    ],
)
def test_test_runs(tmp_path, log, expected):
    result = evaluate(tmp_path, "test.diagnose", {"pytest.log": log})
    assert (
        tuple(result[k] for k in ("outcome", "passed", "failures", "errors", "warnings"))
        == expected
    )


@pytest.mark.parametrize(
    "log,kind,location",
    [
        ("x.c:19:7: error: missing symbol", "ERROR", "x.c:19:7"),
        ("app.cc:211: fatal error: header missing", "FATAL ERROR", "app.cc:211"),
        ("app.ts(33,2): error TS2345: wrong argument", "TS2345", "app.ts:33:2"),
        ("app.c(51): error C2143: syntax error", "C2143", "app.c:51"),
        ("error[E0425]: not in scope\n --> src/main.rs:72:3", "E0425", "src/main.rs:72:3"),
        ("a.py:41: error: Invalid type [misc]", "ERROR", "a.py:41"),
        ("lib.java:8: error: illegal expression", "ERROR", "lib.java:8"),
        ("ERROR: Failed building wheel", "ERROR", None),
        ("ModuleNotFoundError: No module named 'sample'", "ModuleNotFoundError", None),
        ("生成/示例.cs(19,20): error CS1002: 缺少分号", "CS1002", "生成/示例.cs:19:20"),
    ],
)
def test_build_reports(tmp_path, log, kind, location):
    result = evaluate(tmp_path, "build.diagnose", {"build.txt": log})
    assert result["failures"] == 1 and result["outcome"] == "failed"
    assert (result["first_error"]["kind"], result["first_error"]["location"]) == (kind, location)


@pytest.mark.parametrize(
    "log,errors,warnings",
    [
        ("[ERROR] retry\n[ERROR] retry\nWARNING: unresolved", 2, 1),
        ("2026-03-01 00:00:01 | CRITICAL | storage", 1, 0),
        ('{"level":"error","msg":"磁盘不足"}\n{"level":"warn","msg":"低空间"}', 1, 1),
        ("INFO everything is fine\nDEBUG retries left", 0, 0),
        ("panic: nil pointer", 1, 0),
        ("2026-03-01T01:02:03Z ERROR TimeoutError: read 1", 1, 0),
        ("[warn] retry\n[warn] retry", 0, 2),
        ("2026-10-17 [FATAL] server aborted\nexit code -9", 1, 0),
        ('{"severity":"INFO","message":"user typed ERROR here"}', 0, 0),
        ("Traceback (most recent call last):\nRuntimeError: interrupted", 1, 0),
    ],
)
def test_log_reports(tmp_path, log, errors, warnings):
    result = evaluate(tmp_path, "log.analyze", {"logs.txt": log})
    assert (result["failures"], result["warnings"]) == (errors, warnings)


@pytest.mark.parametrize(
    "text,start,end,expected",
    [
        ("a\nb\nc", 1, 1, "a"),
        ("一\n二\n三\n", 2, 3, "二\n三"),
        ("first\n\nthird", 1, 3, "first\n\nthird"),
        ("start\nend", 7, 8, ""),
        ("\ufefffirst\nsecond", 1, 2, "first\nsecond"),
        (
            "-----BEGIN PRIVATE KEY-----\nprivate\n-----END PRIVATE KEY-----\npublic",
            2,
            2,
            "[REDACTED]",
        ),
    ],
)
def test_context_ranges(tmp_path, text, start, end, expected):
    out = evaluate(
        tmp_path, "context.retrieve", {"evidence.log": text}, start_line=start, end_line=end
    )
    assert out["text"] == expected


@pytest.mark.parametrize(
    "source,target,at,until",
    [
        ("def read(): return 8", "read", 1, 1),
        ("async def handle(x: str):\n    await op(x)", "handle", 1, 2),
        ("# def foo(): pass\nclass Foo:\n    pass", "Foo", 2, 3),
        ("class Worker:\n    def run(self):\n        return True", "Worker.run", 2, 3),
        ("class C:\n    @staticmethod\n    def get(): return 'id'", "C.get", 3, 3),
        (
            "def outer():\n    def nested():\n        return 8\n    return nested",
            "outer.nested",
            2,
            3,
        ),
        ("class Base: ...\nclass Child(Base):\n    x: int", "Child", 2, 3),
        ("def 分析(样本):\n    return 样本", "分析", 1, 2),
        ('"def find():"\n\ndef find(): ...', "engine.find", 3, 3),
        ("@decorate(1)\ndef trans(\n a,\n b,\n):\n return a+b", "trans", 2, 6),
    ],
)
def test_symbol_coordinates(tmp_path, source, target, at, until):
    out = evaluate(tmp_path, "repo.symbol", {"engine.py": source}, symbol=target)
    (row,) = out["definitions"]
    assert (row["path"], row["line"], row["end_line"]) == ("engine.py", at, until)


@pytest.mark.parametrize(
    "source,symbol,expected",
    [
        ("def test_total():\n    return calc()", "calc", ["test_total"]),
        ("def test_doc():\n    return 'calc()' # calc()", "calc", []),
        ("import lib as L\ndef test_lib():\n    L.add(2,4)", "lib.add", ["test_lib"]),
        (
            "class TestObj:\n    def test_run(self):\n        return Foo().run()",
            "Foo.run",
            ["TestObj::test_run"],
        ),
        ("from pkg import save as store\ndef test_ok(): store(1)", "pkg.save", ["test_ok"]),
        (
            "def test_x(): get()\ndef test_y(): get()\ndef test_z(): put()",
            "get",
            ["test_x", "test_y"],
        ),
    ],
)
def test_impacted_consumers(tmp_path, source, symbol, expected):
    out = evaluate(tmp_path, "repo.impact", {"test_consumer.py": source}, symbol=symbol)
    assert out["affected_tests"] == ["test_consumer.py::" + name for name in expected]


@pytest.mark.parametrize(
    "a,b,add,remove",
    [
        ("same\n", "same\n", 0, 0),
        ("a\n", "a\nb\n", 1, 0),
        ("a\nb\n", "b\n", 0, 1),
        ("旧值\n", "新值\n", 1, 1),
        ("", "j\nk\nl\n", 3, 0),
        ("a\nb\nc\nd", "x\nb\nc\ny", 2, 2),
    ],
)
def test_diff_accounting(tmp_path, a, b, add, remove):
    out = evaluate(tmp_path, "repo.diff", {"left": a, "right": b})
    assert (out["additions"], out["deletions"]) == (add, remove)
