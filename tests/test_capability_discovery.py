from __future__ import annotations

from pathlib import Path

import pytest

from atr.control.authority import ResourceScope
from atr.evolution_pilot import register
from atr.hook import hint
from atr.models import Intent
from atr.native import NativeSession
from atr.native_tools import builtins
from atr.service import Runtime


def test_explicit_operation_has_no_hook_and_runs_bound_version(tmp_path: Path) -> None:
    home = tmp_path / "control"
    with NativeSession(home) as session:
        prompt = (
            'Use native.csv@v1 with operation parse and CSV text "name,note\\nA,01\\n". '
            "Return JSON."
        )
        assert hint({"prompt": prompt}, home) == {}
        inputs = {"operation": "parse", "text": "name,note\nA,01\n"}
        result = session.run("native.csv", inputs, "direct-01", version="v1")
        assert result["output"]["value"] == [{"name": "A", "note": "01"}]
        rejected = session.run("native.csv", inputs, "direct-02", version="v2")
        assert rejected["error"] == "native_version_not_approved"
        assert len(session.runtime.store.rows(
            "SELECT id FROM runs WHERE review_run=0 AND tool_id='native.csv'"
        )) == 1


def test_conceptual_csv_prompt_does_not_hint_or_execute(tmp_path: Path) -> None:
    home = tmp_path / "control"
    with NativeSession(home) as session:
        assert hint({"prompt": "什么是 CSV？它和 JSON 有什么区别？"}, home) == {}
        assert len(session.runtime.store.rows("SELECT id FROM runs WHERE review_run=0")) == 0


def test_discovery_filters_contract_before_limiting_and_never_executes(tmp_path: Path) -> None:
    home = tmp_path / "control"
    with NativeSession(home) as session:
        outside = tmp_path / "outside"
        outside.mkdir()
        with Runtime(home=home, workspace=outside, project_key="other-project",
                     sandbox=session.sandbox, environment=session.sandbox.fingerprint()) as other:
            program, cases, rule = next(entry for entry in builtins()
                                        if entry[0].manifest.id == "native.csv")
            program.manifest.id = "other.csv"
            program.manifest.project_key = "other-project"
            program.manifest.scope = "project"
            context = other.control.issue_task(scope=ResourceScope(
                tool_actions={"other.csv": ["create", "review"]},
            ))
            register(other, context, program, cases)
            inputs = {"operation": "parse", "text": "a\n1\n"}
            assert any(hit["id"] == "other.csv"
                       for hit in other.registry.search("CSV JSON", inputs=inputs))
        session.rules["other.csv"] = ("v1", rule)
        assert session.search("CSV JSON", output_schema={"type": "array"}) == []
        result = session.search("CSV JSON", inputs=inputs)
        assert [(t["tool_id"], t["version"]) for t in result] == [("native.csv", "v1")]
        assert len(session.runtime.store.rows("SELECT id FROM runs WHERE review_run=0")) == 0


def test_runtime_skips_fuzzy_lookup_for_compatible_explicit_tool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with NativeSession(tmp_path / "control") as session:
        registry = session.runtime.registry
        original_search = registry.search
        searches = []

        def observe(query: str, **filters):
            searches.append(query)
            return original_search(query, **filters)

        monkeypatch.setattr(registry, "search", observe)
        result = session.runtime.route(Intent(
            root_task_id=session.context.root_task_id, summary="parse these rows",
            tool_id="native.csv", inputs={"operation": "parse", "text": "id\n01\n"},
            side_effect="pure",
        ), context=session.context)
        assert result.selected == "native.csv" and result.model_calls == 0
        assert searches == []


def test_known_tool_with_incompatible_contract_falls_back_without_fuzzy_search(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with NativeSession(tmp_path / "control") as session:
        original_search = session.runtime.registry.search
        searches = []

        def observe(query: str, **filters):
            searches.append(query)
            return original_search(query, **filters)

        monkeypatch.setattr(session.runtime.registry, "search", observe)
        route = session.runtime.route(Intent(
            root_task_id=session.context.root_task_id, summary="parse inline CSV",
            tool_id="native.csv", inputs={"operation": "parse", "text": "id\n01\n"},
            output_schema={"type": "array"}, side_effect="pure",
        ), context=session.context)
        assert route.decision == "DIRECT" and route.selected is None
        assert searches == []
