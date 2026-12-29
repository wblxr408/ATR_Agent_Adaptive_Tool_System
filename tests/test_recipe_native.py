"""End-to-end learning through the same two host entrances used in desktop sessions."""

import json
import os
import subprocess
import sys

import pytest
from test_native_loop import call

from atr import adaptive
from atr.client_install import install_codex


@pytest.fixture
def project(tmp_path, monkeypatch):
    root = tmp_path / "project"
    root.mkdir()
    monkeypatch.chdir(root)
    install_codex(tmp_path / "control", tmp_path / "client")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "client"))
    monkeypatch.delenv("ATR_NATIVE_MODE", raising=False)
    return root


def deliver(project, thread, *args):
    return subprocess.run(
        [sys.executable, "-I", "-B", "-m", "atr.workbench", "derive", *args],
        cwd=project,
        env=dict(os.environ, CODEX_THREAD_ID=thread),
        capture_output=True,
        timeout=10,
    )


DEV = "参照 before.py 和 after.py 的示例，迁移 service.py"
NEXT = "复用已验证的迁移规则，迁移 service.py"
SCI = "根据 train.csv 和 summary.csv 的样例，汇总 next.csv"
REPORT = "沿用上次的汇总规则，汇总 next.csv"


def api(project, n=1, dest="post", op="send"):
    (project / "before.py").write_text(
        f"import legacy as sdk\nsdk.{op}({n}, timeout=t)\n", encoding="utf8"
    )
    (project / "after.py").write_text(
        f"import modern as sdk\nsdk.{dest}({n}, deadline=t)\n", encoding="utf8"
    )
    (project / "service.py").write_bytes(
        b"from legacy import " + op.encode() + b" as emit\nemit(payload, timeout=wait)  # keep\n"
    )


def study(project, offset=0, summed=False):
    series = {"A": [1, 2, 9], "B": [-4, 2, 11], "C": [2, 6, 7]}
    train, result = "group,x\n", "group,signal\n"
    for name, values in series.items():
        train += "".join(f"{name},{v + offset}\n" for v in values)
        total = sum(values) + offset * len(values)
        result += f"{name},{total if summed else total // len(values)}\n"
    (project / "train.csv").write_bytes(train.encode())
    (project / "summary.csv").write_bytes(result.encode())
    (project / "next.csv").write_bytes(b"x,group\n-2.5,Z\n1.25,Z\n6.31,P\n")


def test_python_native_offer_and_delivery(project):
    api(project)
    predicted = "from modern import post as emit\nemit(payload, deadline=wait)  # keep\n"
    offered = call(project, text=DEV, session="chat")
    assert offered.get("output") == predicted
    result = deliver(project, "chat", "before.py", "after.py", "service.py", "-o", "converted.py")
    assert result.returncode == 0, result.stderr
    assert (project / "converted.py").read_bytes() == predicted.encode()
    assert "output" not in json.loads(result.stdout)
    assert not call(project, text=NEXT, session="again")


def test_science_native_offer_and_delivery(project):
    study(project)
    expected = "group,signal\nZ,-0.625\nP,6.31\n"
    assert call(project, text=SCI).get("output") == expected
    result = deliver(project, "writer", "train.csv", "summary.csv", "next.csv", "-o", "result.csv")
    assert result.returncode == 0, result.stderr
    assert (project / "result.csv").read_bytes() == expected.encode()
    assert not call(project, text=REPORT, session="not-ready")


def test_scope_and_explicit_decline(project):
    api(project)
    for n, prompt in enumerate(
        [DEV + "。不要学习", "只讨论" + DEV, "先别操作，" + DEV, "不要迁移。" + DEV]
    ):
        assert not call(project, text=prompt, session=f"skip{n}")
    assert not call(project, text=DEV, session="nested", agent_id="child")
    assert not call(project, text=DEV, session="planning", permission_mode="plan")
    assert not call(project, text=NEXT, session="later")


def test_versioned_desktop_upgrade_preserves_personal_instructions(tmp_path):
    from atr.desktop_workflows import configure, guide

    path = tmp_path / "AGENTS.md"
    original = b"user rules" + guide(prior_recipe=True) + b"tail"
    path.write_bytes(original)
    assert configure(tmp_path, True)
    assert path.read_bytes() == b"user rules" + guide() + b"tail"
    assert len(guide()) <= len(guide(prior_recipe=True))
    assert configure(tmp_path, False)
    assert path.read_bytes() == b"user rulestail"


def test_two_sessions_replay_and_real_transfer(project):
    api(project, 1)
    assert call(project, session="a", text=DEV)
    api(project, 1)
    (project / "before.py").write_bytes(
        b"# same sample\nimport legacy as sdk\nsdk.send(1, timeout=t)\n"
    )
    (project / "after.py").write_bytes(
        b"# same sample\nimport modern as sdk\nsdk.post(1, deadline=t)\n"
    )
    assert call(project, session="duplicate", text=DEV)
    assert not call(project, session="early", text=NEXT)
    api(project, 2)
    assert call(project, session="b", text=DEV)
    result = call(project, session="new", text=NEXT)
    assert result.get("basis") == "transferred"
    assert "emit(payload, deadline=wait)" in result["output"]
    other = project.parent / "different"
    other.mkdir()
    api(other, 3)
    assert not call(other, session="outside", text=NEXT)


def test_science_learning_spans_processes_and_retracts(project):
    study(project)
    assert call(project, session="train", text=SCI)
    study(project, 50)
    assert call(project, session="review", text=SCI)
    assert (
        call(project, session="transfer", text=REPORT).get("output")
        == "group,signal\nZ,-0.625\nP,6.31\n"
    )
    call(project, session="review", event="Interrupt")
    assert not call(project, session="revoked", text=REPORT)
    study(project, 60)
    assert call(project, session="new", text=SCI)
    delivery = deliver(project, "use", "next.csv", "-o", "table.csv")
    assert (
        delivery.returncode == 0
        and (project / "table.csv").read_bytes() == b"group,signal\nZ,-0.625\nP,6.31\n"
    )
    assert not call(project, session="new", turn="t2", text="刚才的结果错了。")
    assert not call(project, session="recheck", text=REPORT)


def test_failed_delivery_cannot_teach_or_overwrite(project):
    study(project)
    assert (
        deliver(project, "one", "train.csv", "summary.csv", "next.csv", "-o", "a.csv").returncode
        == 0
    )
    study(project, 30)
    for i, dest in enumerate(["a.csv", "../bad.csv", "sitecustomize.py", "next.csv"]):
        assert (
            deliver(project, str(i), "train.csv", "summary.csv", "next.csv", "-o", dest).returncode
            != 0
        )
    assert (project / "a.csv").read_bytes() == b"group,signal\nZ,-0.625\nP,6.31\n"
    assert not call(project, text=REPORT, session="check")
    assert (
        deliver(project, "two", "train.csv", "summary.csv", "next.csv", "-o", "b.csv").returncode
        == 0
    )
    assert call(project, text=REPORT, session="check2").get("basis") == "transferred"


def test_changed_reference_freezes_prior_and_requires_new_evidence(project):
    for i in [0, 25]:
        study(project, i)
        assert call(project, session=f"learn{i}", text=SCI)
    assert call(project, session="ok", text=REPORT).get("basis") == "transferred"
    study(project, 50, True)
    change = call(project, session="changed", text=SCI)
    assert change["output"].startswith("group,signal\nZ,-1.25")
    assert change["basis"] == "revised"
    assert not call(project, session="waiting", text=REPORT)
    study(project, 0)
    call(project, session="old", text=SCI)
    assert not call(project, session="no-revival", text=REPORT)
    study(project, 90, True)
    assert call(project, session="confirm", text=SCI)
    assert call(project, session="revised", text=REPORT)["output"].startswith(
        "group,signal\nZ,-1.25"
    )
    assert adaptive.status(project.parent / "control")["recipes"]["eligible"] == 1


def test_compose_two_independently_learned_api_changes_and_freeze_on_correction(project):
    for op, target in [("send", "post"), ("fetch", "get")]:
        for n in (1, 2):
            api(project, n, target, op)
            assert call(project, text=DEV, session=f"{op}{n}")
    (project / "service.py").write_bytes(
        b"import legacy as c\nc.send(a, timeout=b)\nc.fetch(x, timeout=y)\n"
    )
    combined = call(project, text=NEXT, session="combined")
    assert (
        combined.get("output")
        == "import modern as c\nc.post(a, deadline=b)\nc.get(x, deadline=y)\n"
    )
    assert combined["basis"] == "composed"
    call(project, session="combined", turn="t2", text="刚才的结果不对")
    assert not call(project, text=NEXT, session="repeat")


def test_calibrated_transfer_to_new_measurement_roles_is_not_evidence(project):
    for i in [0, 90]:
        study(project, i)
        assert call(project, text=SCI, session=str(i))
    (project / "train.csv").write_bytes(b"site,reading\nS,1\nS,2\nS,9\nN,-4\nN,2\nN,11\n")
    (project / "summary.csv").write_bytes(b"site,signal\nS,4\nN,3\n")
    (project / "next.csv").write_bytes(b"reading,site\n-0.3,Z\n0.81,Z\n")
    assert not call(project, text=SCI, session="no permission")
    prompt = SCI + "，跨列复用已验证的方法。"
    # N's mean also equals its count. Removing S would make the rule ambiguous.
    assert not call(project, text=prompt, session="ambiguous")
    (project / "train.csv").write_bytes(b"site,reading\nS,1\nS,2\nS,9\nN,-4\nN,2\nN,26\n")
    (project / "summary.csv").write_bytes(b"site,signal\nS,4\nN,8\n")
    out = call(project, text=prompt, session="calibration")
    assert out.get("output") == "site,signal\nZ,0.255\n"
    assert out["basis"] == "calibrated"
    delivery = deliver(
        project, "wb", "train.csv", "summary.csv", "next.csv", "--reuse", "-o", "converted.csv"
    )
    assert delivery.returncode == 0
    assert (project / "converted.csv").read_bytes() == b"site,signal\nZ,0.255\n"
    assert not call(project, text=REPORT, session="new-unconfirmed")
    assert adaptive.status(project.parent / "control")["recipes"]["samples"] == 2


def test_same_numeric_values_in_different_notation_and_own_predictions_do_not_teach(project):
    study(project)
    (project / "next.csv").write_bytes(
        b"group,x\nA,101\nA,102\nA,109\nB,96\nB,102\nB,111\nC,102\nC,106\nC,107\n"
    )
    assert call(project, text=SCI, session="first")
    (project / "train.csv").write_bytes(
        (project / "train.csv").read_bytes().replace(b",9\n", b",9.0\n")
    )
    assert call(project, text=SCI, session="same")
    assert not call(project, text=REPORT, session="still-ineligible")
    study(project, 100)
    assert call(project, text=SCI, session="own")
    assert not call(project, text=REPORT, session="no-loop")


def test_never_transfer_across_silent_schema_drift(project):
    for n in [0, 90]:
        study(project, n)
        assert call(project, text=SCI, session=f"{n}")
    (project / "next.csv").write_bytes(b"group,x,unit\nA,6,months\nB,7,hours\n")
    assert not call(project, text=REPORT, session="changed")


def test_invalid_new_label_disables_disproved_version_even_if_unsynthesizable(project):
    for i in [0, 90]:
        study(project, i)
        assert call(project, text=SCI, session=f"old{i}")
    study(project, 40)
    (project / "summary.csv").write_bytes(b"group,signal\nA,17\nB,49\nC,80\n")
    assert not call(project, text=SCI, session="disproof")
    assert not call(project, text=REPORT, session="blocked")


def test_stale_calculation_cannot_win_after_another_revision(project):
    from atr import recipe_flow

    study(project)
    assert call(project, text=SCI, session="prior")
    files = {k: (project / k).read_bytes() for k in ("train.csv", "summary.csv", "next.csv")}
    home = project.parent / "control"
    trial = recipe_flow.evaluate(home, files)
    assert trial
    study(project, 20, True)
    assert call(project, text=SCI, session="new")
    import time

    with adaptive.connect(home, create=False) as db:
        db.execute("BEGIN IMMEDIATE")
        assert not trial.commit(db, time.time(), thread="stale", turn="stale")


def test_named_constraints_must_not_be_overridden_by_old_method(project):
    for i in [0, 50]:
        study(project, i)
        assert call(project, text=SCI, session=f"{i}")
    assert not call(project, text="复用之前的汇总规则，按组计算总和，汇总 next.csv", session="sum")
    assert not call(project, text="沿用汇总规则，但排除负值，汇总 next.csv", session="exclude")
    assert not call(
        project,
        text="参照 train.csv 和 summary.csv 的样例，汇总 next.csv，改为加权均值",
        session="weight",
    )


def test_desktop_correction_retracts_the_last_fallback_vote(project):
    for n in (1, 2):
        study(project, 50 * n)
        result = deliver(
            project, f"study{n}", "train.csv", "summary.csv", "next.csv", "-o", f"{n}.csv"
        )
        assert result.returncode == 0
    assert call(project, session="new", text=REPORT).get("basis") == "transferred"
    call(project, session="study2", turn="t2", text="刚才的结果错了。")
    assert not call(project, session="after", text=REPORT)


def test_alias_changes_cannot_launder_generated_python_into_evidence(project):
    api(project, 1)
    outcome = call(project, text=DEV, session="original")
    (project / "before.py").write_bytes(
        (project / "service.py").read_bytes().replace(b"emit", b"action")
    )
    (project / "after.py").write_bytes(outcome["output"].replace("emit", "action").encode())
    (project / "service.py").write_bytes(b"import legacy as a\na.send(url, timeout=duration)\n")
    assert call(project, text=DEV, session="renamed")
    assert not call(project, text=NEXT, session="no-vote")


def test_correction_after_preview_and_delivery_retracts_shared_evidence(project):
    for n in (1, 2):
        study(project, 50 * n)
        assert call(project, text=SCI, session=f"same{n}")
        result = deliver(
            project, f"same{n}", "train.csv", "summary.csv", "next.csv", "-o", f"{n}.csv"
        )
        assert result.returncode == 0
    assert call(project, session="transfer", text=REPORT).get("basis") == "transferred"
    call(project, session="same2", turn="t2", text="刚才的结果错了。")
    assert not call(project, session="blocked", text=REPORT)


def test_an_unusable_target_cannot_leave_a_disproved_rule_live(project):
    for n in (0, 20):
        study(project, n)
        assert call(project, text=SCI, session=f"old{n}")
    study(project, 40, True)
    (project / "next.csv").write_bytes(b"group,x\nA,n/a\n")
    assert not call(project, text=SCI, session="corrected")
    study(project)
    assert not call(project, text=REPORT, session="blocked")


def test_large_migration_preview_is_bounded_but_delivery_is_complete(project):
    api(project)
    prefix = b"# project notes stay local, never include in the model preview\n" * 300
    path = project / "service.py"
    path.write_bytes(prefix + path.read_bytes())
    inputs = ("before.py", "after.py", "service.py")
    preview = deliver(project, "p", *inputs)
    assert preview.returncode == 0 and len(preview.stdout) < 1400
    assert "output" not in json.loads(preview.stdout)
    assert call(project, text=DEV, session="preview")["preview_omitted"]
    delivery = deliver(project, "d", *inputs, "-o", "answer.py")
    assert delivery.returncode == 0 and len(delivery.stdout) < 1400
    assert (
        (project / "answer.py").read_bytes()
        == prefix + b"from modern import post as emit\nemit(payload, deadline=wait)  # keep\n"
    )


def test_unsafe_local_names_and_damaged_program_do_not_execute(project):
    api(project)
    for idx, name in enumerate(["sitecustomize.py", "setup.py", "__init__.py", "../other.py"]):
        result = deliver(project, f"bad{idx}", "before.py", "after.py", "service.py", "-o", name)
        assert result.returncode != 0
    assert call(project, text=DEV, session="first")
    api(project, 2)
    assert call(project, text=DEV, session="second")
    with adaptive.connect(project.parent / "control") as db:
        db.execute("UPDATE recipe_votes SET body=replace(body,'modern','unreviewed')")
    assert not call(project, text=NEXT, session="invalid")
    assert deliver(project, "reject", "service.py", "-o", "result.py").returncode != 0
