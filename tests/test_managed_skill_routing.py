from pathlib import Path
from typing import Any

import pytest

from atr.model_providers import ModelReply, Provider
from atr.models import Cost, canonical
from atr.native import NativeSession


@pytest.mark.parametrize(("confidence", "free_enabled", "credential", "expected", "roles"), [
    (0.95, True, True, "design.slide", ["jev"]),
    (0.95, True, False, "design.slide", ["jev"]),
    (0.4, True, True, "research.figure", ["jev", "route-free"]),
    (0.4, True, False, None, ["jev"]),
    (0.4, False, False, None, ["jev"]),
])
def test_skill_routing_uses_at_most_one_public_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, confidence: float,
    free_enabled: bool, credential: bool, expected: str | None, roles: list[str],
) -> None:
    home = tmp_path / "control"
    home.mkdir()
    common = {
        "version": "v1", "source": "PRIVATE workspace info", "source_version": "v1",
        "projects": ["*"], "hosts": ["codex"], "deliverable": "report",
        "triggers": ["report"], "body": "PRIVATE SKILL BODY",
    }
    (home / "skills.json").write_text(canonical({
        "skills": [
            {**common, "id": "design.slide", "category": "design", "public_description": "Design slides"},
            {**common, "id": "research.figure", "category": "research", "public_description": "Redraw data"},
        ],
        "approved": {"design.slide": "v1", "research.figure": "v1"},
    }), encoding="utf-8")
    config = {
        "jev": {"endpoint": "http://127.0.0.1:5420/route", "model": "fake-jev", "max_cost_usd": 0},
        "max_task_cost": 0, "max_total_cost": 0,
    }
    if free_enabled:
        config["free_skill_route"] = True
    if credential:
        monkeypatch.setenv("KILO_API_KEY", "test-only")
    else:
        monkeypatch.delenv("KILO_API_KEY", raising=False)
    (home / "models.json").write_text(canonical(config), encoding="utf-8")
    calls = []

    def call(self: Provider, state: dict[str, Any], **kwargs: Any) -> ModelReply:
        assert kwargs["timeout"] > 0
        calls.append((self.role, state))
        if self.role == "jev":
            output = {"choice": "c1", "confidence": confidence}
        else:
            output = {"choice": "c2"}
        return ModelReply(output, Cost(category="router_llm", amount=0))

    monkeypatch.setattr(Provider, "call", call)
    with NativeSession(home, client="codex") as session:
        route = session.route_skill
        result = route("report PRIVATE project 甲", "job-1", deliverable="report", input_kinds=[])
        assert result["selected"] == expected
        assert calls[0][1]["query"] == "report PRIVATE project 甲"
        assert result["reason"]
        if not expected:
            assert result["question"]
        assert [role for role, _ in calls] == roles
        assert route("report PRIVATE project 甲", "job-1", deliverable="report", input_kinds=[]) == result
        assert len(calls) == len(roles)
        if credential and confidence < 0.8:
            sent = canonical(calls[-1][1])
            assert "PRIVATE" not in sent and "甲" not in sent and "research.figure" not in sent
            assert "Redraw data" in sent
