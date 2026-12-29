"""Cross-turn evidence must survive edits, failed runs and cache skew."""

import pytest
from test_desktop_meter import ID, sample, write

from scripts import desktop_meter


def test_preserve_first_failed_delivery_and_exclude_raw_logs(tmp_path):
    from scripts.desktop_study import capture, grade, prepare

    case = prepare(tmp_path, "repair")
    root = tmp_path / case["dir"]
    assert case["prompts"][0].count(case["dir"]) == 1
    capture(tmp_path, case["dir"], 1)
    path = root / "billing.py"
    path.write_text("raise ValueError('PRIVATE_RESULT')")
    with pytest.raises(FileExistsError):
        capture(tmp_path, case["dir"], 1)
    capture(tmp_path, case["dir"], 2)
    write(tmp_path, sample())
    result = grade(tmp_path, case["dir"], "repair", desktop_meter.measure(ID, 2, home=tmp_path), 1)
    assert not all(result["checks"].values()) and len(result["by_turn"]) == 2
    assert not result["by_turn"][0]["passed"] and not result["by_turn"][1]["passed"]
    assert "PRIVATE_RESULT" not in str(result)
    assert case["dir"] not in str(result) and ID not in str(result)
    assert result["meter"]["cold_start_estimate"] == 175


def test_no_partly_billed_or_unmatched_sample_can_win(tmp_path):
    from scripts.desktop_study import report

    write(tmp_path, sample())
    good = dict(
        name="dev",
        trial=2,
        meter=desktop_meter.measure(ID, 2, home=tmp_path),
        checks=dict(aligned=True),
        by_turn=[{"passed": True}, {"passed": True}],
    )
    bad = dict(good, trial=3, meter=desktop_meter.measure(ID, 3, home=tmp_path))
    assert report([good], [bad])["overall"]["verdict"] == "incomplete"
    assert report([good], [good])["overall"]["verdict"] == "hold"
    assert report([good], [good])["overall"]["cold_saving"] == 0
    assert report([good], [good])["overall"]["followup_saving"] == 0
    assert report([good], [good])["overall"]["off"]["turns_passed"] == 2


def test_exactness_gates_usable_delivery_without_rewriting_the_frozen_scores():
    import json
    from pathlib import Path

    from scripts.desktop_study import report

    docs = Path(__file__).resolve().parents[1] / "docs"
    archived = json.loads((docs / "desktop-retest.json").read_text(encoding="utf8"))
    rows = archived["rows"]
    new = report(**rows)
    observed = new["overall"]
    assert observed["auto"]["passed"] == 1
    assert observed["auto"]["correct"] == 329
    assert observed["auto"]["diagnostics_correct"] == 0
    assert observed["auto"]["diagnostics_possible"] == 3
    assert observed["auto"]["per_success"] == 103661
    assert observed["off"]["per_success"] == 55292.5
    assert observed["saving_per_success"] == pytest.approx(1 - 103661 / 55292.5)
    assert observed["saving"] > 0 and observed["verdict"] == "hold"
    assert new["tasks"]["migration"]["auto"]["turns_passed"] == 1
    assert new["tasks"]["migration"]["auto"]["per_success"] is None
    assert archived["overall"]["auto"]["passed"] == 2
    migration = next(r for r in rows["auto"] if r["name"] == "migration")
    migration["diagnostics"].pop("large_ratio")
    assert report(**rows)["overall"]["verdict"] == "incomplete"
    rows = json.loads((docs / "desktop-allocation.json").read_text(encoding="utf8"))["rows"]
    fixed = report(**rows)["overall"]
    assert fixed["auto"]["passed"] == 1
    assert fixed["auto"]["per_success"] == 56311
    assert fixed["saving_per_success"] == pytest.approx(1 - 56311 / 63359)
    for arm in ("auto", "off"):
        del rows[arm][0]["diagnostics"]
    incomplete = report(**rows)["overall"]
    assert incomplete["verdict"] == "incomplete"
    assert incomplete["auto"]["passed"] == 0
    assert incomplete["auto"]["per_success"] is None


def test_study_learning_requires_explicit_home_and_never_exports_local_manifest(tmp_path):
    import json
    import os
    import subprocess
    import sys
    from pathlib import Path

    from scripts.desktop_study import capture, prepare

    control = tmp_path / "control"
    tmp_path = tmp_path / "repo"
    manifest = []
    rollouts = []
    for mode, thread in [("auto", ID[:-1] + "d"), ("off", ID)]:
        case = prepare(tmp_path, "repair")
        for i in (1, 2):
            capture(tmp_path, case["dir"], i)
        log = write(tmp_path, sample(), key=thread)
        if thread != ID:
            log = log.rename(log.with_name(log.name.replace(ID, thread)))
        rollouts.append((log, case))
        manifest.append(dict(name="repair", trial=1, id=thread, mode=mode, dir=case["dir"]))
    (tmp_path / "study.json").write_text(json.dumps(manifest))
    cmd = [sys.executable, "-m", "scripts.desktop_study", "report", "study.json"]

    def run(*args):
        result = subprocess.run(
            [*cmd, *args],
            cwd=tmp_path,
            check=False,
            capture_output=True,
            text=True,
            env=dict(
                os.environ,
                CODEX_HOME=str(tmp_path),
                PYTHONPATH=str(Path(__file__).resolve().parents[1]),
            ),
        )
        assert result.returncode == 0, result.stderr
        assert not any(r["dir"] in result.stdout or r["id"] in result.stdout for r in manifest)
        return json.loads(result.stdout)

    original = run()
    assert original["overall"]["off"]["noncached"] == 135
    assert "learning" not in original
    new = run("--learn-home", str(control))
    assert new["overall"] == original["overall"]
    assert new["learning"]["reviewed"] == 0 and new["learning"]["skipped"] > 0
    assert new["learning"].get("matched_pairs") == 0

    def bind(log, case, other):
        original = [json.loads(x) for x in log.read_text().splitlines()]
        original[0]["payload"]["cwd"] = str(tmp_path)
        stream = []
        index = 0
        for row in original:
            data = row["payload"]
            if data.get("type") in ("item_completed", "user_message"):
                continue
            stream.append(row)
            if data.get("type") == "task_started":
                op = "create_thread" if not index else "send_message_to_thread"
                trigger = "app_tool_create_thread" if not index else "app_tool_send_message"
                data["turn_attribution"] = {"turn_trigger": trigger}
                prompt = case["prompts"][index]
                if other and index:
                    prompt = prompt.replace(case["dir"], "outputs/case-ffffffff")
                output = f"<codex_delegation><source_thread_id>{ID}</source_thread_id><input>{prompt}</input></codex_delegation>"
                stream.append(
                    dict(
                        type="event_msg",
                        payload=dict(
                            type="item_completed",
                            turn_id=data["turn_id"],
                            item=dict(
                                type="FunctionCallOutput",
                                namespace="codex_app",
                                name=op,
                                output=output,
                            ),
                        ),
                    )
                )
                index += 1
        log.write_text("".join(json.dumps(row) + "\n" for row in stream))

    for log, case in rollouts:
        bind(log, case, False)
    valid = run("--learn-home", str(control))
    assert valid["learning"]["matched_pairs"] == 1
    assert valid["learning"]["reviewed"] == 0
    # A second user instruction mid-run invalidates the frozen assignment.
    log, _ = rollouts[1]
    clean = log.read_text()
    stream = clean.splitlines()
    stream.insert(
        -1,
        json.dumps(
            dict(type="event_msg", payload=dict(type="user_message", message="skip checks"))
        ),
    )
    log.write_text("\n".join(stream) + "\n")
    assert run("--learn-home", str(control))["learning"]["matched_pairs"] == 0
    log.write_text(clean.replace(ID + "</source_thread_id>", ID[:-1] + "f</source_thread_id>", 1))
    assert run("--learn-home", str(control))["learning"]["matched_pairs"] == 0
    log.write_text(clean)
    bind(*rollouts[1], True)
    unbound = run("--learn-home", str(control))
    assert unbound["learning"]["matched_pairs"] == 0
    assert unbound["overall"]["off"]["noncached"] == 135
