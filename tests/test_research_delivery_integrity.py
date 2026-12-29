import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from atr.local_workflows import LocalWorkflows
from atr.research_delivery import deliver

pptx = pytest.importorskip("pptx")


def session(root):
    return LocalWorkflows(
        root / "home", root / "workspace", task_id="journal", read_paths=["table.csv"]
    )


@pytest.fixture
def table(tmp_path):
    root = tmp_path / "workspace"
    root.mkdir()
    (root / "table.csv").write_text("cohort,mean\nA,1.50\nB,3.40\n")
    flow = session(tmp_path)
    return flow, flow.bind("table.csv")["input_ref"]


def test_concurrent_delivery_returns_same_materials(tmp_path, table):
    _, ref = table

    def publish(_):
        return deliver(session(tmp_path), ref, title="Measurements")

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, last = pool.map(publish, range(2))
    assert (
        first["pptx_path"] == last["pptx_path"] and first["markdown_path"] == last["markdown_path"]
    )
    assert sorted([first["reused"], last["reused"]]) == [[], ["markdown", "pptx"]]
    slide = pptx.Presentation(first["pptx_path"]).slides[0]
    (output,) = [s.table for s in slide.shapes if s.has_table]
    assert [output.cell(i, 1).text for i in [1, 2]] == ["1.50", "3.40"]


def test_tamper_with_same_length_and_timestamp_is_rejected(table):
    flow, ref = table
    first = deliver(flow, ref, title="Measurements")
    output = Path(first["pptx_path"])
    stamp = output.stat()
    with output.open("r+b") as handle:
        handle.write(b"bad!")
    os.utime(output, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    retry = deliver(flow, ref, title="Measurements")
    assert retry == {"status": "failed", "error": "output_changed"}


def test_prevent_exporting_credentials_as_research_data(tmp_path, table):
    flow, _ = table
    (tmp_path / "workspace" / "table.csv").write_text("cohort,password\nA,12345\n")
    ref = flow.bind("table.csv")["input_ref"]
    assert deliver(flow, ref, title="Results") == {"status": "failed", "error": "sensitive_data"}
