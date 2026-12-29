"""Consumer-level handoff never substitutes a fabricated tool or raw source."""

from pathlib import Path

import pytest

from atr.desk import Desk


def test_evidence_boundary(tmp_path: Path):
    work = tmp_path / "work"
    work.mkdir()
    (work / "scores.csv").write_text("id,group,score\nPRIVATE-EXAMPLE,A,14\nA2,A,13\n")
    host = Desk(tmp_path / "control", work, task_id="one", read_paths=["scores.csv"])
    question = "按 group 分组汇总 score"
    result = host.ask(question, business_key="stats")
    assert result["rows"] == [{"group": "A", "sum:score": "27"}]
    context = getattr(host, "presentation", lambda *_: None)(question, result)
    assert context and context["request"] == question
    assert context["evidence"] == {"rows": [{"group": "A", "sum:score": "27"}]}
    for failed in [dict(result, truncated=True), {"status": "failed"}]:
        with pytest.raises(ValueError):
            host.presentation(question, failed)


def test_clean_count_preserves_exclusions(tmp_path: Path):
    work = tmp_path / "job"
    work.mkdir()
    (work / "input.csv").write_text("id,v\n001,3\n002,\n003,5\n")
    desk = Desk(tmp_path / "vault", work, task_id="stats", read_paths=["input.csv"])
    result = desk.execute(
        "workflow",
        {"input": "source_1", "steps": [{"op": "drop_invalid", "fields": ["v"]}, {"op": "count"}]},
        business_key="clean",
    )
    assert result["value"] == 2 and result["excluded_rows"] == 1
    assert desk.presentation("有效行数", result)["evidence"] == {"value": 2, "excluded_rows": 1}


def test_unexpected_commands_in_presentation_invalidate_answer():
    from atr import codex_bridge

    events = [
        {"type": "item.completed", "item": {"type": "command_execution", "exit_code": 0}},
        {"type": "item.completed", "item": {"type": "agent_message", "text": "27"}},
        {
            "type": "turn.completed",
            "usage": {"input_tokens": 355, "cached_input_tokens": 13, "output_tokens": 10},
        },
    ]
    outcome = getattr(codex_bridge, "exec_result", lambda *a, **kw: {})(events, 0, presenting=True)
    assert outcome.get("status") == "failed" and outcome["unexpected"] == 1
    assert outcome["usage"]["input_tokens"] == 355
    assert codex_bridge.exec_result(events, 0, presenting=False)["status"] == "succeeded"
