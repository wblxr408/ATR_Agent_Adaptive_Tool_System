"""Matched arms must account for cache shifts, failures and hook non-delivery."""

import importlib

import pytest


def score(rows):
    try:
        stats = importlib.import_module("scripts.measure_native").summarize
    except ModuleNotFoundError:
        return {}
    return stats(rows)


def pair():
    return [
        dict(
            name="study",
            domain="sci",
            arm=arm,
            trial=1,
            controls=["identical"],
            hook=dict(mode=arm, bytes=0 if arm == "off" else 90, evidence=arm == "auto"),
            checks=dict(n=True, ci=True),
            passed=True,
            unexpected=0,
            elapsed_ms=50,
            usage=dict(
                input_tokens=full,
                cached_input_tokens=cached,
                output_tokens=5,
                reasoning_output_tokens=2,
            ),
        )
        for arm, full, cached in [("off", 200, 150), ("auto", 80, 0)]
    ]


def test_lower_gross_can_be_more_expensive():
    result = score(pair())
    assert result.get("off", {}).get("noncached") == 55
    assert result["auto"]["noncached"] == 85 and result["saving"] < 0
    assert result["verdict"] == "hold"


def test_cluster_interval_resamples_tasks_instead_of_treating_repeats_as_independent():
    one = pair()
    one[1]["usage"].update(input_tokens=20)
    again = pair()
    again[1]["usage"].update(input_tokens=80)
    two = pair()
    for row in again:
        row["trial"] = 2
    for row in two:
        row["name"] = "other"
    # The first task nets zero over two trials. The second costs 30 more.
    stats = score(one + again + two)
    assert stats.get("cheaper_tasks") == 0 and stats["cheaper_pairs"] == 1
    assert stats["tasks"] == 2
    assert stats["saving_ci95"] == pytest.approx([-30 / 55, 0])
    assert score(one)["saving_ci95"] is None
    assert score(one + again + two[:1])["saving_ci95"] is None


def test_failed_answers_not_free():
    rows = pair()
    rows[1]["passed"] = False
    rows[1]["checks"]["ci"] = False
    report = score(rows)
    assert report.get("lost") == ["study#1"]
    assert report["auto"]["noncached"] == 85
    assert report["auto"]["per_success"] is None


def test_measured_gain_requires_coverage_and_delivery_with_less_work():
    rows = pair()
    rows[1]["usage"]["input_tokens"] = 40
    rows[0].update(commands=3, elapsed_ms=100)
    rows[1].update(commands=1, elapsed_ms=90)
    assert score(rows)["verdict"] == "hold"
    rows[1]["elapsed_ms"] = 70
    assert score(rows)["verdict"] == "sample_improved"
    rows[1]["commands"] = 3
    assert score(rows)["verdict"] == "hold"
    rows[1]["commands"] = 1
    more = pair()
    for r in more:
        r["trial"] = 2
    more[1].update(hook=dict(mode="auto", evidence=False, bytes=0))
    more[1]["usage"]["input_tokens"] = 40
    assert score(rows + more)["verdict"] == "hold"
    more[1].update(hook=dict(mode="auto", evidence=True, bytes=60))
    assert score(rows + more)["verdict"] == "sample_improved"
    for r in more:
        r["passed"] = False
        r["checks"]["ci"] = False
    assert score(rows + more)["verdict"] == "hold"


@pytest.mark.parametrize("issue", ["control", "usage", "hook", "dup", "miss", "role"])
def test_no_receipt_no_claim(issue):
    rows = pair()
    if issue == "control":
        rows[1]["controls"] = ["other"]
    if issue == "usage":
        rows[0]["usage"] = None
    if issue == "hook":
        rows[1]["hook"] = None
    if issue == "role":
        rows[1]["hook"]["mode"] = "off"
    if issue == "dup":
        rows += rows[:1]
    if issue == "miss":
        rows = rows[1:]
    assert score(rows).get("verdict") == "incomplete"


def test_delivery_is_graded_from_separate_fresh_inputs(tmp_path, monkeypatch):
    import argparse
    import json
    import subprocess
    from pathlib import Path

    from scripts import measure_native

    def client(argv, **opts):
        base = Path(opts["cwd"])
        target = base / "sample.py"
        assert target.read_text() == "def increment(x):return x"
        target.write_text("def increment(x):return x+1")
        return subprocess.CompletedProcess(
            argv,
            0,
            json.dumps(
                {
                    "type": "item.completed",
                    "item": {"type": "file_change", "changes": [{"path": "sample.py"}]},
                }
            ),
            stderr="",
        )

    monkeypatch.setattr(subprocess, "run", client)
    case = dict(
        name="edit",
        domain="dev",
        prompt="修复 sample.py 的 increment",
        files={"sample.py": b"def increment(x):return x"},
        outputs=["sample.py"],
        verify=lambda base: {
            "correct": (base / "sample.py").read_text() == "def increment(x):return x+1"
        },
    )
    a = argparse.Namespace(codex="fixture", model="test")
    results = measure_native.run_pair(case, 0, 1, a, "test")
    assert len(results) == 2 and all(x["passed"] for x in results)
    assert score(results)["verdict"] == "incomplete"


def test_unexpected_mutation_stays_in_the_comparison_and_other_arm_starts_clean(monkeypatch):
    import argparse
    import json
    import subprocess

    from scripts import measure_native

    def client(argv, **opts):
        sample = opts["cwd"] / "input.txt"
        assert sample.read_bytes() == b"7"
        if opts["env"].get("ATR_NATIVE_MODE") == "off":
            sample.write_bytes(b"4")
        events = [{"type": "item.completed", "item": {"type": "agent_message", "text": "{}"}}]
        return subprocess.CompletedProcess(argv, 0, json.dumps(events[0]), stderr="")

    monkeypatch.setattr(subprocess, "run", client)
    case = dict(
        name="edit",
        domain="dev",
        prompt="Read input.txt",
        files={"input.txt": b"7"},
        check=lambda a: {"ok": True},
    )
    rows = measure_native.run_pair(case, 0, 1, argparse.Namespace(codex="fixture", model="m"), "v")
    assert [r["passed"] for r in rows] == [False, True]
    assert rows[0]["workspace_changed"] and not rows[1]["workspace_changed"]


def test_real_profile_comparison_only_disables_compact_skill_paths_in_control(monkeypatch):
    import argparse
    import subprocess

    from scripts import measure_native

    settings = []

    def client(argv, **opts):
        settings.append((argv, opts["env"].get("ATR_NATIVE_MODE"), opts["input"]))
        return subprocess.CompletedProcess(argv, 0, "", stderr="")

    monkeypatch.setattr(subprocess, "run", client)
    case = dict(
        name="catalog",
        domain="dev",
        prompt="Use the local development skill",
        files={},
        check=lambda a: {"ok": True},
    )
    args = argparse.Namespace(codex="fixture", model="m", compact_paths=True)
    rows = measure_native.run_pair(case, 0, 1, args, "v")
    assert settings[0][0][-3:] == ["--disable", "compress_skill_paths", "-"]
    assert settings[0][1] == "off" and settings[1][1] is None
    assert "compress_skill_paths" not in settings[1][0]
    assert settings[0][2] == settings[1][2] == case["prompt"]
    assert rows[0]["controls"] == rows[1]["controls"] and "compact-paths" in rows[0]["controls"]
