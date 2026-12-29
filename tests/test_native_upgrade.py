"""Upgrade existing operator policy through the same files a Codex client loads."""

import asyncio
import json
import sys
import tomllib
from pathlib import Path

import pytest

from atr.client_install import _merge_codex, _server, install_codex


def test_reinstall_updates_launcher_without_enabling_or_broadening_policy(tmp_path: Path) -> None:
    config = tmp_path / "config.toml"
    config.write_text(
        """model = "workspace-model"
[mcp_servers.atr]
command = "old-python"
args = [
    "-m", "atr.mcp_server", "--home", "old", "--client", "codex", "--desk"
]
enabled = false
enabled_tools = ["atr_inspect", "atr_discover"]
disabled_tools = ["atr_discover"]
startup_timeout_sec = 91
tool_timeout_sec = 120
env_vars = ["USERPROFILE"]
[mcp_servers.atr.env]
ATR_NATIVE_MODE = "off"
[mcp_servers.atr.tools.atr_inspect]
approval_mode = "prompt"
[mcp_servers.other]
command = "unchanged"
""",
        encoding="utf-8",
    )
    original = tomllib.loads(config.read_text(encoding="utf-8"))
    home = tmp_path / "new folder"
    install_codex(home, tmp_path)
    installed = config.read_text(encoding="utf-8")
    loaded = tomllib.loads(installed)
    server = loaded["mcp_servers"]["atr"]
    assert server.get("enabled", True) is False
    assert server["startup_timeout_sec"] == 91
    assert server["env"]["ATR_NATIVE_MODE"] == "off"
    assert set(server["enabled_tools"]) - set(server["disabled_tools"]) == {"atr_inspect"}
    assert server["command"] == sys.executable
    assert server["args"] == [
        "-m",
        "atr.mcp_server",
        "--home",
        str(home.resolve()),
        "--client",
        "codex",
        "--desk",
    ]
    original["mcp_servers"]["atr"].update(command=server["command"], args=server["args"])
    assert loaded == original
    install_codex(home, tmp_path)
    assert config.read_text(encoding="utf-8") == installed


def test_disabled_tools_and_millisecond_timeout_apply_at_first_install(tmp_path: Path) -> None:
    config = tmp_path / "config.toml"
    config.write_text(
        "[mcp_servers.atr]\nenabled=false\nenabled_tools=[]\nstartup_timeout_ms=8500\n"
    )
    install_codex(tmp_path / "control", tmp_path)
    server = tomllib.loads(config.read_text(encoding="utf-8"))["mcp_servers"]["atr"]
    assert not server["enabled_tools"]
    assert server["enabled"] is False
    assert server["startup_timeout_ms"] == 8500 and "startup_timeout_sec" not in server


@pytest.mark.parametrize(
    "entry",
    [
        'url = "https://example.invalid/mcp"',
        'command = "unrelated"\nargs = ["serve"]',
        'command = "python"\nargs = ["-m","atr.mcp_server","--home","old","--custom-flag"]',
    ],
)
def test_cannot_silently_replace_an_unmanaged_server(tmp_path: Path, entry: str) -> None:
    path = tmp_path / "config.toml"
    original = "[mcp_servers.atr]\n" + entry + "\n"
    path.write_text(original)
    with pytest.raises(ValueError):
        install_codex(tmp_path / "control", tmp_path)
    assert path.read_text() == original
    assert not (tmp_path / "hooks.json").exists()


def test_package_rollback_remains_inline_only_and_keeps_operator_policy(tmp_path: Path) -> None:
    daily = _merge_codex("[mcp_servers.atr]\nenabled=false\n", _server(tmp_path, "codex"))
    staged = _merge_codex(daily, _server(tmp_path, "codex", "package/v2"))
    rollback = _merge_codex(staged, _server(tmp_path, "codex", "package/v1"))
    server = tomllib.loads(rollback)["mcp_servers"]["atr"]
    assert server["args"][-2:] == ["--package", "package/v1"]
    assert "--desk" not in server["args"]
    assert "atr_run" in server.get("enabled_tools", ["atr_run"])
    assert server["enabled"] is False


def test_ambiguous_hooks_do_not_change_either_config(tmp_path: Path) -> None:
    home = tmp_path / "home"
    install_codex(home, tmp_path)
    path = tmp_path / "hooks.json"
    hooks = json.loads(path.read_text(encoding="utf-8"))
    groups = hooks["hooks"]["UserPromptSubmit"]
    groups.append(groups[0])
    path.write_text(json.dumps(hooks), encoding="utf-8")
    config = tmp_path / "config.toml"
    before = config.read_text(encoding="utf-8")
    with pytest.raises(ValueError):
        install_codex(tmp_path / "next", tmp_path)
    assert config.read_text(encoding="utf-8") == before
    assert json.loads(path.read_text(encoding="utf-8")) == hooks


def test_keep_scoped_desk_grants_when_updating_a_launcher(tmp_path: Path) -> None:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    workspace = tmp_path / "project"
    workspace.mkdir()
    (workspace / "inputs.csv").write_text("team,score\nred,7\nblue,1\nred,4\n")
    scope = [
        "--workspace",
        str(workspace),
        "--read",
        "inputs.csv",
        "--project-key",
        "workspace-one",
    ]
    args = ["-m", "atr.mcp_server", "--client", "codex", "--home", "old", "--desk", *scope]
    old = '[mcp_servers.atr]\ncommand="python"\nargs=' + json.dumps(args) + "\n"
    config = tmp_path / "config.toml"
    config.write_text(old, encoding="utf-8")
    install_codex(tmp_path / "control", tmp_path)
    new = config.read_text(encoding="utf-8")
    server = tomllib.loads(new)["mcp_servers"]["atr"]
    assert server["args"][-len(scope) :] == scope
    with pytest.raises(ValueError):
        _merge_codex(new, _server(tmp_path, "codex", "package/old"))

    async def aggregate() -> None:
        params = StdioServerParameters(command=server["command"], args=server["args"])
        async with stdio_client(params) as streams, ClientSession(*streams) as client:
            await client.initialize()
            result = await client.call_tool(
                "atr_execute",
                {"prompt": "按 team 分组汇总 score", "business_key": "preserved-grant"},
            )
            data = result.structured_content or {}
            assert data.get("result", data)["rows"] == [
                {"team": "blue", "sum:score": "1"},
                {"team": "red", "sum:score": "11"},
            ]

    asyncio.run(aggregate())


@pytest.mark.parametrize("wrapper", ["guard -- python", "echo"])
def test_custom_hook_wrapper_must_not_be_replaced(tmp_path: Path, wrapper: str) -> None:
    path = tmp_path / "hooks.json"
    custom = {
        "type": "command",
        "command": wrapper + " -m atr.hook --home old --client codex",
        "timeout": 19,
    }
    hooks = {"hooks": {"UserPromptSubmit": [{"hooks": [custom]}]}}
    path.write_text(json.dumps(hooks))
    with pytest.raises(ValueError):
        install_codex(tmp_path / "home", tmp_path)
    assert json.loads(path.read_text()) == hooks


def test_move_preserves_disabled_hook_and_unrelated_handlers(tmp_path: Path) -> None:
    install_codex(tmp_path / "previous home", tmp_path)
    path = tmp_path / "hooks.json"
    hooks = json.loads(path.read_text(encoding="utf-8"))
    handlers = hooks["hooks"]["UserPromptSubmit"][0]["hooks"]
    handlers[0].update(timeout=17, disabled=True)
    other = {"type": "command", "command": "python -m atr.hook --home other --client claude"}
    handlers.insert(0, other)
    path.write_text(json.dumps(hooks), encoding="utf-8")
    install_codex(tmp_path / "new home", tmp_path)
    active = json.loads(path.read_text(encoding="utf-8"))["hooks"]["UserPromptSubmit"]
    assert len(active) == 1
    untouched, moved = active[0]["hooks"]
    assert untouched == other
    assert moved["disabled"] is True and moved["timeout"] == 17
    assert "new home" in moved["command"] and "previous home" not in moved["command"]
