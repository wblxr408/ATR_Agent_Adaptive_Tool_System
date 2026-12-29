"""Additional fixed blind cases. Keep the scorers out of the native workspace."""

from __future__ import annotations

import csv
import io
import math
import subprocess
import tarfile
from collections.abc import Callable
from functools import lru_cache
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
LEGACY = "e3938440ca94f88808419f13fc2dcde2837f9e87"
FINAL = "ebfdc212031a5e84293cbe4bfce865c23647b91f"
MODULES = (
    "test_acceptance.py",
    "test_boundaries.py",
    "test_fallback.py",
    "test_followup_contracts.py",
    "test_output_compatibility.py",
    "test_proxies.py",
)
Record = dict[str, Any]


@lru_cache(maxsize=20)
def _git(*args: str) -> bytes:
    return subprocess.check_output(["git", *args], cwd=ROOT)


def _suite() -> dict[str, bytes]:
    paths = ["tests/" + name for name in MODULES]
    data = _git("archive", "--format=tar", LEGACY, *paths)
    files = {}
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as tar:
        for path in paths:
            stream = tar.extractfile(path)
            if stream is None:
                raise ValueError("missing historical fixture")
            files[Path(path).name] = stream.read()
    return files


@lru_cache(maxsize=1)
def _inventory() -> bytes:
    target = io.StringIO(newline="")
    write = csv.writer(target, lineterminator="\n")
    write.writerow(["revision", "component", "file", "bytes"])
    commits = _git("rev-list", "--first-parent", "--reverse", FINAL).decode().splitlines()
    for n, revision in enumerate(commits, 1):
        listing = _git("ls-tree", "-rl", revision, "atr", "tests").decode()
        for line in listing.splitlines():
            meta, path = line.split("\t", 1)
            if path.endswith(".py"):
                folder, file = path.split("/", 1)
                write.writerow(
                    [n, "src" if folder == "atr" else "tests", file, int(meta.split()[-1])]
                )
    return target.getvalue().encode("utf8")


def _same(value: Any, expected: Any) -> bool:
    if type(expected) is bool:
        return value is expected
    if type(expected) is int:
        return type(value) in (int, float) and value == expected
    if type(expected) is float:
        return (
            type(value) in (int, float)
            and abs(value) < 1e12
            and math.isclose(value, expected, abs_tol=0.00500001, rel_tol=0)
        )
    if isinstance(expected, list):
        return (
            isinstance(value, list)
            and len(value) == len(expected)
            and all(_same(a, b) for a, b in zip(value, expected, strict=True))
        )
    return bool(value == expected)


def _check(expected: Record) -> Callable[[Any], dict[str, bool]]:
    def score(answer: Any) -> dict[str, bool]:
        response = answer if isinstance(answer, dict) else {}
        scores = {
            key: _same(response.get(key), value)
            for key, value in expected.items()
            if key != "sites"
        }
        if "sites" in expected:
            counts = response.get("sites")
            for name, truth in expected["sites"].items():
                scores[name] = isinstance(counts, dict) and _same(counts.get(name), truth)
        return scores

    return score


def validation() -> list[Record]:
    return [
        {
            "name": "failure_map",
            "domain": "dev",
            "files": _suite(),
            "prompt": (
                "请只读诊断测试套件迁移故障。test_output_compatibility.py 运行时在 reviewed 内报 task_authority。"
                "新接口要求创建和复审都显式传宿主签发的 context，root_task_id 必须与 context 匹配。"
                "请联查 test_acceptance.py、test_boundaries.py、test_fallback.py、test_followup_contracts.py、"
                "test_output_compatibility.py 和 test_proxies.py。统计各文件顶层 test_ 函数体中对 reviewed 的"
                "直接静态调用点数及涉及的不同测试函数数，不展开参数化或间接调用。"
                "仅返回 JSON 对象。sites 为对象，以上六个完整文件名为键，各值为 [调用点数,涉及测试函数数]。"
                "definition、create、review 是辅助函数定义、创建调用、复审调用的起始行号。"
                "origin 为出错的兼容性测试调用 reviewed 的行号，root 为创建请求里硬编码的任务标识。"
                "explicit 是六个文件显式传入第二个参数的调用点总数，double 是直接调用两次的测试函数数。"
                "create_only_fixes 是只给创建补上有效 context 与匹配标识后辅助函数能否通过两步授权的布尔值。"
                "不联网、不写文件。"
            ),
            "check": _check(
                dict(
                    sites={
                        "test_acceptance.py": [8, 7],
                        "test_boundaries.py": [3, 2],
                        "test_fallback.py": [1, 1],
                        "test_followup_contracts.py": [8, 7],
                        "test_output_compatibility.py": [1, 1],
                        "test_proxies.py": [2, 2],
                    },
                    definition=83,
                    create=84,
                    review=86,
                    origin=10,
                    root="setup",
                    explicit=8,
                    double=3,
                    create_only_fixes=False,
                )
            ),
        },
        {
            "name": "release_study",
            "domain": "sci",
            "files": {"history.csv": _inventory()},
            "prompt": (
                "请只读分析 history.csv 的软件演化观测。revision 按时间递增，每行给出一个版本中"
                "component 为 src 或 tests 的 file 的 bytes。先按 revision 和 component 汇总 bytes，"
                "同一文件在不同版本各计一次。每版差距取 src 总量减 tests 总量。按版本号数值排序，"
                "求相邻两版差距的变化量（后版减前版），保留零变化。报告样本标准差及均值的朴素双侧 95% t 区间，"
                "取临界值 2.20098516。另判断这些连续版本是否有充分依据视作相互独立的随机试验。"
                "仅返回 JSON 对象。rows、versions 是文件记录数、版本数，src_mean、tests_mean 为两组"
                "逐版汇总值的均值。changes 是按时间排序的全部变化量数组，mean、sd、median、lower、upper"
                "分别为变化量均值、样本标准差、中位数和上述区间的上下界。peak_revision 为最大增长对应的"
                "后版编号，positive 为变化量大于零的次数，independent 为上述独立性判断布尔值。"
                "所有数值均为数字，小数保留两位。不联网、不写文件。"
            ),
            "check": _check(
                dict(
                    rows=822,
                    versions=13,
                    src_mean=426000.3846153846,
                    tests_mean=192791,
                    changes=[
                        -16506,
                        3216,
                        27382,
                        16665,
                        105525,
                        3106,
                        0,
                        12549,
                        0,
                        20232,
                        132684,
                        24775,
                    ],
                    mean=27469,
                    sd=44910.581741541006,
                    median=14607,
                    lower=-1065.8222777719893,
                    upper=56003.82227777199,
                    peak_revision=12,
                    positive=9,
                    independent=False,
                )
            ),
        },
    ]
