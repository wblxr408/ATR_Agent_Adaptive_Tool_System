import asyncio
import json
import sys
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


def test_tools_and_real_results(tmp_path: Path):
    root = tmp_path / "docs"
    root.mkdir()
    (root / "scores.csv").write_text("team,score\nA,1\nB,2\nA,3\n")
    (root / "private.csv").write_text("team,score\nA,99999\n")

    async def run():
        p = StdioServerParameters(
            command=sys.executable,
            args=[
                "-m",
                "atr.mcp_server",
                "--client",
                "codex",
                "--home",
                str(tmp_path / "control"),
                "--desk",
                "--workspace",
                str(root),
                "--read",
                "scores.csv",
            ],
        )
        async with stdio_client(p) as (a, b), ClientSession(a, b) as session:
            await session.initialize()

            async def call(name, **kwargs):
                out = await session.call_tool(name, kwargs)
                data = out.structured_content or {}
                return data.get("result", data)

            r = await call("atr_execute", prompt="按 team 分组汇总 score", business_key="one")
            assert r.get("rows") == [
                {"sum:score": "4", "team": "A"},
                {"sum:score": "2", "team": "B"},
            ], r
            s = await call("atr_inspect", ref=r["result_ref"], offset=1, limit=1)
            assert s["rows"] == r["rows"][1:]
            cell = await call("atr_inspect", ref=r["result_ref"], offset=1, field="team")
            assert cell.get("text") == "B", cell
            missing = await call("atr_inspect", ref=r["result_ref"], field="missing")
            assert missing.get("error") == "invalid_page", missing
            found = await call("atr_discover", query="去重")
            assert found["tools"][0]["tool_id"] == "native.text"
            assert "private.csv" not in json.dumps(found)
            denied = await call(
                "atr_execute", operation="context.retrieve", inputs={"paths": ["private.csv"]}
            )
            assert denied["status"] == "failed"
            inline = await call(
                "atr_execute",
                operation="native.text",
                inputs={"operation": "unique_lines", "text": "a\nb\na"},
                business_key="inline",
            )
            assert inline["status"] == "succeeded" and "value" in inline["receipt"]
            blocked = await call(
                "atr_execute",
                operation="workflow",
                inputs={
                    "input": "source_1",
                    "steps": [{"op": "export", "format": "csv", "path": "private.csv"}],
                },
            )
            assert blocked["status"] == "failed"
            assert (root / "private.csv").read_text() == "team,score\nA,99999\n"

    asyncio.run(run())


def test_install_updates_only_selected_codex(tmp_path):
    import tomllib

    from atr.client_install import install_clients

    codex = tmp_path / "codex"
    config = tmp_path / "claude.json"
    install_clients(tmp_path / "control", codex, tmp_path / "claude", config)
    server = tomllib.loads((codex / "config.toml").read_text())["mcp_servers"]["atr"]
    assert "--desk" in server["args"]
    assert server["enabled_tools"] == ["atr_execute", "atr_inspect", "atr_discover"]


def test_expired_pure_builtin_requalifies_but_operator_archive_stays_closed(tmp_path):
    from atr.control.authority import ResourceScope
    from atr.native import NativeSession

    home = tmp_path / "control"
    with NativeSession(home) as session:
        runtime = session.runtime
        # Recreate a long idle interval on the existing operator installation.
        with runtime.store.transaction() as db:
            db.execute(
                "UPDATE tools SET window_start=window_start-90*86400 WHERE id IN ('native.text','native.diff')"
            )
        approval = runtime.control.issue_task(
            scope=ResourceScope(tool_actions={"native.diff": ["archive"]})
        )
        runtime.tool_delete("native.diff", "v1", context=approval)

    with NativeSession(home) as session:
        actual = session.run(
            "native.text", {"operation": "unique_lines", "text": "乙\n甲\n乙\n"}, "after-idle"
        )
        assert actual.get("output", {}).get("value") == ["乙", "甲"], actual
        assert (
            session.run(
                "native.diff", {"operation": "lines", "left": "a", "right": "b"}, "user-archive"
            )["error"]
            == "native_not_approved"
        )
