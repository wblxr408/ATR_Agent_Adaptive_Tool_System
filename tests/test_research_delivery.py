"""Independent local delivery scenarios for displayed values and authorized recovery."""

import csv
from pathlib import Path

import pytest

from atr.local_workflows import LocalWorkflows
from atr.research_delivery import deliver

pptx = pytest.importorskip("pptx")


def engine(root, **kwargs):
    options = {"task_id": "results", "read_paths": ["data.csv"]}
    options.update(kwargs)
    return LocalWorkflows(root / "vault", root / "project", **options)


def dataset(root, rows, headers=("cohort", "score")):
    directory = root / "project"
    directory.mkdir(exist_ok=True)
    with (directory / "data.csv").open("w", encoding="utf-8", newline="") as stream:
        table = csv.writer(stream)
        table.writerow(headers)
        table.writerows(rows)
    flow = engine(root)
    return flow, flow.bind("data.csv")["input_ref"]


def read_deck(delivery):
    deck = pptx.Presentation(delivery["pptx_path"])
    tables = []
    for slide in deck.slides:
        (table,) = [shape.table for shape in slide.shapes if shape.has_table]
        tables.append([[cell.text for cell in row.cells] for row in table.rows])
    assert delivery["slide_count"] == len(deck.slides)
    return tables


@pytest.mark.parametrize(
    "cohort,score",
    [
        ("控制组", "0.0130"),
        ("试验组", "-0.00000001"),
        ("replicate 002", "5.21e-6"),
        ("B", "0"),
        ("C", "NA"),
        ("Blank", ""),
        ("ΔT", "−23.4"),
        ("环境 A", "17.83 ± 0.24"),
        ("A, B", "12,345"),
        ("实验 003", "001"),
        ("组 α", "55%"),
        ("condition", "<0.005"),
    ],
)
def test_exact_cells_across_formats(tmp_path, cohort, score):
    flow, ref = dataset(tmp_path, [[cohort, score]])
    out = deliver(flow, ref, title="实验比较")
    assert out["status"] == "succeeded", out
    assert read_deck(out) == [[["cohort", "score"], [cohort, score]]]
    md = Path(out["markdown_path"]).read_text(encoding="utf-8")
    assert md.splitlines()[-1] == f"| {cohort} | {score.replace('<', '&lt;')} |"
    assert out["row_count"] == 1


@pytest.mark.parametrize("theme", ["blue", "green", "purple"])
def test_theme_reuses_manuscript_only(tmp_path, theme):
    flow, ref = dataset(tmp_path, [["北", "1.5"], ["南", "3.7"]])
    original = deliver(flow, ref, title="结果分析", theme="green" if theme == "blue" else "blue")
    changed = deliver(engine(tmp_path), ref, title="结果分析", theme=theme)
    assert changed["reused"] == ["markdown"]
    assert changed["markdown_path"] == original["markdown_path"]
    assert changed["pptx_path"] != original["pptx_path"]
    assert read_deck(changed) == read_deck(original)

    def color(out):
        (table,) = [
            s.table for s in pptx.Presentation(out["pptx_path"]).slides[0].shapes if s.has_table
        ]
        return str(table.cell(0, 0).fill.fore_color.rgb)

    assert color(original) != color(changed)


@pytest.mark.parametrize("length", [8, 9, 40, 200])
def test_complete_pagination(tmp_path, length):
    rows = [[str(idx), str(idx + 2000)] for idx in range(length)]
    flow, ref = dataset(tmp_path, rows)
    out = deliver(flow, ref, title="Series")
    tables = read_deck(out)
    assert [r for table in tables for r in table[1:]] == rows
    assert all(table[0] == ["cohort", "score"] for table in tables)
    assert (
        len(Path(out["markdown_path"]).read_text(encoding="utf-8").splitlines()[-length:]) == length
    )


@pytest.mark.parametrize("mode", ["cross-task", "denied", "revoked", "version", "source"])
def test_revalidate_before_cache_hit(tmp_path, mode):
    flow, ref = dataset(tmp_path, [["A", "38"]])
    original = deliver(flow, ref, title="Summary")
    assert original["status"] == "succeeded", original
    options = {
        "cross-task": dict(task_id="B"),
        "denied": dict(read_paths=[]),
        "revoked": dict(guard=lambda: False),
        "version": dict(auth_version="2"),
        "source": {},
    }[mode]
    if mode == "source":
        dataset(tmp_path, [["A", "903.0"]])
    outcome = deliver(engine(tmp_path, **options), ref, title="Summary")
    assert outcome["status"] == "failed"
    assert not ({"markdown_path", "pptx_path"} & set(outcome))


@pytest.mark.parametrize(
    "title,theme,rows,expected",
    [
        ("", "blue", [["x", "1"]], "invalid_title"),
        ("a\nb", "blue", [["x", "1"]], "invalid_title"),
        ("OK", "unknown", [["x", "1"]], "invalid_theme"),
        ("OK", "blue", [], "empty_table"),
        ("OK", "blue", [["x", "1"]] * 201, "table_too_large"),
        ("OK", "blue", [["x", "Z" * 1024]], "cell_too_large"),
    ],
)
def test_refuse_unrenderable_data(tmp_path, title, theme, rows, expected):
    flow, ref = dataset(tmp_path, rows)
    assert deliver(flow, ref, title=title, theme=theme) == {"status": "failed", "error": expected}


@pytest.mark.parametrize("artifact", ["markdown_path", "pptx_path"])
def test_refuse_user_modified_outputs(tmp_path, artifact):
    flow, ref = dataset(tmp_path, [["A", "42"]])
    original = deliver(flow, ref, title="Summary")
    path = Path(original[artifact])
    path.write_bytes(b"manually corrected result")
    rejected = deliver(flow, ref, title="Summary")
    assert rejected == {"status": "failed", "error": "output_changed"}
    assert path.read_bytes() == b"manually corrected result"


def test_aggregate_reuse_and_revision(tmp_path):
    def report(rows, key):
        flow, ref = dataset(tmp_path, rows)
        result = flow.execute(
            {
                "input": ref,
                "steps": [{"op": "aggregate", "group_by": ["cohort"], "metrics": ["sum:score"]}],
            },
            key,
        )
        return deliver(flow, result["result_ref"], title="分组比较"), result["result_ref"]

    first, ref = report([["A", "0.1"], ["A", "0.2"], ["B", "0.45"]], "first")
    assert read_deck(first) == [[["cohort", "sum:score"], ["A", "0.3"], ["B", "0.45"]]]
    md = Path(first["markdown_path"]).read_text(encoding="utf-8")
    assert "最小值为 0.3" in md and "最大值为 0.45" in md
    replay = deliver(engine(tmp_path), ref, title="分组比较")
    assert replay["reused"] == ["markdown", "pptx"]
    assert replay["pptx_path"] == first["pptx_path"]
    updated, _ = report([["B", "2.00"], ["A", "0.10"], ["B", "1.17"]], "second")
    assert updated["reused"] == []
    assert ["B", "3.17"] in read_deck(updated)[0]
    assert Path(first["markdown_path"]).read_text(encoding="utf-8") == md
    assert "最大值为 3.17" in Path(updated["markdown_path"]).read_text(encoding="utf-8")


@pytest.mark.parametrize("metric", ["avg:score", {"op": "avg", "field": "score", "as": "均分"}])
def test_research_cites_cleaning_and_measures_not_numeric_group_keys(tmp_path, metric):
    flow, ref = dataset(
        tmp_path, [["0", "1.2"], ["0", "NA"], ["20", "4.5"], ["20", "4.9"]], ("dose", "score")
    )
    result = flow.execute(
        {
            "input": ref,
            "steps": [
                {"op": "drop_invalid", "fields": ["dose"], "numeric": ["score"]},
                {"op": "aggregate", "group_by": ["dose"], "metrics": [metric]},
            ],
        },
        "dose-response",
    )
    assert result["excluded_rows"] == 1
    delivery = deliver(engine(tmp_path), result["result_ref"], title="剂量效果")
    name = metric if isinstance(metric, str) else "均分"
    assert read_deck(delivery) == [[["dose", name], ["0", "1.2"], ["20", "4.7"]]]
    md = Path(delivery["markdown_path"]).read_text(encoding="utf-8")
    slide = pptx.Presentation(delivery["pptx_path"]).slides[0]
    summary = md.splitlines()[2]
    assert summary in [s.text for s in slide.shapes if s.has_text_frame]
    assert name in summary and "最小值为 1.2" in summary and "最大值为 4.7" in summary
    assert "清洗排除 1 行" in summary


def test_single_count_reports_count_instead_of_a_range(tmp_path):
    flow, ref = dataset(tmp_path, [["A", "3"], ["B", "5"]])
    result = flow.execute({"input": ref, "steps": [{"op": "count"}]}, "count")
    delivery = deliver(flow, result["result_ref"], title="样本数")
    md = Path(delivery["markdown_path"]).read_text(encoding="utf-8")
    slide = pptx.Presentation(delivery["pptx_path"]).slides[0]
    summary = md.splitlines()[2]
    assert summary in [s.text for s in slide.shapes if s.has_text_frame]
    assert "count 为 2" in summary and "最大值" not in summary


def test_markdown_data_is_not_formatting(tmp_path):
    flow, ref = dataset(tmp_path, [["A|B", "<x>"], ["![plot](a)", "4"]])
    out = deliver(flow, ref, title="Safety")
    md = Path(out["markdown_path"]).read_text(encoding="utf-8")
    assert md.splitlines()[-2:] == [r"| A\|B | &lt;x&gt; |", r"| !\[plot\](a) | 4 |"]
    assert read_deck(out)[0][2] == ["![plot](a)", "4"]


def test_title_revisions_are_independent(tmp_path):
    flow, ref = dataset(tmp_path, [["A", "42"]])
    old = deliver(flow, ref, title="Original results")
    new = deliver(flow, ref, title="Updated results")
    assert new["reused"] == []
    for record, title in [(old, "Original results"), (new, "Updated results")]:
        assert (
            Path(record["markdown_path"]).read_text(encoding="utf-8").splitlines()[0]
            == "# " + title
        )
        first = pptx.Presentation(record["pptx_path"]).slides[0]
        assert title in [shape.text for shape in first.shapes if shape.has_text_frame]
