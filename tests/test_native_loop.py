"""Exercise real hook processes, distinct identities and the operator evaluation path."""

import json
import os
import subprocess
import sys

import pytest
from test_paired_inference import INFER, SUMMARY, _panel


def call(root, event="UserPromptSubmit", text="", turn="t1", session="chat", **extra):
    packet = dict(
        session_id=session,
        turn_id=turn,
        cwd=str(root),
        model=extra.pop("model", "local-model"),
        hook_event_name=event,
        **extra,
    )
    if text:
        packet["prompt"] = text
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            "-m",
            "atr.hook",
            "--home",
            str(root.parent / "control"),
            "--client",
            "codex",
        ],
        input=json.dumps(packet).encode(),
        cwd=root,
        capture_output=True,
        check=True,
        timeout=5,
    )
    msg = json.loads(result.stdout).get("hookSpecificOutput", {}).get("additionalContext", "")
    return json.loads(msg.split("\n", 1)[1]) if msg.startswith("ATR/") else {}


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    (root / "metrics.csv").write_bytes(_panel())
    return root


def test_resume_across_processes_only_on_explicit_scope(project):
    assert call(project, text=SUMMARY)["output"]["east_energy"]["new"] == 73
    follow = (
        "沿用刚才的数据，按任务做精确双侧同步符号翻转，差值和除以差值平方和开根，用单步 maxT 校正。"
    )
    assert not call(project, text=follow, session="another")
    result = call(project, text=follow, turn="t2")
    assert result.get("output", {}).get("east_energy", {}).get("adjusted_p") == 0.75
    changed = call(project, text="把刚才的显著性水平改为 0.75。", turn="t3")
    assert changed["output"]["east_energy"]["significant"] is True
    assert changed["output"]["west_energy"]["significant"] is False
    assert changed["reuse"] == "exact_tails"
    assert not call(
        project, text="沿用刚才的数据，不要读取本地文件，改显著性水平为 0.5。", turn="t4"
    )
    assert not call(project, text="把刚才的显著性水平改为 0.8。", turn="t5")


def test_dev_continuation_revalidates_bound_inputs_and_interruption(project):
    lib = project / "lib.py"
    lib.write_text("def net_price(x): return x*2\n")
    (project / "api.py").write_text(
        "from lib import net_price\ndef submit(x): return net_price(x)\n"
    )
    q = "分析 lib.py 和 api.py 中函数 net_price 的定义及调用。"
    follow = "继续分析刚才的文件，改动 net_price 会影响哪些调用？"
    assert call(project, text=q)["calls"][0]["target"] == "lib.net_price"
    assert call(project, text=follow, turn="t2").get("calls", [{}])[0].get("caller") == "submit"
    lib.write_text("def net_price(x): return x*3\n")
    assert not call(project, text=follow, turn="t3")
    assert call(project, text=q, turn="t4")
    call(project, event="Interrupt", turn="t4")
    assert not call(project, text=follow, turn="t5")


def test_natural_repository_queries_stay_bounded(project):
    (project / ".git").mkdir()
    (project / "calc.py").write_text(
        "def net_price(x): return x*2\ndef submit(x): return net_price(x)\n"
    )
    for text in [
        "帮我看看当前仓库里 net_price 改了会牵连到哪里。",
        "Please find the callers of net_price in this repo.",
    ]:
        result = call(project, text=text, turn="zh" if "仓库" in text else "en")
        assert result.get("calls", [{}])[0].get("caller") == "submit"
        assert result["partial"] is True
    assert not call(
        project, text="Please find the callers of net_price in this repo. Do not read files."
    )


def test_observed_failures_veto_only_matching_family_and_model(project):
    for n in range(2):
        turn = f"bad{n}"
        assert call(project, text=INFER, turn=turn)
        call(
            project,
            event="PostModelRequest",
            turn=turn,
            status="completed",
            token_usage=dict(input_tokens=100, cached_input_tokens=60, output_tokens=12),
        )
        call(project, event="Stop", turn=turn, last_assistant_message="ungraded text")
        assert not call(project, text="刚才的统计结果有误，请重新核对。", turn=f"correction{n}")
    assert not call(project, text=INFER, turn="veto")
    assert call(project, text=SUMMARY, turn="other")


def test_threshold_change_invalidates_stale_or_different_scope(project):
    assert call(project, text=INFER)
    follow = "把刚才的显著性水平改为 0.75。"
    assert not call(project, text=follow, turn="2", session="other")
    (project / "metrics.csv").write_bytes(_panel().replace(b"east", b"west"))
    assert not call(project, text=follow, turn="2")


def test_install_routes_trusted_lifecycle_without_editing_personal_hooks(project):
    from atr.client_install import install_codex

    home = project.parent / "control"
    path = project / "hooks.json"
    personal = {"hooks": [{"type": "command", "command": "keep-personal"}]}
    path.write_text(json.dumps({"hooks": {"Stop": [personal]}}))
    for _ in range(2):
        install_codex(home, project)
    installed = json.loads(path.read_text())["hooks"]
    assert installed["Stop"][0] == personal
    for event in ["Stop", "PostModelRequest", "Interrupt", "UserPromptSubmit"]:
        actions = [
            e for g in installed.get(event, []) for e in g["hooks"] if "atr.hook" in e["command"]
        ]
        assert len(actions) == 1
    assert call(project, text=INFER)
    call(project, event="Interrupt")
    assert not call(project, text="把刚才的显著性水平改为 0.75。", turn="next")


def bench(root, session, file="metrics.csv"):
    from atr.client_install import install_codex

    home = root.parent / "control"
    codex = root.parent / "client"
    install_codex(home, codex)
    env = dict(os.environ, CODEX_THREAD_ID=session, CODEX_HOME=str(codex))
    return subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            "-m",
            "atr.workbench",
            "panel",
            file,
            "old",
            "new",
            "sum",
            "energy",
            "wait_ms",
        ],
        cwd=root,
        env=env,
        capture_output=True,
        timeout=6,
    )


def test_approved_design_transfers_without_carrying_paths_or_rows(project):
    for i in range(2):
        (project / "metrics.csv").write_bytes(_panel().replace(b"east", f"east{i}".encode()))
        assert bench(project, f"thread{i}").returncode == 0
    (project / "other.csv").write_bytes(_panel().replace(b"east", b"unseen"))
    prompt = "用之前验证过的配对方案分析 other.csv，汇总降幅。"
    answer = call(project, text=prompt, session="new")
    assert answer.get("output", {}).get("unseen_energy", {}).get("saving") == 7 / 80
    assert answer["reuse"] == "validated_design"
    assert not call(project, text="不要读文件，" + prompt, session="new", turn="denied")
    assert not call(project, text=prompt + "改用平均值。", session="new", turn="invalid")
    (project / "other.csv").write_bytes(_panel().replace(b"energy", b"mem"))
    assert not call(project, text=prompt, session="new", turn="different-schema")


def test_repeated_calculation_failure_does_not_suppress_corrected_input(project):
    original = (project / "metrics.csv").read_bytes()
    (project / "metrics.csv").write_bytes(original.replace(b"energy", b"charge"))
    for _ in range(2):
        assert bench(project, "retry").returncode != 0
    assert b"direct" in bench(project, "retry").stderr.lower()
    (project / "metrics.csv").write_bytes(original)
    result = bench(project, "retry")
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["east_energy"]["saving"] == 7 / 80


def test_delivery_evidence_drives_real_workbench_without_global_disable(project):
    (project / ".git").mkdir()
    auto = bench(project, "auto")
    assert json.loads(auto.stdout)["east_energy"]["saving"] == 7 / 80

    def row(value):
        return dict(
            name="fresh",
            trial=1,
            checks={"outputs": True},
            diagnostics={"precision": True},
            meter=dict(
                complete=True,
                noncached=value,
                receipts=1,
                last_usage_checks=1,
                workbench_calls=1 if value == 150 else 0,
                usage=dict(input_tokens=value + 100, cached_input_tokens=110, output_tokens=10),
                turns=[dict(model="local-model", effort="high", first_request_cached=110)],
            ),
        )

    manifest = [
        dict(name="fresh", trial=1, mode=s, id=s, dir=str(project)) for s in ("off", "auto")
    ]
    from atr import adaptive

    assert (
        adaptive.review_study(
            project.parent / "control", project, [row(100)], [row(150)], manifest
        )["reviewed"]
        == 1
    )
    result = bench(project, "after")
    assert result.returncode != 0 and b"direct" in result.stderr.lower()
    another = project.parent / "independent"
    another.mkdir()
    (another / "metrics.csv").write_bytes(_panel())
    assert bench(another, "other").returncode == 0


def test_local_calibration_suppresses_only_measured_high_cost_class(project):
    from pathlib import Path

    from scripts import native_loop_study

    home = project.parent / "control"
    rows = json.loads((Path(__file__).parents[1] / "docs/native-loop-study-v3.json").read_text())
    case = native_loop_study.tasks()[0]
    for file, body in case["files"].items():
        (project / file).write_bytes(body)
    text = case["prelude"]["prompt"]
    model = rows[0]["controls"][2]
    assert call(project, text=text, session="before", model=model)["calls"]
    bad = json.loads(json.dumps(rows))
    bad[0]["controls"][-3] = "another"
    bad[-1]["usage"] = None
    assert native_loop_study.calibrate(home, project, bad) == 0
    assert native_loop_study.calibrate(home, project, rows) == 2
    assert native_loop_study.calibrate(home, project, rows) == 0
    assert not call(project, text=text, session="after", model=model)
    assert call(project, text=text, session="another", model="other")["calls"]
    assert status(project)["policies"] == {"canary": 1, "direct": 1}
    (project / "rules.py").write_bytes(case["files"]["rules.py"] + b"\n# " + b"x" * 10000)
    assert call(project, text=text, session="larger", model=model)["calls"]


def test_revocation_is_session_wide_and_child_bills_remain_unknown(project):
    assert call(project, text=INFER)
    call(
        project,
        "PostModelRequest",
        status="completed",
        token_usage=dict(input_tokens=100, cached_input_tokens=12, output_tokens=15),
    )
    call(project, "SubagentStart", agent_id="helper")
    call(project, "Stop", last_assistant_message="OK")
    assert not call(
        project, text="撤销刚才的读取授权，不要读取任何文件。", turn="2", model="changed"
    )
    assert not call(project, text="把刚才的显著性水平改为 0.75。", turn="3")
    assert status(project)["incomplete"] == 1


def test_replay_cannot_restore_a_revoked_binding(project):
    assert call(project, text=INFER)
    assert not call(project, text="暂时不要读文件", turn="revoked")
    assert not call(project, text=INFER)
    assert not call(project, text="把刚才的显著性水平改为 0.02。", turn="follow")


def test_equivalent_csv_is_not_a_second_training_observation(project):
    assert call(project, text=SUMMARY)
    (project / "metrics.csv").write_bytes(_panel().replace(b"\n", b"\r\n") + b"\r\n")
    assert call(project, text=SUMMARY, turn="second")
    assert status(project)["designs"] == 0


def test_interrupt_during_compute_rejects_stale_publication(project, monkeypatch):
    from atr import adaptive, prompt_hook

    monkeypatch.chdir(project)
    event = dict(
        hook_event_name="UserPromptSubmit",
        session_id="a",
        turn_id="b",
        cwd=str(project),
        prompt=INFER,
    )
    home = project.parent / "control"
    calculate = prompt_hook.compute_bound

    def interrupted(*args, **kwargs):
        response = calculate(*args, **kwargs)
        assert response
        adaptive.feedback(home, {**event, "hook_event_name": "Interrupt"})
        return response

    monkeypatch.setattr(prompt_hook, "compute_bound", interrupted)
    assert adaptive.submit(home, event, True) == ({}, True)


def test_live_delivery_cost_drift_closes_even_a_previously_profitable_route(project):
    from atr import adaptive

    for index in range(2):
        off = f"native-{index}"
        auto = f"auto-{index}"
        message = call(project, text=INFER, session=auto)
        call(
            project,
            "PostModelRequest",
            session=auto,
            status="completed",
            token_usage=dict(input_tokens=45, cached_input_tokens=10, output_tokens=15),
        )
        call(project, "Stop", session=auto, last_assistant_message=json.dumps(message["output"]))

        def row(value, trial=index):
            return dict(
                name="paired",
                trial=trial,
                checks={"values": True},
                meter=dict(
                    complete=True,
                    noncached=value,
                    receipts=1,
                    last_usage_checks=1,
                    usage=dict(input_tokens=value - 5, cached_input_tokens=10, output_tokens=15),
                    turns=[dict(model="local-model", effort="high", turn_trigger="native")],
                ),
            )

        manifest = [
            dict(name="paired", trial=index, mode=m, id=s, dir=str(project))
            for m, s in [("off", off), ("auto", auto)]
        ]
        assert (
            adaptive.review_study(
                project.parent / "control", project, [row(100)], [row(50)], manifest
            )["reviewed"]
            == 1
        )
    assert status(project)["policies"] == {"approved": 1}
    for n in range(2):
        message = call(project, text=INFER, session=f"live-{n}")
        call(
            project,
            "PostModelRequest",
            session=f"live-{n}",
            status="completed",
            token_usage=dict(input_tokens=210, cached_input_tokens=10, output_tokens=20),
        )
        call(
            project,
            "Stop",
            session=f"live-{n}",
            last_assistant_message=json.dumps(message["output"]),
        )
    assert not call(project, text=INFER, session="after")
    assert status(project)["policies"] == {"direct": 1}


def test_omit_cannot_silently_change_the_population_or_disclose_labels(project):
    for i, extra in enumerate(
        ("只针对 east 批次。", "改用 new 合计减 old 合计。", "任务名必须匿名。")
    ):
        assert call(project, text=INFER, turn=f"s{i}")
        answer = call(project, text="沿用刚才的数据，逐个剔除任务重算，" + extra, turn=f"p{i}")
        if i < 2:
            assert not answer
        else:
            assert answer["output"]["east_energy"]["always_significant"] is False
            assert "drops" not in answer["output"]["east_energy"]


def test_threshold_reply_format_preserves_comparison(project):
    assert call(project, text=INFER)
    result = call(
        project,
        text="把刚才的显著性水平改为 0.01。只返回原四个键到显著与否的 JSON 布尔值。",
        turn="2",
    )
    assert result.get("decision", {}).get("alpha") == "0.01"
    assert result["output"] == dict.fromkeys(
        ["east_energy", "east_wait_ms", "west_energy", "west_wait_ms"], False
    )
    assert result["reuse"] == "exact_tails"
    assert (
        call(project, text="把刚才的显著性水平改为 0.75。", turn="3")["output"]["east_energy"][
            "significant"
        ]
        is True
    )


def status(root):
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            "-m",
            "atr.client_install",
            "--home",
            str(root.parent / "control"),
            "adaptive-status",
        ],
        cwd=root,
        capture_output=True,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_unscored_and_interrupted_turns_cannot_report_wins(project):
    message = call(project, text=INFER)
    call(
        project,
        "PostModelRequest",
        status="completed",
        token_usage=dict(input_tokens=200, cached_input_tokens=100, output_tokens=12),
    )
    call(project, "Stop", last_assistant_message=json.dumps(message["output"]))
    call(project, "Stop", last_assistant_message="replay")
    call(project, text=INFER, turn="second")
    call(project, "PostModelRequest", turn="second", status="failed", token_usage=None)
    call(project, "Stop", turn="second", last_assistant_message="sounds good")
    details = status(project)
    assert details["outcomes"] == {"adopted": 1, "ungraded": 1}
    assert details["observed_noncached"] == 112
    assert details["incomplete"] == 1 and details["matched_pairs"] == 0
    assert "metrics.csv" not in str(details) and "east" not in str(details)


def test_competing_directions_and_unsupported_inference_cannot_reuse(project):
    for i, extra in enumerate(
        ["改成单侧", "按 new 减 old", "不要使用之前的文件", "用平均值", "只比较 energy"]
    ):
        assert call(project, text=SUMMARY, turn=f"sum{i}")
        assert not call(
            project,
            text="沿用刚才的数据，做精确双侧同步符号翻转，差值和除以差值平方和开根，单步 maxT 校正，"
            + extra
            + "。",
            turn=f"new{i}",
        )
