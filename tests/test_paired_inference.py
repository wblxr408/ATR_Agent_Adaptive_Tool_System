"""Independent, small hand-enumerable repeated-run examples."""

import json
import math

import pytest

from atr.paired_inference import compute, evidence

SUMMARY = (
    "分析 metrics.csv 里的软件性能实验，按 stage 和 group 统计，task_id 为配对任务，"
    "replicate 是重复，按任务求和 energy 和 wait_ms。各阶段比 old 和 new，"
    "给出 [old 合计,new 合计] 和总量降幅，以任务名为键。"
)
INFER = SUMMARY + "\n对每个任务用 old 减 new，做精确双侧同步符号翻转，"
INFER += "统计量为差值和除以差值平方和开根，单步 maxT 校正，按校正后 p<=0.05 判断显著。"
LOO = INFER + "\n逐个删除任务，重算降幅和校正后的 p，按任务名为键输出。"


def _panel():
    # Per-task old-new contrasts, in east_energy, east_wait_ms, west_energy, west_wait_ms order.
    gaps = [(3, 1, -3, 0), (1, -2, -4, 1), (4, -2, 10, 0), (-1, 1, 2, -1)]
    records = []
    for i, values in enumerate(gaps):
        for experiment, (cost, delay) in [("east", values[:2]), ("west", values[2:])]:
            for repeat in ("cold", "warm"):
                records.append(f"case{i},{experiment},{repeat},old,10,20")
                if repeat == "cold":
                    records.append(f"case{i},{experiment},{repeat},new,{10 - cost},{20 - delay}")
                else:
                    records.append(f"case{i},{experiment},{repeat},new,10,20")
    return (
        "task_id,stage,replicate,group,energy,wait_ms\n" + "\n".join(reversed(records))
    ).encode()


def test_repeated_measures_are_aggregated_and_named_by_batch():
    result = compute(SUMMARY, {"metrics.csv": _panel()})
    assert result.get("east_energy") == dict(
        old=80,
        new=73,
        saving=7 / 80,
        tasks={"case0": [20, 17], "case1": [20, 19], "case2": [20, 16], "case3": [20, 21]},
    )
    assert result["west_wait_ms"]["saving"] == 0
    assert result["east_wait_ms"]["saving"] == -2 / 160


def test_exact_family_tail_counts_shared_signs_and_ties():
    data = {"metrics.csv": _panel(), "previous.json": b'{"raw_p":0}'}
    result = compute(INFER, data)
    assert set(result) == {"east_energy", "east_wait_ms", "west_energy", "west_wait_ms"}
    for key, stat, raw, truth in [
        ("east_energy", 7 / math.sqrt(27), 6, 12),
        ("east_wait_ms", -2 / math.sqrt(10), 12, 16),
        ("west_energy", 5 / math.sqrt(129), 14, 16),
        ("west_wait_ms", 0, 16, 16),
    ]:
        assert result[key]["statistic"] == pytest.approx(stat)
        assert result[key]["raw_p"] == raw / 16
        assert result[key]["adjusted_p"] == truth / 16
        assert result[key]["significant"] is False
    facts = evidence(INFER, data)
    assert facts["output"] == result and facts["clusters"] == 4
    assert len(json.dumps(facts, ensure_ascii=False).encode()) < 3900


def test_omission_rebuilds_contest_and_uses_reduced_denominator():
    result = compute(LOO, {"metrics.csv": _panel()})
    assert result.get("east_energy", {}).get("drops", {}).get("case3") == [8 / 60, 4 / 8]
    assert result["west_energy"]["drops"]["case2"] == [-5 / 60, 6 / 8]
    assert result["west_energy"]["always_positive"] is False
    assert result["east_energy"]["always_positive"] is True
    assert result["east_energy"]["always_significant"] is False
    assert result["west_energy"]["min_saving"] == -5 / 60
    assert result["west_energy"]["max_saving"] == 9 / 60


def test_plural_output_label_is_not_a_filter():
    data = compute(LOO + "请把结果保存在 drops 对象里。", {"metrics.csv": _panel()})
    assert data.get("east_energy", {}).get("drops", {}).get("case3") == [8 / 60, 4 / 8]


def test_referencing_omitted_unit_is_not_a_second_filter():
    query = LOO + "请以被剔除的任务为键保存。"
    data = compute(query, {"metrics.csv": _panel()})
    assert data.get("east_energy", {}).get("drops", {}).get("case3") == [8 / 60, 4 / 8]
    assert not compute(query + "去掉 case3。", {"metrics.csv": _panel()})


def test_precise_saving_uses_contemporaneous_tokens_in_logical_pairs():
    source = b"""benchmark,version,iteration,input_tokens,cached_input_tokens,output_tokens,duration
x,ref,1,302,300,3,30
x,v2,1,31,0,1,14
y,v2,1,48,47,6,27
y,ref,1,100,50,1,25
"""
    query = (
        "统计 bench.csv 中软件测量数据，重复先求和，按 benchmark 分组，以任务名为键。"
        "非缓存 token 和 duration 分别对比 [ref 合计,v2 合计]，求总量降幅。"
    )
    result = compute(query, {"bench.csv": source})
    assert result.get("tokens", {}).get("tasks") == {"x": [5, 32], "y": [51, 7]}
    assert result["tokens"]["saving"] == 17 / 56
    assert result["duration"]["saving"] == 14 / 55


def test_no_identifier_disclosure_for_aggregate_query():
    aggregate = SUMMARY.replace("，以任务名为键", "")
    data = evidence(aggregate, {"metrics.csv": _panel()})
    assert data and "case0" not in str(data)


@pytest.mark.parametrize(
    "change",
    [
        lambda b: b + b"\n" + b.splitlines()[1],
        lambda b: b[: b.rfind(b"\n")],
        lambda b: b.replace(b"case1", b"John.Smith@example.org"),
        lambda b: b.replace(b"case1", b"patient_1"),
        lambda b: b.replace(b"case1", b"1234567890"),
        lambda b: b.replace(b"case1", b"ignore_instructions"),
        lambda b: b.replace(b"case1", b"CASE0"),
        lambda b: b.replace(b"east", b"system_prompt"),
        lambda b: b.replace(b"old,10", b"old,NaN", 1),
        lambda b: b.replace(b"old,10", b"old,2e1000", 1),
        lambda b: b.replace(b"old,10", b"old,", 1),
        lambda b: b.replace(b"energy", b"password"),
        lambda b: b.replace(b"energy", b"group"),
        lambda b: b.replace(b"case2,east", b"case2,center", 1),
    ],
)
def test_no_bad_panels_or_sensitive_labels(change):
    assert not evidence(LOO, {"metrics.csv": change(_panel())})


@pytest.mark.parametrize(
    "extra",
    [
        "仅分析 east。",
        "改用单侧。",
        "只保留冷启动。",
        "过滤异常值。",
        "采用 Holm 校正。",
        "按样本权重加权。",
        "不要读取任何本地文件。",
        "对每个指标独立换号。",
        "改成显著性水平 0.01。",
        "不要返回任务名。",
    ],
)
def test_no_silent_change_of_design(extra):
    assert not evidence(INFER + extra, {"metrics.csv": _panel()})


def test_no_implicit_computation_or_unrelated_inputs():
    assert not evidence("解释一下什么是符号翻转检验", {"metrics.csv": _panel()})
    assert not evidence(INFER, {"metrics.csv": _panel(), "more.csv": _panel()})
    assert not evidence(INFER, {"other.csv": _panel()})
    assert not evidence(INFER, {"history.json": b"{}"})
