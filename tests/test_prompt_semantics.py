"""Consumer-level regressions for source flow and exact analysis decisions."""

import json

import pytest
from test_delivery_study import experiment
from test_desktop_scope import submit
from test_workbench import invoke

from atr.paired_inference import evidence as panel
from atr.prompt_dev import evidence as developer
from atr.prompt_science import evidence as scientific

CORE = b"def calculate(x): return x + 1\ndef fallback(x): return x - 1\n"


@pytest.mark.parametrize(
    "choose",
    [
        "if active:\n        fn = calculate\n    else:\n        fn = fallback",
        "fn = fallback\n    if active:\n        fn = calculate",
        "fn = calculate if active else fallback",
        "fn = calculate\n    for flag in active:\n        fn = fallback",
        "try:\n        fn = calculate\n    except ValueError:\n        fn = fallback",
        "match active:\n        case True: fn = calculate\n        case _: fn = fallback",
    ],
)
def test_binding_joins_across_paths(choose):
    module = (
        f"from core import calculate, fallback\ndef run(x, active):\n    {choose}\n    return fn(x)"
    )
    data = developer(
        "分析 core.py 和 api.py 的 run 函数及调用影响。",
        {"core.py": CORE, "api.py": module.encode()},
    )
    assert {c["target"] for c in data.get("calls", [])} == {"core.calculate", "core.fallback"}
    assert all(c.get("possible") for c in data["calls"])


def test_reassigned_and_terminated_paths_do_not_leak():
    data = developer(
        "定位 run 的调用关系",
        {
            "core.py": CORE,
            "api.py": b"""from core import calculate, fallback
def run(x, active):
    fn = calculate
    if active:
        fn = fallback
        return 0
    return fn(x)
    fallback(x)
""",
        },
    )
    assert data.get("calls") == [{"at": "api.py:7", "caller": "run", "target": "core.calculate"}]


def test_parameter_flows_across_files_and_dynamic_targets_are_explicit(tmp_path):
    (tmp_path / "core.py").write_bytes(CORE)
    (tmp_path / "helper.py").write_bytes(b"def apply(fn, x): return fn(x)\n")
    (tmp_path / "api.py").write_bytes(
        b"from helper import apply\nfrom core import calculate\n"
        b"def run(x): return apply(calculate, x)\n"
    )
    text = submit(
        tmp_path,
        tmp_path / "home",
        "分析 core.py、helper.py 和 api.py 中函数 calculate 的调用影响。",
    )
    data = json.loads(text.split("\n", 1)[1])
    assert {(c["caller"], c["target"]) for c in data.get("calls", [])} == {
        ("apply", "core.calculate"),
        ("run", "helper.apply"),
    }
    assert data["partial"] is True
    unresolved = developer(
        "Review run and its callers", {"dyn.py": b"def run(x, fns): return fns[x](x)"}
    )
    assert unresolved.get("partial") is True and not unresolved.get("calls")


def test_imported_annotation_dispatch_and_module_alias():
    data = developer(
        "Review run and its callers",
        {
            "pkg/core.py": b"class Job:\n    def start(self): return 1\n",
            "pkg/api.py": b"from .core import Job as J\ndef run(job:J): return job.start()",
        },
    )
    assert [(c["target"], c.get("possible")) for c in data.get("calls", [])] == [
        ("pkg.core.Job.start", True)
    ]


def test_loop_carried_binding_and_deterministic_dead_branch():
    data = developer(
        "Review run and its callers",
        {
            "core.py": CORE,
            "api.py": b"""from core import calculate, fallback
def unused(x): return x
def run(values):
    fn = calculate
    if False:
        fn = unused
    for item in values:
        print(fn(item))
        fn = fallback
""",
        },
    )
    assert {c["target"] for c in data.get("calls", [])} == {"core.calculate", "core.fallback"}
    assert all(c["at"] == "api.py:8" and c["possible"] and "also" not in c for c in data["calls"])


def test_reexports_callback_and_returned_parameter_are_possible_not_definite():
    data = developer(
        "Review callers and impact of calculate in pkg/core.py",
        {
            "pkg/core.py": CORE,
            "pkg/__init__.py": b"from .core import calculate as worker\n",
            "outer.py": b"""from pkg import worker
def choose(job):
    return job
def first(x):
    return choose(worker)(x)
def second(xs):
    return list(map(worker, xs))
""",
        },
    )
    assert {(c["caller"], c.get("possible")) for c in data.get("calls", [])} == {
        ("first", True),
        ("second", True),
    }


PANEL = "分析 runs.csv 软件实验，按任务求和 elapsed_ms 和总量降幅。取 old 减 new，"
PANEL += "精确双侧同步符号翻转，差值和除以差值平方和的平方根，单步 maxT 校正。"
# All six differences have the same sign. Two of 64 exact permutations tie the maximum.
TRIALS = ("task,arm,elapsed_ms\n" + "".join(f"T{i},old,2\nT{i},new,1\n" for i in range(6))).encode()


def test_native_prompt_threshold_changes_decision_without_changing_p(tmp_path):
    (tmp_path / "runs.csv").write_bytes(TRIALS)
    for threshold, decision in [("0.05", True), ("0.01", False)]:
        text = submit(
            tmp_path, tmp_path / "home", PANEL + "显著按校正后 p 不大于 " + threshold + " 判断。"
        )
        facts = json.loads(text.split("\n", 1)[1])
        result = facts["output"]["elapsed_ms"]
        assert result["adjusted_p"] == 1 / 32
        assert result["significant"] is decision
        assert facts["decision"]["alpha"] == threshold


@pytest.mark.parametrize(
    "request_text, truth",
    [
        ("显著性水平为 1%", False),
        ("α = 0.01", False),
        ("alpha = 1e-2", False),
        ("校正后 p < 0.03125", False),
        ("校正后 p ≤ 0.03125", True),
        ("adjusted_p <= 0.0312499999999999999", False),
    ],
)
def test_exact_threshold_including_boundary(request_text, truth):
    report = panel(PANEL + request_text, {"runs.csv": TRIALS})
    assert report["output"]["elapsed_ms"]["significant"] is truth


def test_max_t_label_and_threshold_are_not_misread_as_student_t():
    prompt = PANEL.replace("maxT 校正", "maxT 检验") + "校正后 p 值必须小于 1%。"
    result = panel(prompt, {"runs.csv": TRIALS})
    assert result.get("output", {}).get("elapsed_ms", {}).get("significant") is False


@pytest.mark.parametrize(
    "request_text",
    [
        "显著性水平为 0.05，alpha=0.01",
        "α = -0.3",
        "alpha = 1.1",
        "校正后 p > 0.02 判显著",
        "按原始 p < 0.01 判断显著",
        "每次重复独立置换。",
        "同时用 Welch 检验。",
        "用双侧符号翻转但平局不计入尾部。",
        "alpha=0.03/2",
        "alpha=0.01 或 0.05",
    ],
)
def test_no_silent_fallback_to_another_test(request_text):
    assert not panel(PANEL + request_text, {"runs.csv": TRIALS})
    assert not scientific(
        "对 x.csv 按 id 配对比较 after 减 before 的均值，maxT 双侧符号翻转检验。" + request_text,
        {"x.csv": b"id,before,after\na,2,4\nb,1,2\nc,1,3\n"},
    )


def test_welch_alpha_respects_method_and_group_called_alpha():
    prompt = (
        "Assess independent samples in runs.csv by method for wall_time. "
        "Report beta minus alpha, Welch two-sided p-value, alpha=0.01."
    )
    data = {
        "runs.csv": b"method,wall_time\nalpha,1\nbeta,4\nalpha,3\nbeta,9\nbeta,12\nalpha,4\nbeta,14\n"
    }
    result = scientific(prompt, data)["welch"]
    assert result["p_two_sided"] == pytest.approx(0.04040089148)
    assert result.get("significant") is False
    assert scientific(prompt.replace("0.01", "0.05"), data)["welch"]["significant"] is True


def test_panel_cli_recomputes_omission_at_user_threshold(tmp_path):
    (tmp_path / "runs.csv").write_bytes(TRIALS)
    args = ("panel", "runs.csv", "old", "new", "loo", "ms", "--alpha", "0.0625")
    proc = invoke(tmp_path, *args)
    assert proc.returncode == 0 and json.loads(proc.stdout)["ms"]["always_significant"]
    strict = invoke(tmp_path, *args, "--strict")
    assert strict.returncode == 0 and not json.loads(strict.stdout)["ms"]["always_significant"]
    assert invoke(tmp_path, *args[:-1], "2").returncode != 0
    assert invoke(tmp_path, *args, "--alpha", "0.08").returncode != 0


def test_delivery_and_cost_contracts_apply_after_adjustment(tmp_path):
    (tmp_path / "study.csv").write_bytes(experiment(*([[1] * 7] * 4)))
    proc = invoke(
        tmp_path, "delivery", "study.csv", "base", "active", "holm", "r", "b", "--alpha", ".01"
    )
    assert proc.returncode == 0 and json.loads(proc.stdout)["table"][1][-1] == 0
    ledger = [
        dict(
            batch="A",
            name=str(i),
            arm=arm,
            passed=True,
            trial=0,
            controls=["a"],
            checks={},
            usage=dict(input_tokens=n, cached_input_tokens=0, output_tokens=0),
        )
        for i in range(6)
        for arm, n in (("base", 2), ("new", 1))
    ]
    (tmp_path / "trials.json").write_text(json.dumps(ledger))
    proc = invoke(tmp_path, "cost", "trials.json", "base", "new", "exact", "--alpha", "1%")
    assert proc.returncode == 0
    result = json.loads(proc.stdout)["all"]
    assert result["p"] == 1 / 32 and result["supported"] is False
