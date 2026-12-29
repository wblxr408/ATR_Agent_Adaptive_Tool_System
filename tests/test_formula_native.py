"""Native hook and desktop fallback, including examples not used for synthesis."""

import json
import os
import subprocess
import sys

import pytest
from test_native_loop import call

from atr import adaptive

BILLS = [
    (5, 9),
    (42, 8),
    (35, 7),
    (9, 20),
    (93, 12),
    (7, 6),
    (50, 73),
    (2, 25),
    (23, 8),
    (8, 7),
    (51, 68),
    (94, 22),
]
ASK = "分析 {name}，根据已有样例推断 net 的整数公式，补齐缺失值。"


def table(path, offset=0, *, size=12, floor=False, swap=False):
    sep = "\t" if path.suffix == ".tsv" else ","
    rows = [["gross", "credit", "net"]]
    for x, y in BILLS[:size]:
        z = max(0, x - y) if floor else x - y
        rows.append([str(x + offset), str(y + offset), str(z)])
    rows.extend([["13", "54", ""], ["90", "7", ""]])
    path.write_bytes("".join(sep.join(r[::-1] if swap else r) + "\n" for r in rows).encode())


@pytest.fixture
def project(tmp_path, monkeypatch):
    root = tmp_path / "current"
    root.mkdir()
    monkeypatch.chdir(root)
    return root


def ask(root, n, **kwargs):
    name = f"part{n}.csv"
    table(root / name, **kwargs)
    return call(root, text=ASK.format(name=name), session=f"run{n}")


def test_create_transfer_counterexample_and_replacement(project):
    home = project.parent / "control"
    first = ask(project, 1)
    assert first.get("output") == {"13": -41, "14": 83}
    assert first["basis"] == "synthesized"
    assert ask(project, 2, swap=True)["output"] == first["output"]
    assert not ask(project, 3, size=3, offset=500)
    assert ask(project, 4, offset=200)["basis"] == "synthesized"
    assert adaptive.status(home)["formula"]["eligible"] == 1
    table(project / "forecast.tsv", 600, size=3, swap=True)
    moved = call(project, text="根据 forecast.tsv 的样例推断 net 列公式并填补空值。", session="new")
    assert moved["output"] == {"4": -41, "5": 83}
    assert moved["basis"] == "transferred"
    assert ask(project, 5, offset=1000, floor=True)["output"] == {"13": 0, "14": 83}
    state = adaptive.status(home)["formula"]
    assert state["rejected"] == 1 and state["eligible"] == 0
    assert not ask(project, 6, offset=1200, size=3, floor=True)
    assert ask(project, 7, offset=2000, floor=True)["basis"] == "synthesized"
    assert ask(project, 8, offset=3000, size=3, swap=True, floor=True)["output"] == {
        "4": 0,
        "5": 83,
    }
    assert adaptive.status(home)["formula"]["eligible"] == 1


def test_explicit_discussion_no_persistence_and_no_unrelated_read(project, monkeypatch):
    from atr import prompt_hook

    table(project / "sample.csv")
    query = ASK.format(name="sample.csv")
    for i, text in enumerate(
        ["只讨论是否可以" + query, query + "不要保存任何结果。", query + "不要记住我的数据。"]
    ):
        assert not call(project, text=text, session=f"discussion{i}")
    assert (
        call(project, text=query + "不要创建其他文件。简述推断过程。", session="allowed")["output"][
            "13"
        ]
        == -41
    )
    monkeypatch.setattr(prompt_hook, "_named_files", lambda *a, **k: pytest.fail("unrelated read"))
    assert not prompt_hook._sources("推断 app.py 中的公式并补齐缺失值。", str(project))


def test_corrected_candidate_loses_only_its_own_vote(project):
    assert ask(project, 1)
    assert ask(project, 2, offset=100)
    assert not call(project, session="run2", turn="t2", text="刚才的结果错了。")
    assert not ask(project, 3, size=3, offset=500)
    assert ask(project, 4, offset=900)
    assert ask(project, 5, size=3, offset=1500)["basis"] == "transferred"


def test_interrupt_cannot_teach_an_incomplete_turn(project):
    assert ask(project, 1)
    assert ask(project, 2, offset=100)
    call(project, event="Interrupt", session="run2")
    assert not ask(project, 3, size=3, offset=500)


def test_lack_of_support_for_changing_feature_is_not_transfer(project):
    assert ask(project, 1)
    assert ask(project, 2, offset=100)
    (project / "flat.csv").write_bytes(b"gross,credit,net\n4,0,4\n5,0,5\n6,0,6\n12,6,\n")
    assert not call(project, text=ASK.format(name="flat.csv"), session="flat")


def test_unseen_calibration_cannot_extrapolate_a_fixed_training_column(project):
    from pathlib import Path

    from scripts.formula_policy_study import _REPORT, _table

    data = json.loads(Path(_REPORT).read_bytes())["runs"][0]
    seed = data["seeds"]["calibration"]
    row = next(r for r in data["trials"] if r["id"] == "calibration.ambiguity")
    query = ASK.format(name="batch.csv").replace("net", "score")
    path = project / "batch.csv"
    path.write_bytes(_table(seed)["batch.csv"])
    assert list(call(project, text=query)["output"].values()) == seed["expected"]
    path.write_bytes(_table(row)["batch.csv"])
    assert not call(project, text=query, session="after-change")


def test_same_input_must_still_be_bound_before_voting(project, monkeypatch):
    from atr import formula_flow

    table(project / "batch.csv")
    original = formula_flow.evaluate

    def mutate(*args, **kwargs):
        trial = original(*args, **kwargs)
        assert trial and trial.output
        table(project / "batch.csv", floor=True)
        return trial

    monkeypatch.setattr(formula_flow, "evaluate", mutate)
    packet = dict(
        session_id="a",
        turn_id="b",
        cwd=str(project),
        model="local-model",
        prompt=ASK.format(name="batch.csv"),
    )
    response, _ = adaptive.submit(project.parent / "control", packet, True)
    assert not response
    assert adaptive.status(project.parent / "control")["formula"]["samples"] == 0


def test_upgrade_inference_guide_preserves_local_rules_and_reverses(tmp_path):
    from atr.desktop_workflows import configure, guide

    path = tmp_path / "AGENTS.md"
    old = guide(prior_infer=True)
    path.write_bytes(b"personal" + old + b"end")
    assert configure(tmp_path, True)
    assert path.read_bytes() == b"personal" + guide() + b"end"
    assert len(guide()) <= len(old)
    assert configure(tmp_path, False)
    assert path.read_bytes() == b"personalend"


def test_pending_bad_rule_does_not_poison_future_independent_votes(project):
    assert ask(project, 1)
    assert ask(project, 2, offset=1000, floor=True)
    assert ask(project, 3, offset=2000, floor=True)
    recovered = ask(project, 4, offset=3000, size=3, floor=True)
    assert recovered.get("output") == {"4": 0, "5": 83}


def test_new_role_names_require_a_unique_mapping_and_new_validation(project):
    for i in (1, 2):
        assert ask(project, i, offset=i * 100)
    data = project / "adjust.tsv"
    table(data, 600, size=4, swap=True)
    data.write_bytes(
        data.read_bytes()
        .replace(b"net", b"adjusted")
        .replace(b"gross", b"signal")
        .replace(b"credit", b"dark")
    )
    # Cross-schema hints may not silently pick a rule when the caller did not ask.
    assert not call(
        project, text=ASK.format(name=data.name).replace("net", "adjusted"), session="ordinary"
    )
    query = "沿用之前的计算规则，分析 adjust.tsv，按样例推断 adjusted 的公式，补齐空值。"
    result = call(project, text=query, session="new-schema")
    assert result.get("basis") == "remapped"
    assert result["output"] == {"5": -41, "6": 83}
    data.write_bytes(data.read_bytes().replace(b"-4\t609", b"-9\t609"))
    assert not call(project, text=query, session="conflict")
    assert ask(project, 3, offset=800, size=3)["basis"] == "transferred"


def test_filename_is_not_a_target_or_permission_to_extrapolate(project):
    table(project / "net.csv")
    assert not call(project, text="根据 net.csv 的样例推断错误列的公式，补齐缺失值。")
    data = project / "credits.csv"
    data.write_text(
        "gross,discount,due\n"
        + "".join(f"{50 + i},{i * i % 16},{50 + i - i * i % 16}\n" for i in range(10))
        + "5,25,\n"
    )
    assert not call(
        project, text="推断 credits.csv 中 due 列的整数公式并补齐空值。", session="negative"
    )


def test_refuse_guessing_and_never_attach_another_projects_rules(project):
    for i in range(2):
        assert ask(project, i, offset=100 * i)
    assert not ask(project, 3, size=0)
    table(project / "part.csv", 200, size=3)
    text = ASK.format(name="part.csv")
    for i, conditions in enumerate(
        [dict(model="other"), dict(agent_id="child"), dict(permission_mode="plan")]
    ):
        assert not call(project, text=text, session=f"bad{i}", **conditions)
    for i, prefix in enumerate(
        ["不要读取文件。", "不要使用 ATR。", "先给方案。", "不用公式，", "禁止推断。"]
    ):
        assert not call(project, text=prefix + text, session=f"decline{i}")
    other = project.parent / "elsewhere"
    other.mkdir()
    assert not ask(other, 0, offset=500, size=3)
    assert not call(project, text="分析 part.csv 的标准差。", session="stats").get("formula")


def test_workbench_fallback_and_project_isolation(project, monkeypatch):
    from atr.client_install import install_codex

    home, client = project.parent / "control", project.parent / "client"
    install_codex(home, client)

    def run(i, size):
        table(project / "quota.csv", i * 200, size=size)
        return subprocess.run(
            [sys.executable, "-I", "-B", "-m", "atr.workbench", "infer", "quota.csv", "net"],
            cwd=project,
            env=dict(os.environ, CODEX_HOME=str(client), CODEX_THREAD_ID=f"desk-{i}"),
            capture_output=True,
            timeout=8,
        )

    for i in (1, 2):
        result = run(i, 12)
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout)["output"] == {"13": -41, "14": 83}
    recovered = json.loads(run(3, 3).stdout)
    assert recovered["basis"] == "transferred" and recovered["output"] == {"4": -41, "5": 83}
    monkeypatch.setenv("ATR_NATIVE_MODE", "off")
    assert run(4, 3).returncode != 0
    assert adaptive.status(home)["formula"]["eligible"] == 1
