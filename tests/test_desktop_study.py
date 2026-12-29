"""Cross-turn evidence must survive edits, failed runs and cache skew."""

import pytest
from test_desktop_meter import ID, sample, write

from scripts import desktop_meter


def test_release_clock_replay_prepares_two_distinct_ledgers_in_matching_units(tmp_path):
    import csv
    from fractions import Fraction

    from scripts import desktop_study

    run = desktop_study.prepare(tmp_path, "stress_sci")
    timing, invoice = [
        list(csv.DictReader((tmp_path / run["dir"] / name).read_text().splitlines()))
        for name in ("timing.csv", "invoice.csv")
    ]
    assert len(run["prompts"]) == 2
    changes = []
    for exact, billed in zip(timing, invoice, strict=True):
        value = Fraction(exact.pop("elapsed_ms"))
        issued = int(billed.pop("elapsed_ms"))
        assert value + Fraction(1, 2) >= issued > value - Fraction(1, 2)
        assert exact == billed
        changes.append(value != issued)
    assert any(changes)


def test_report_attributes_receipts_to_host_turns_without_exporting_clocks(
    tmp_path, monkeypatch, capsys
):
    import json
    import sys
    from datetime import datetime

    from test_desktop_meter import call, evt

    from atr import adaptive
    from scripts import desktop_study as study

    workspace = tmp_path / "project"
    workspace.mkdir()
    monkeypatch.chdir(workspace)
    home = tmp_path / "synthetic"
    control = tmp_path / "control"
    directory = "outputs/case-1234abcd"
    monkeypatch.setenv("CODEX_HOME", str(home))
    task = {"prompts": ["first", "second"]}
    prompts = study._prompts(directory, task)
    monkeypatch.setattr(study, "_task", lambda name: task)
    monkeypatch.setattr(
        study,
        "grade",
        lambda root, folder, name, meter, trial: dict(
            name=name,
            meter=meter,
            trial=trial,
            checks={"delivery": True},
            by_turn=[{"passed": True}, {"passed": True}],
        ),
    )
    events = sample()
    events[1] = evt(1, "user_message", message=prompts[0])
    events[8]["payload"]["duration_ms"] = 12
    events[13] = call("exec_command", 2)
    events.insert(10, evt(22, "user_message", message=prompts[1]))
    events.insert(
        2,
        {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [
                    {
                        "type": "input_text",
                        "text": "# AGENTS.md instructions\n<!-- atr-local:start -->",
                    }
                ],
            },
        },
    )
    path = write(home, events)
    header = {"type": "session_meta", "payload": {"id": ID, "cwd": str(workspace)}}
    path.write_text("".join(json.dumps(x) + "\n" for x in [header, *events]), encoding="utf8")
    rec = dict(id=ID, mode="auto", trial=1, name="fixture", dir=directory)
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps([rec]))
    epoch = datetime.fromisoformat("2026-12-01T04:30:00Z").timestamp()
    with adaptive.connect(control) as db:
        db.executemany(
            "INSERT INTO runs(thread,turn,operation,outcome,started) VALUES (?,?,?,?,?)",
            [
                (adaptive.key(ID), f"private-{i}", "delivery.holm", "computed", epoch + sec)
                for i, sec in enumerate([22.9, 9, 23.1, 0, 27, 2.8])
            ],
        )
    monkeypatch.setattr(
        sys,
        "argv",
        ["study", "report", str(manifest), "--audit-desktop", "--learn-home", str(control)],
    )
    study.main()
    raw = capsys.readouterr().out
    row = json.loads(raw)["rows"]["auto"][0]
    assert row["meter"]["noncached"] == 135 and row["assignment"]["isolated"]
    assert row["local_operations"] == [
        dict(operation="delivery.holm", outcome="computed", turn=turn)
        for turn in (None, 1, None, 2, 2, None)
    ]
    for sensitive in (ID, directory, "private-", str(int(epoch))[:8], "2026-12-01T"):
        assert sensitive not in raw


def test_only_audited_pairs_learn_even_when_another_pair_is_mixed(tmp_path, monkeypatch, capsys):
    import json
    import sys
    from pathlib import Path

    from scripts import desktop_study as study

    data = json.loads(
        (Path(__file__).parents[1] / "docs/desktop-challenge-first.json").read_bytes()
    )
    cases = {}
    manifest = []
    for group, rows in data["rows"].items():
        for row in rows:
            ident = str(len(cases))
            cases[ident] = row
            manifest.append(
                dict(
                    id=ident,
                    name=row["name"],
                    trial=row["trial"],
                    mode=group,
                    dir="outputs/case-" + ident.zfill(8),
                )
            )

    def replay(ident, n, binding):
        row = cases[ident]
        binding.turns = binding.matches = n
        binding.guides = row["assignment"]["guide_events"]
        return row["meter"]

    monkeypatch.setattr(study, "measure", replay)
    monkeypatch.setattr(
        study,
        "_attach_operations",
        lambda home, rec, row: rec["mode"] == "auto" or not row["local_operations"],
    )
    monkeypatch.setattr(study, "grade", lambda root, folder, *args: cases[str(int(folder[-8:]))])
    path = tmp_path / "cases.json"
    path.write_text(json.dumps(manifest))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "study",
            "report",
            str(path),
            "--audit-desktop",
            "--learn-home",
            str(tmp_path / "control"),
        ],
    )
    study.main()
    result = json.loads(capsys.readouterr().out)
    assert result["overall"]["verdict"] == "incomplete"
    assert result["audit"]["spent"] == 490396
    assert result["learning"]["matched_pairs"] == 3
    assert result["learning"]["reviewed"] == 0


@pytest.mark.parametrize(
    "name",
    [
        "hard_dev",
        "hard_sci",
        "blind_dev",
        "blind_sci",
        "scale_dev",
        "scale_sci",
        "precision_sci",
        "frontier_sci",
        "frontier_dev",
    ],
)
def test_hard_desktop_pair_gets_same_inputs_isolated_outputs(tmp_path, name):
    from scripts.desktop_study import prepare

    left, right = prepare(tmp_path, name), prepare(tmp_path, name)
    assert left["dir"] != right["dir"]
    assert [s.replace(left["dir"], right["dir"]) for s in left["prompts"]] == right["prompts"]
    a, b = (tmp_path / row["dir"] for row in (left, right))
    files = {p.name: p.read_bytes() for p in a.iterdir()}
    assert files == {p.name: p.read_bytes() for p in b.iterdir()}
    first = next(iter(files))
    (a / first).write_bytes(b"changed")
    assert (b / first).read_bytes() == files[first]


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


def test_combined_audit_quarantines_both_sides_without_erasing_the_bills():
    import json
    from pathlib import Path

    from scripts.desktop_study import report

    docs = Path(__file__).resolve().parents[1] / "docs"
    data = json.loads((docs / "desktop-challenge-first.json").read_text(encoding="utf8"))
    result = report(**data["rows"])
    assert result["overall"]["verdict"] == "incomplete"
    audit = result.get("audit", {})
    assert audit.get("excluded_pairs") == [{"name": "migration", "trial": 1}]
    assert audit["spent"] == 490396
    assert audit["eligible"]["auto"]["noncached"] == 166311
    assert audit["eligible"]["off"]["noncached"] == 171242
    assert audit["eligible"]["auto"]["passed"] == 3
    assert audit["eligible"]["off"]["passed"] == 3
    data["rows"]["off"][0]["meter"]["complete"] = False
    data["rows"]["off"][0]["assignment"].update(
        isolated=False, prompts_matched=False, guide_events=[]
    )
    missing = report(**data["rows"])["audit"]
    assert missing["spent"] is None
    assert missing["eligible"]["verdict"] == "incomplete"
    assert missing["excluded_pairs"] == audit["excluded_pairs"]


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
    assert run("--learn-home", str(control))["learning"]["matched_pairs"] == 0
    baseline = rollouts[1][0]
    baseline.write_text(baseline.read_text().replace("mcp__atr__atr_execute", "mcp__other__run"))
    valid = run("--learn-home", str(control))
    assert valid["learning"]["matched_pairs"] == 1
    assert valid["learning"]["reviewed"] == 0
    for (log, _), arm in zip(rollouts, ["auto", "off"], strict=True):
        lines = log.read_text().replace("mcp__atr__atr_execute", "mcp__other__run").splitlines()

        def rules(on):
            body = "# AGENTS.md instructions\n\n<INSTRUCTIONS>\n"
            if on:
                body += "<!-- atr-local:start -->\natr.workbench\n<!-- atr-local:end -->\n"
            return json.dumps(
                dict(
                    type="response_item",
                    payload=dict(
                        type="message",
                        role="user",
                        content=[dict(type="input_text", text=body + "</INSTRUCTIONS>")],
                    ),
                )
            )

        lines.insert(2, rules(arm == "auto"))
        log.write_text("\n".join(lines) + "\n")
    clean_control = rollouts[1][0].read_text()
    no_receipts = run("--audit-desktop")
    assert no_receipts["rows"]["off"][0]["assignment"]["isolated"]
    assert no_receipts["overall"]["verdict"] == "incomplete"
    assert no_receipts["audit"]["eligible"]["verdict"] == "incomplete"
    changed = clean_control.splitlines()
    changed.insert(-1, rules(True))
    rollouts[1][0].write_text("\n".join(changed) + "\n")
    invalid = run("--audit-desktop")
    assert invalid["overall"]["verdict"] == "incomplete"
    assert invalid["rows"]["off"][0]["meter"]["noncached"] == 135
    assert not invalid["rows"]["off"][0]["assignment"]["isolated"]
    assert run("--learn-home", str(control))["learning"]["matched_pairs"] == 0
    rollouts[1][0].write_text(clean_control)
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
