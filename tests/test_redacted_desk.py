"""A table grant must preserve the same confidentiality on scalar and raw paths."""

import csv

import pytest

from atr.desk import Desk
from atr.errors import ATRError


@pytest.fixture(params=[("csv", ",", "password"), ("tsv", "\t", "access_token")])
def table(tmp_path, request):
    ext, delimiter, field = request.param
    root = tmp_path / "work"
    root.mkdir()
    name = f"data.{ext}"
    with (root / name).open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, delimiter=delimiter)
        writer.writerow(["team", field])
        writer.writerows([["ERROR", "not-for-model-A"], ["beta", "not-for-model-B"]])
    return Desk(tmp_path / "store", root, read_paths=[name], task_id="bounded"), field


@pytest.mark.parametrize("operation", ["page", "context", "cell", "log"])
def test_sensitive_cells_confidential_on_all_access_paths(table, operation):
    desk, field = table
    calls = {
        "page": lambda: desk.inspect("source_1", offset=1, limit=2),
        "context": lambda: desk.execute(
            "context.retrieve",
            {"paths": ["source_1"], "start_line": 2, "end_line": 3},
            business_key="raw",
        ),
        "cell": lambda: desk.execute(
            "workflow",
            {"input": "source_1", "steps": [{"op": "cell", "column": field, "row": 0}]},
            business_key="cell",
        ),
        "log": lambda: desk.execute("log.analyze", {"paths": ["source_1"]}, business_key="log"),
    }
    try:
        result = calls[operation]()
    except ATRError as error:
        assert error.code in {"permission_denied", "sensitive_data", "sensitive_input"}
        return
    assert "not-for-model" not in str(result)
    if result["status"] == "failed":
        assert not ({"rows", "output", "value"} & set(result))
    elif operation == "cell":
        assert result["value"] == "[REDACTED]"
    if result.get("result_ref"):
        page = desk.inspect(result["result_ref"])
        assert "not-for-model" not in str(page)


def test_ordinary_column_and_exact_id_still_available(table):
    desk, _ = table
    row = desk.execute(
        "workflow",
        {"input": "source_1", "steps": [{"op": "cell", "row": 1, "column": "team"}]},
        business_key="plain",
    )
    assert row["value"] == "beta"
    assert "not-for-model" not in str(row)


def test_field_slices_do_not_lose_sensitive_column_context(table):
    desk, field = table
    source = desk.execute(
        "workflow",
        {"input": "source_1", "steps": [{"op": "select", "fields": [field]}]},
        business_key="slice",
    )
    assert "not-for-model" not in str(source)
    if source["status"] == "succeeded":
        try:
            result = desk.inspect(source["result_ref"], field=field, char_offset=0, chars=80)
        except ATRError as exc:
            assert exc.code in {"permission_denied", "sensitive_data", "sensitive_input"}
        else:
            assert "not-for-model" not in str(result)
