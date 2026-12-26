import json
import shutil
from pathlib import Path

from atr.native import NativeSession


def test_cross_category_source_preserves_rows_and_one_pure_atr_run(tmp_path: Path) -> None:
    with NativeSession(tmp_path / "home") as session:
        action = session.prepare_figure_source
        csv = 'label,score\n"组,一",01\n组二,2.5\n'
        tested = action(csv, "paper:prepare")
        assert tested.get("rows") == [{"label": "组,一", "score": "01"}, {"label": "组二", "score": "2.5"}]
        assert tested["version"] == "v1"
        assert action(csv, "paper:prepare")["run_id"] == tested["run_id"]
        assert action("label,score\nx,3\n", "paper:prepare")["error"] == "operation_conflict"


def test_pi_loads_only_the_approved_stage_skill_and_skips_near_neighbors(tmp_path: Path) -> None:
    home = tmp_path / "control"
    home.mkdir()
    operator = Path(__file__).resolve().parents[1] / "examples" / "managed-skills.operator.json"
    shutil.copytree(operator.parent / "managed-skill-bodies", home / "managed-skill-bodies")
    manifest = json.loads(operator.read_text(encoding="utf-8"))
    target = home / "skills.json"
    target.write_text(json.dumps(manifest), encoding="utf-8")
    with NativeSession(home, client="pi", project_key="atr-pilot") as session:
        figure = session.workflow_skill("figure", "v1")
        assert figure and figure["id"] == "research.redraw-figure"
        deck = session.workflow_skill("presentation", "v1")
        assert deck and deck["id"] == "design.defense-slides"
        for query in ("只排版，不重绘论文图", "只解释这幅图，不重绘论文图"):
            selection = session.route_skill(query, query, deliverable="figure", input_kinds=["csv"])
            assert selection["decision"] == "DIRECT"
        missing = session.route_skill("重绘论文图", "missing-source", deliverable="figure", input_kinds=[])
        assert missing["decision"] == "DEFER" and "csv" in missing["question"]
        assert missing["model_calls"] == 0
        del manifest["approved"]["design.defense-slides"]
        target.write_text(json.dumps(manifest), encoding="utf-8")
        assert session.workflow_skill("presentation", "v1") is None
