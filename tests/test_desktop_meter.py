"""Desktop multi-turn accounting against synthetic, isolated rollouts."""

import json
from datetime import UTC, datetime

import pytest

from scripts import desktop_meter

ID = "01a2bf8e-6a4b-7ac0-8369-123456789abc"
HIDDEN = "do-not-export-user-message"
DAY = datetime.fromtimestamp(int(ID.replace("-", "")[:12], 16) / 1000, UTC)


def evt(sec, kind, **kw):
    return {
        "timestamp": f"2026-12-01T04:30:{sec:02d}Z",
        "type": "event_msg",
        "payload": {"type": kind, **kw},
    }


def spend(sec, gross, cached, out):
    return evt(
        sec,
        "token_count",
        info={
            "total_token_usage": dict(
                input_tokens=gross,
                cached_input_tokens=cached,
                output_tokens=out,
                reasoning_output_tokens=1,
            )
        },
    )


def call(kind, i, **kw):
    return {
        "type": "response_item",
        "payload": {
            "type": "function_call",
            "name": kind,
            "call_id": str(i),
            "arguments": HIDDEN,
            **kw,
        },
    }


def write(home, lines, key=ID):
    target = (
        home
        / "sessions"
        / DAY.strftime("%Y/%m/%d")
        / ("rollout-2026-12-29T04-30-00-" + ID + ".jsonl")
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    header = dict(type="session_meta", payload={"id": key, "cwd": HIDDEN})
    target.write_text("".join(json.dumps(row) + "\n" for row in [header, *lines]), encoding="utf8")
    return target


def sample():
    def context(turn):
        return {
            "type": "turn_context",
            "payload": {"turn_id": turn, "model": "gpt-6.3-astra", "effort": "ultra"},
        }

    return [
        evt(1, "task_started", turn_id="a"),
        evt(1, "user_message", message=HIDDEN),
        context("a"),
        spend(2, 100, 40, 10),
        call("exec_command", 1),
        call("exec_command", 1),
        spend(3, 130, 60, 15),
        spend(3, 130, 60, 15),
        evt(4, "task_complete", turn_id="a", last_agent_message=HIDDEN),
        evt(22, "task_started", turn_id="b"),
        context("b"),
        evt(22, "token_count", info=None),
        spend(22, 130, 60, 15),
        call("mcp__atr__atr_execute", 2),
        spend(25, 200, 100, 35),
        evt(26, "task_complete", turn_id="b"),
    ]


def test_turn_lookup_requires_a_unique_utc_interval(tmp_path):
    from pathlib import Path

    rows = sample()
    rows[9]["timestamp"] = "2026-12-01T12:30:03.250+08:00"
    rows.insert(10, evt(22, "user_message", message=HIDDEN))
    write(tmp_path, rows)
    binding = desktop_meter.StudyBinding(Path(HIDDEN), [HIDDEN, HIDDEN])
    result = desktop_meter.measure(ID, 2, home=tmp_path, binding=binding)
    assert binding.matched and result["complete"] and result["noncached"] == 135
    base = datetime.fromisoformat("2026-12-01T04:30:00Z").timestamp()
    assert binding.turn_for(base + 3.20) == 1
    assert binding.turn_for(base + 3.30) is None
    assert binding.turn_for(base + 4.10) == 2
    assert binding.turn_for(None) is None
    assert binding.turn_for(float("nan")) is None


def test_missing_clock_offset_preserves_billing_but_not_turn_attribution(tmp_path):
    from pathlib import Path

    rows = sample()
    rows[0]["timestamp"] = rows[0]["timestamp"].removesuffix("Z")
    rows[8]["timestamp"] = rows[8]["timestamp"].removesuffix("Z")
    rows.insert(10, evt(22, "user_message", message=HIDDEN))
    write(tmp_path, rows)
    binding = desktop_meter.StudyBinding(Path(HIDDEN), [HIDDEN, HIDDEN])
    result = desktop_meter.measure(ID, 2, home=tmp_path, binding=binding)
    assert result["complete"] and result["noncached"] == 135
    base = datetime.fromisoformat("2026-12-01T04:30:00Z").timestamp()
    assert binding.turn_for(base + 2) is None
    assert binding.turn_for(base + 24) == 2


def test_active_time_and_delta_billing_skip_duplicate_and_idle_time(tmp_path):
    write(tmp_path, sample())
    result = desktop_meter.measure(ID, 2, home=tmp_path)
    assert result.get("noncached") == 135 and result["uncached_input"] == 100
    assert result["complete"] and result["elapsed_ms"] == 7000
    assert result["commands"] == result["mcp"] == 1
    assert result.get("atr_mcp") == 1
    assert [turn["atr_mcp"] for turn in result["turns"]] == [0, 1]
    assert [t["noncached"] for t in result["turns"]] == [85, 50]
    assert [t["elapsed_ms"] for t in result["turns"]] == [3000, 4000]
    assert HIDDEN not in json.dumps(result) and ID not in json.dumps(result)
    assert [t["first_request_cached"] for t in result["turns"]] == [40, 40]
    assert [t["first_request_input"] for t in result["turns"]] == [100, 70]
    assert result["cold_start_estimate"] == 175


@pytest.mark.parametrize(
    "case",
    [
        "bill",
        "prefix",
        "bad_number",
        "reset",
        "aborted",
        "missing_end",
        "wrong_id",
        "helper",
        "turn_missing",
        "truncated",
        "wrong_thread",
    ],
)
def test_incomplete_or_mixed_rollouts_cannot_be_claimed_as_improvement(tmp_path, case):
    rows = sample()
    if case == "bill":
        rows[-2] = spend(25, 130, 60, 15)
    elif case == "prefix":
        rows.insert(0, spend(0, 10, 3, 1))
    elif case == "bad_number":
        rows[-2] = spend(25, 200, True, 35)
    elif case == "reset":
        rows[-2] = spend(25, 10, 1, 2)
    elif case == "aborted":
        rows[-1] = evt(27, "turn_aborted", turn_id="b", reason=HIDDEN)
    elif case == "missing_end":
        rows.pop()
    elif case == "wrong_id":
        rows[-1] = evt(27, "task_complete", turn_id="a")
    elif case == "helper":
        rows.insert(-1, call("spawn_agent", 3))
    elif case == "turn_missing":
        rows = rows[:9]
    file = write(tmp_path, rows, "different" if case == "wrong_thread" else ID)
    if case == "truncated":
        with file.open("ab") as f:
            f.write(b'{"type"')
    result = desktop_meter.measure(ID, 2, home=tmp_path)
    assert result.get("complete") is False and result["issues"]
    assert HIDDEN not in json.dumps(result)
    if case == "helper":
        assert result["agents"] == 1
    if case == "bill":
        assert result["turns"][0]["noncached"] == 85 and result["turns"][1]["usage"] is None
        assert result["noncached"] is None


def test_exact_matching_rollout_only(tmp_path):
    write(tmp_path, sample())
    for key in (ID[:-1] + "d", "../" + ID, "*", ID + "*", HIDDEN):
        result = desktop_meter.measure(key, 2, home=tmp_path)
        assert not result["complete"] and not result["turns"] and key not in str(result)


@pytest.mark.parametrize("mismatch", ["delta", "gross", "reasoning", "none"])
def test_last_response_must_agree_with_cumulative_difference(tmp_path, mismatch):
    rows = sample()
    info = rows[-2]["payload"]["info"]
    info["last_token_usage"] = dict(
        input_tokens=70, cached_input_tokens=40, output_tokens=20, reasoning_output_tokens=0
    )
    if mismatch == "delta":
        info["last_token_usage"]["cached_input_tokens"] = 39
    elif mismatch == "gross":
        info["total_token_usage"]["total_tokens"] = 236
    elif mismatch == "reasoning":
        info["last_token_usage"]["reasoning_output_tokens"] = 8
    write(tmp_path, rows)
    result = desktop_meter.measure(ID, 2, home=tmp_path)
    if mismatch == "none":
        assert result["complete"] and result["noncached"] == 135
    else:
        assert not result["complete"] and result["noncached"] is None


@pytest.mark.parametrize(
    ("script", "status", "calls", "failures", "unknown"),
    [
        ("python -m atr.workbench plan", "completed", 1, 0, 0),
        ("python -m atr.workbench delivery --help", "completed", 0, 0, 0),
        (
            "python -m atr.workbench split --help; python -m atr.workbench split x g k n 1 q",
            "failed",
            1,
            1,
            0,
        ),
        (
            "Get-ChildItem | Select-Object Name\n& 'D:\\tool\\python.exe' -I -B -m atr.workbench cost a.json x y audit",
            "completed",
            1,
            0,
            0,
        ),
        (r"""& 'D:\tool root\Scripts\python.exe' -m atr.workbench plan""", "failed", 1, 1, 0),
        ('$py="python"; & $py -m "atr.workbench" check', "completed", 1, 0, 0),
        ("py -3.12 -m atr.workbench run", "failed", 1, 1, 0),
        (r"python .\atr\workbench.py run", "completed", 1, 0, 0),
        ("python -m atr.workbench run; python -m atr.workbench view", "failed", 2, 1, 1),
        ("python -m atr.workbench run | Out-String", "completed", 1, 0, 1),
        ("# python -m atr.workbench run", "completed", 0, 0, 0),
        ('Write-Output "python -m atr.workbench run"', "completed", 0, 0, 0),
        ("Write-Output 'text; python -m atr.workbench run;'", "completed", 0, 0, 0),
        ("rg atr.workbench docs/", "completed", 0, 0, 0),
        ("python -m atr.workbench_other", "completed", 0, 0, 0),
        ("python -c 'print(\"atr.workbench\")'", "completed", 0, 0, 0),
    ],
)
def test_workbench_counts_executed_commands_only(
    tmp_path, script, status, calls, failures, unknown
):
    bill = spend(2, 100, 80, 20)
    usage = bill["payload"]["info"]["total_token_usage"]
    cmd = evt(
        2,
        "item_completed",
        thread_id=ID,
        turn_id="a",
        item=dict(
            type="CommandExecution",
            id="1",
            command=["powershell.exe", "-NoProfile", "-Command", script],
            aggregated_output=HIDDEN + " python -m atr.workbench run",
            status=status,
        ),
    )
    write(
        tmp_path,
        [
            evt(1, "task_started", turn_id="a", root_turn_id="z"),
            call("exec", 1, input='await tools.exec_command({cmd:"python -m atr.workbench run"})'),
            cmd,
            cmd,
            dict(
                type="token_usage_record",
                payload=dict(
                    thread_id=ID,
                    turn_id="a",
                    root_turn_id="z",
                    response_id="r",
                    usage=usage,
                    turn_token_usage=usage,
                    thread_token_usage=usage,
                ),
            ),
            bill,
            evt(3, "task_complete", turn_id="a"),
        ],
    )
    result = desktop_meter.measure(ID, 1, home=tmp_path)
    assert result["complete"] and result["commands"] == 1
    assert result["workbench_calls"] == calls
    assert result["workbench_failures"] == failures
    assert result["workbench_unknown"] == unknown
    assert result["command_failures"] == int(status == "failed")
    assert HIDDEN not in str(result) and script not in str(result)


def test_compare_reports_quality_and_cache_shifts_once(tmp_path):
    def grade(lines, check):
        write(tmp_path, lines)
        return {
            "name": "d",
            "trial": 1,
            "meter": desktop_meter.measure(ID, 2, home=tmp_path),
            "checks": {"first": True, "second": check},
        }

    before = grade(sample(), False)
    rows = sample()
    rows[-2] = spend(25, 190, 60, 25)
    after = grade(rows, True)
    result = desktop_meter.compare([before], [after])
    assert result.get("verdict") == "hold"
    assert result["saving"] == pytest.approx(1 - 155 / 135)
    assert result["off"]["passed"] == 0 and result["off"]["correct"] == 1
    assert result["auto"]["passed"] == 1 and result["auto"]["quality"] == 1
    rows[-2] = spend(25, 190, 120, 25)
    after = grade(rows, True)
    assert desktop_meter.compare([before], [after])["verdict"] == "sample_improved"
    for a, b in [([before], []), ([before, before], [after]), ([before], [grade(rows[:-1], True)])]:
        assert desktop_meter.compare(a, b)["verdict"] == "incomplete"
    assert result["auto"]["cache_rate"] == pytest.approx(60 / 190)
    assert result["quality_gain"] == 0.5 and result["completion_gain"] == 1
    equal = grade(sample(), True)
    assert desktop_meter.compare([equal], [after])["verdict"] == "hold"
    partial = desktop_meter.compare([before], [grade(rows[:-1], True)])
    assert partial["auto"]["passed"] == 0 and partial["auto"]["attempts"] == 1
    for r in (before, after):
        r["meter"]["turns"][0].pop("effort")
        assert desktop_meter.compare([before], [after])["verdict"] == "incomplete"


@pytest.mark.parametrize(
    "scenario",
    [
        "complete",
        "badparent",
        "child_missing",
        "subturn",
        "different_bill",
        "child_total",
        "conflicting_receipt",
        "child_interaction",
        "reply_to_parent",
        "start_parent",
        "child_last_bill_missing",
    ],
)
def test_desktop_receipts_link_child_costs_once_without_adding_overlap(tmp_path, scenario):
    child = ID[:-1] + "d"

    def receipt(key, turn, root, total):
        return {
            "type": "token_usage_record",
            "payload": {
                "thread_id": key,
                "turn_id": turn,
                "root_turn_id": root,
                "response_id": "r" + turn,
                "usage": total,
                "turn_token_usage": total,
                "thread_token_usage": total,
            },
        }

    def action(key, turn, category, tag, **kw):
        return evt(
            2,
            "item_completed",
            thread_id=key,
            turn_id=turn,
            item={"id": tag, "type": category, **kw},
        )

    charge = spend(3, 100, 80, 8)
    direct = receipt(ID, "a", "bill", charge["payload"]["info"]["total_token_usage"])
    root = [
        evt(
            1,
            "task_started",
            turn_id="a",
            root_turn_id="bill",
            turn_attribution={"turn_trigger": "app_tool_create_thread"},
        ),
        {
            "type": "response_item",
            "payload": {"type": "message", "role": "user", "content": HIDDEN},
        },
        call("spawn_agent", 2),
        call("exec", 3),
        action(ID, "a", "SubAgentActivity", "1", kind="started", agent_thread_id=child),
        action(ID, "a", "CommandExecution", "2", exit_code=0, command=HIDDEN),
        action(ID, "a", "CommandExecution", "3", status="failed", command=HIDDEN),
        action(ID, "a", "SubAgentActivity", "4", kind="completed", agent_thread_id=child),
        direct,
        direct,
        spend(3, 90, 80, 8) if scenario == "different_bill" else charge,
        evt(5, "task_complete", turn_id="a", duration_ms=4100),
    ]
    if scenario == "child_interaction":
        second = receipt(ID, "c", "bill", charge["payload"]["info"]["total_token_usage"])
        second["payload"]["thread_token_usage"] = {
            k: v * 2 for k, v in second["payload"]["usage"].items()
        }
        root.extend(
            [
                evt(
                    10,
                    "task_started",
                    turn_id="c",
                    root_turn_id="bill",
                    turn_attribution={"turn_trigger": "app_tool_send_message"},
                ),
                action(ID, "c", "SubAgentActivity", "5", kind="interacted", agent_thread_id=child),
                second,
                evt(
                    12,
                    "token_count",
                    info={"total_token_usage": second["payload"]["thread_token_usage"]},
                ),
                evt(13, "task_complete", turn_id="c"),
            ]
        )
    path = write(tmp_path, root)
    if scenario != "child_missing":
        subpath = path.with_name(path.name.replace(ID, child))
        total = spend(2, 30, 15, 4)["payload"]["info"]["total_token_usage"]
        record = receipt(child, "b", "bill" if scenario != "subturn" else "unrelated", total)
        if scenario == "child_total":
            record["payload"]["thread_token_usage"] = dict(total, input_tokens=400)
        header = {
            "type": "session_meta",
            "payload": {
                "id": child,
                "source": {
                    "subagent": {
                        "thread_spawn": {
                            "parent_thread_id": "different" if scenario == "badparent" else ID
                        }
                    }
                },
            },
        }
        rows = [
            header,
            *[json.loads(line) for line in path.read_text().splitlines()[:4]],
            evt(
                1,
                "task_started",
                turn_id="b",
                root_turn_id="bill",
                turn_attribution={"parent_turn_id": "a"},
            ),
            action(child, "b", "McpToolCall", "m", server=HIDDEN),
            record,
            record,
            evt(2, "task_complete", turn_id="b", duration_ms=1000),
        ]
        if scenario == "conflicting_receipt":
            rows[-2] = receipt(child, "b", "bill", dict(total, input_tokens=600))
        if scenario == "child_last_bill_missing":
            rows.insert(-1, spend(2, 40, 15, 8))
        if scenario in ("reply_to_parent", "start_parent"):
            kind = "interacted" if scenario == "reply_to_parent" else "started"
            rows.insert(
                -1, action(child, "b", "SubAgentActivity", "reply", kind=kind, agent_thread_id=ID)
            )
        if scenario == "child_interaction":
            repeated = receipt(child, "d", "bill", total)
            repeated["payload"]["thread_token_usage"] = {k: v * 2 for k, v in total.items()}
            rows.extend(
                [
                    evt(
                        11,
                        "task_started",
                        turn_id="d",
                        root_turn_id="bill",
                        turn_attribution={"parent_turn_id": "c"},
                    ),
                    repeated,
                    evt(12, "task_complete", turn_id="d"),
                ]
            )
        subpath.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf8")
    result = desktop_meter.measure(ID, 2 if scenario == "child_interaction" else 1, home=tmp_path)
    if scenario == "complete":
        from atr import adaptive
        from scripts.desktop_study import _attach_operations

        binding = desktop_meter.StudyBinding(tmp_path, ["sample"])
        bill = desktop_meter.measure(ID, 1, home=tmp_path, binding=binding)
        child_start = datetime.fromisoformat("2026-12-01T04:30:02Z").timestamp()
        with adaptive.connect(tmp_path / "control") as db:
            db.execute(
                "INSERT INTO runs(thread,turn,operation,outcome,started) VALUES (?,?,?,?,?)",
                (adaptive.key(child), "one", "delivery.costs", "computed", child_start),
            )
        row = {"meter": bill}
        rec = dict(
            id=ID,
            dir="outputs/case-123456ab",
            mode="auto",
            children=getattr(binding, "children", ()),
            binding=binding,
        )
        assert _attach_operations(tmp_path / "control", rec, row)
        assert [x["operation"] for x in row["local_operations"]] == ["delivery.costs"]
        assert row["local_operations"][0]["turn"] == 1
        assert row["delegated_operations"] == 1
        assert str(int(child_start)) not in json.dumps(row)
        assert child not in json.dumps(row)
    if scenario in ("complete", "reply_to_parent"):
        assert result["complete"], result
        assert result["noncached"] == 47 and result["turns"][0]["agent_noncached"] == 19
        assert result["commands"] == 2 and result["mcp"] == 1 and result["elapsed_ms"] == 4100
        assert result["atr_mcp"] == 0
        assert result["agents"] == 1
        assert result["agent_noncached"] == 19 and result["command_failures"] == 1
        assert result["turns"][0]["turn_trigger"] == "app_tool_create_thread"
        assert result["turns"][0]["user_messages"] == 1
        assert result["turns"][0]["hook_events"] == 0
    elif scenario == "child_interaction":
        assert result["complete"] and result["noncached"] == 94
        assert result["agent_noncached"] == 38 and result["agents"] == 2
        assert [t["agent_noncached"] for t in result["turns"]] == [19, 19]
    else:
        assert not result["complete"] and result["noncached"] is None
    assert HIDDEN not in str(result) and ID not in str(result) and child not in str(result)
