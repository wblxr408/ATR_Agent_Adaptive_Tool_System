from pathlib import Path

import pytest

from atr.errors import ATRError
from atr.models import Intent, canonical
from atr.native import NativeSession
from atr.native_tools import builtins
from atr.storage import digest


def test_production_route_does_not_offer_maintenance_candidate(tmp_path: Path) -> None:
    with NativeSession(tmp_path / "control") as session:
        rt = session.runtime
        program, _, _ = builtins()[0]
        candidate = program.model_copy(deep=True)
        candidate.manifest.id = "candidate.scorecard"
        candidate.manifest.input_schema = {"type": "object"}
        candidate.manifest.aliases = ["scorecard"]
        candidate_id = rt.registry.capture(candidate, session.context.root_task_id, "proposal")
        assert candidate_id is not None
        assert any(row["id"] == candidate_id for row in rt.registry.search("scorecard"))
        selected = rt.route(Intent(root_task_id=session.context.root_task_id,
                                   summary="scorecard"), context=session.context)
        assert selected.selected is None


def test_native_catalog_preserves_approved_skill_version_and_limits_loading(tmp_path: Path) -> None:
    home = tmp_path / "control"
    home.mkdir()
    basic = {
        "id": "research.figure", "version": "v1", "source": "personal",
        "source_version": "2026-11-24", "category": "research",
        "projects": ["paper"], "hosts": ["codex"], "deliverable": "figure",
        "triggers": ["重绘"], "exclusions": ["只解释"],
        "requires": ["source-data"], "bindings": {"native.csv-json": "v1"},
        "body": "Use the original data.",
        "references": {"axes.md": "Preserve units."},
    }
    (home / "skills.json").write_text(canonical({
        "skills": [basic, {**basic, "version": "v2", "body": "unapproved changes"}],
        "approved": {"research.figure": "v1"},
    }), encoding="utf-8")
    with NativeSession(home, client="codex") as session:
        options = dict(deliverable="figure", input_kinds=["source-data"])
        assert session.discover_skills("重绘", **options) == []
    with NativeSession(home, client="codex", project_key="paper") as session:
        discover = session.discover_skills
        hits = discover("用源数据重绘", **options)
        assert [(hit["id"], hit["version"]) for hit in hits] == [("research.figure", "v1")]
        explicit = session.route_skill("research.figure@v1", "pin", deliverable="", input_kinds=["source-data"])
        assert explicit["selected"] == "research.figure" and explicit["version"] == "v1"
        assert session.route_skill("research.figure@v2", "draft", **options)["selected"] is None
        assert "body" not in hits[0] and "references" not in hits[0]
        assert session.load_skill("research.figure", "v1", **options)["body"] == "Use the original data."
        assert session.load_skill("research.figure", "v1", reference="axes.md", **options)["content"] == "Preserve units."
        assert session.load_skill("research.figure", "v2", **options) is None
        assert discover("只解释，别重绘", **options) == []
        session.rules.pop("native.csv-json")
        assert discover("重绘", **options) == []


def test_skill_discovery_does_not_read_bodies_and_selected_content_cannot_drift(tmp_path: Path) -> None:
    home = tmp_path / "control"
    home.mkdir()
    skill = {
        "id": "research.figure", "version": "v1", "source": "personal", "source_version": "v1",
        "category": "research", "projects": ["paper"], "hosts": ["codex"],
        "deliverable": "figure", "triggers": ["重绘"],
        "body": {"path": "figure.md", "sha256": digest("Use raw data.")},
        "references": {"axes.md": {"path": "axes.md", "sha256": digest("Keep units.")}},
    }
    (home / "skills.json").write_text(canonical({
        "skills": [skill], "approved": {"research.figure": "v1"},
    }), encoding="utf-8")
    with NativeSession(home, client="codex", project_key="paper") as session:
        options = dict(deliverable="figure", input_kinds=[])
        assert session.discover_skills("重绘", **options)[0]["id"] == "research.figure"
        (home / "figure.md").write_text("Use raw data.", encoding="utf-8")
        assert session.load_skill("research.figure", "v1", **options)["body"] == "Use raw data."
        (home / "figure.md").write_text("Changed instructions.", encoding="utf-8")
        with pytest.raises(ATRError, match="fixed skill version"):
            session.load_skill("research.figure", "v1", **options)
        (home / "axes.md").write_text("Keep units.", encoding="utf-8")
        assert session.load_skill("research.figure", "v1", reference="axes.md", **options)["content"] == "Keep units."
