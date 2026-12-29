"""Idempotent user-client installation, preserving unrelated config and backups."""

from __future__ import annotations

import argparse
import copy
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import tomllib
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from atr.capability_contract import record, validate
from atr.errors import ATRError
from atr.models import Json, canonical

if TYPE_CHECKING:
    from atr.evolution import Evolution
    from atr.service import Runtime

RELEASE_MATRIX = "native/pure-atr-run/v1"


def write_file(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and path.read_text(encoding="utf-8-sig") == content:
        return
    if path.exists():
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
        shutil.copy2(path, path.with_name(path.name + ".atr-backup-" + stamp))
    temporary: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", newline="\n", dir=path.parent, delete=False
        ) as output:
            temporary = output.name
            output.write(content)
        os.replace(temporary, path)
    finally:
        if temporary and Path(temporary).exists():
            Path(temporary).unlink()


def _read(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8-sig")) if path.exists() else {}
    if not isinstance(value, dict):
        raise ValueError("client config must be an object")
    return value


def _hook(config: dict[str, Any], command: str) -> dict[str, Any]:
    entries = config.setdefault("hooks", {}).setdefault("UserPromptSubmit", [])
    # Only manage our exact module entry. Keep every unrelated handler/group.
    for group in entries:
        group["hooks"] = [
            h for h in group.get("hooks", []) if "-m atr.hook --home " not in h.get("command", "")
        ]
    entries[:] = [group for group in entries if group.get("hooks")]
    entries.append({"hooks": [{"type": "command", "command": command, "timeout": 3}]})
    return config


def _usage_hooks(config: dict[str, Any], home: Path, client: str) -> dict[str, Any]:
    if not (home / "probe.json").exists():
        return config
    if not _read(home / "probe.json").get("enabled", False):
        return config
    argv = [
        sys.executable,
        "-m",
        "atr.usage_probe",
        "--home",
        str(home),
        "--client",
        client,
        "hook",
    ]
    command = subprocess.list2cmdline(argv) if os.name == "nt" else __import__("shlex").join(argv)
    for event in ("Stop", "SessionEnd", "SubagentStop"):
        groups = config.setdefault("hooks", {}).setdefault(event, [])
        for group in groups:
            group["hooks"] = [
                hook
                for hook in group.get("hooks", [])
                if "-m atr.usage_probe --home " not in hook.get("command", "")
            ]
        groups[:] = [group for group in groups if group.get("hooks")]
        groups.append({"hooks": [{"type": "command", "command": command, "timeout": 5}]})
    return config


def _merge_codex(original: str, server: Json) -> str:
    """Edit owned launcher fields in place. Never replace a server's policy tables."""
    expected = tomllib.loads(original)
    servers = expected.setdefault("mcp_servers", {})
    if not isinstance(servers, dict):
        raise ValueError("invalid MCP server table")
    old = servers.get("atr", {})
    if not isinstance(old, dict) or "url" in old:
        raise ValueError("existing ATR server is not a managed local launcher")
    desk = "--desk" in server["args"]
    previous = old.get("args", [])
    extra: list[str] = []
    if "command" in old or "args" in old:
        if not isinstance(previous, list) or previous[:2] != ["-m", "atr.mcp_server"]:
            raise ValueError("cannot replace an unrecognized ATR command")
        i = 2
        while i < len(previous):
            flag = previous[i]
            if flag == "--desk":
                i += 1
                continue
            if i + 1 >= len(previous) or not isinstance(previous[i + 1], str):
                raise ValueError("invalid ATR launcher arguments")
            if desk and flag in ("--workspace", "--read", "--project-key"):
                extra.extend(previous[i : i + 2])
            elif flag not in ("--home", "--client", "--package"):
                raise ValueError("cannot preserve custom ATR launcher arguments")
            i += 2
    target = {**old, "command": server["command"], "args": [*server["args"], *extra]}
    if not {"startup_timeout_sec", "startup_timeout_ms"} & old.keys():
        target["startup_timeout_sec"] = 30
    daily_tools = ["atr_execute", "atr_inspect", "atr_discover"]
    if desk:
        target.setdefault("enabled_tools", daily_tools)
    elif "--desk" in previous and old.get("enabled_tools") == daily_tools:
        # A package exposes atr_run alone. Remove only the daily installer default.
        del target["enabled_tools"]
    servers["atr"] = target
    if old == target:
        return original

    header = re.search(r"(?m)^[ \t]*\[mcp_servers\.atr\][^\r\n]*", original)
    if not header:
        if old:
            raise ValueError("cannot safely edit this ATR table layout")
        head, body, rest = original.rstrip() + ("\n\n" if original.strip() else ""), "", ""
        head += "[mcp_servers.atr]\n"
    else:
        head = original[: header.end()] + "\n"
        body = original[header.end() :].removeprefix("\r").removeprefix("\n")
        boundary = re.search(r"(?m)^[ \t]*\[", body)
        end = boundary.start() if boundary else len(body)
        body, rest = body[:end], body[end:]

    # Parse the original binding before replacing it, including multiline args.
    for key in ("command", "args", "enabled_tools"):
        if key not in old or old[key] == target.get(key):
            continue
        match = re.search(rf"(?m)^[ \t]*{key}[ \t]*=", body)
        if not match:
            raise ValueError("cannot safely locate ATR launcher field")
        start = end = match.start()
        for line in body[start:].splitlines(keepends=True):
            end += len(line)
            try:
                binding = tomllib.loads(body[start:end])
            except tomllib.TOMLDecodeError:
                continue
            if binding == {key: old[key]}:
                break
        else:
            raise ValueError("cannot safely replace ATR launcher field")
        replacement = f"{key} = {json.dumps(target[key])}\n" if key in target else ""
        body = body[:start] + replacement + body[end:]
    additions = "".join(
        f"{key} = {json.dumps(value)}\n" for key, value in target.items() if key not in old
    )
    value = head + additions + body + rest
    if tomllib.loads(value) != expected:
        raise ValueError("cannot edit ATR TOML table while preserving other settings")
    return value


def _server(home: Path | str, client: str, package: str | None = None) -> Json:
    args = ["-m", "atr.mcp_server", "--home", str(home), "--client", client]
    if not package and client == "codex":
        args.append("--desk")
    return {"command": sys.executable, "args": [*args, "--package", package] if package else args}


def _codex_hook(hooks: Json, home: Path) -> Json:
    args = ["-m", "atr.hook", "--home", str(home.resolve()), "--client", "codex"]
    quote = subprocess.list2cmdline if os.name == "nt" else shlex.join
    command = quote([sys.executable, "-I", "-B", *args])
    legacy = quote([sys.executable, *args])
    groups = hooks.setdefault("hooks", {}).setdefault("UserPromptSubmit", [])
    current = [
        entry
        for group in groups
        for entry in group.get("hooks", [])
        if re.search(r"(?:^|\s)-m\s+atr\.hook(?:\s|$)", entry.get("command", ""))
        and not re.search(r"\s--client(?:\s+|=)claude(?:\s|$)", entry["command"])
    ]
    previous_command = current[0]["command"] if len(current) == 1 else None
    # Keep the position, timeout and disabled state of a matching reviewed definition.
    if not current:
        groups.append({"hooks": [{"type": "command", "command": command, "timeout": 3}]})
    elif len(current) != 1:
        raise ValueError("multiple ATR submit hooks, cannot choose which to update")
    elif current[0]["command"] not in (legacy, command):
        existing = current[0]
        parts = shlex.split(existing["command"], posix=os.name != "nt")
        if (
            existing.get("type") != "command"
            or len(parts) not in (7, 9)
            or not re.fullmatch(
                r"python(?:\d+(?:\.\d+)?)?(?:\.exe)?",
                Path(parts[0].strip('"')).name,
                re.I,
            )
            or parts[1:-6] not in ([], ["-I", "-B"])
            or parts[-6:-3] != ["-m", "atr.hook", "--home"]
            or parts[-2:] != ["--client", "codex"]
        ):
            raise ValueError("cannot replace a customized ATR submit hook")
        existing["command"] = command
    # Additional events are optional until the operator reviews them in Codex.
    # Never synthesize a trust record or replace a customized/disabled handler.
    for name in ("PostModelRequest", "Stop", "Interrupt", "SubagentStart"):
        handlers = hooks["hooks"].setdefault(name, [])
        existing_handlers = [
            h
            for group in handlers
            for h in group.get("hooks", [])
            if re.search(r"(?:^|\s)-m\s+atr\.hook(?:\s|$)", h.get("command", ""))
        ]
        if not existing_handlers:
            handlers.append({"hooks": [{"type": "command", "command": command, "timeout": 3}]})
        elif (
            len(existing_handlers) != 1
            or existing_handlers[0].get("type") != "command"
            or existing_handlers[0].get("command") not in (command, previous_command)
        ):
            raise ValueError("cannot replace a customized ATR lifecycle hook")
        else:
            existing_handlers[0]["command"] = command
    return hooks


def install_codex(home: Path, codex: Path) -> None:
    """Install the daily server and submit hook. Only Codex manages trust records."""
    config = codex / "config.toml"
    original = config.read_text(encoding="utf-8-sig") if config.exists() else ""
    path = codex / "hooks.json"
    prior = _read(path)
    hooks = _codex_hook(copy.deepcopy(prior), home)
    write_file(config, _merge_codex(original, _server(home.resolve(), "codex")))
    if hooks != prior:
        write_file(path, json.dumps(hooks, ensure_ascii=False, indent=2) + "\n")


def install_clients(home: Path, codex: Path, claude: Path, claude_config: Path) -> list[str]:
    home = home.resolve()
    command = (
        subprocess.list2cmdline([sys.executable, "-m", "atr.hook", "--home", str(home)])
        if os.name == "nt"
        else __import__("shlex").join([sys.executable, "-m", "atr.hook", "--home", str(home)])
    )
    config = codex / "config.toml"
    original = config.read_text(encoding="utf-8-sig") if config.exists() else ""
    value = _merge_codex(original, _server(home, "codex"))
    # Parse everything before making changes; malformed input cannot cause a partial config write.
    codex_hooks = _usage_hooks(_codex_hook(_read(codex / "hooks.json"), home), home, "codex")
    claude_hooks = _usage_hooks(
        _hook(_read(claude / "settings.json"), command + " --client claude"), home, "claude"
    )
    cc = _read(claude_config)
    cc.setdefault("mcpServers", {})["atr"] = _server(home, "claude")
    writes = {
        config: value,
        codex / "hooks.json": json.dumps(codex_hooks, ensure_ascii=False, indent=2) + "\n",
        claude / "settings.json": json.dumps(claude_hooks, ensure_ascii=False, indent=2) + "\n",
        claude_config: json.dumps(cc, ensure_ascii=False, indent=2) + "\n",
    }
    for path, content in writes.items():
        write_file(path, content)
    return [str(path) for path in writes]


def stage_release(evolution: Evolution, envelope: Json) -> Json:
    """Export fixed data-only fragments from a committed host transition."""
    payload = validate(9, "request", envelope)["payload"]
    runtime, context = evolution.runtime, evolution.context
    release = payload["release"]
    key = (context.root_task_id, payload["staging_ref"])
    with runtime.activity(), runtime.store.transaction() as db:
        runtime.control.authenticate(context)
        saved = db.execute(
            "SELECT request,result FROM staged_releases WHERE task=? AND staging=?", key
        ).fetchone()
        if saved:
            if saved["request"] != canonical(envelope):
                raise ATRError(
                    "staging_conflict", "staging identity is already bound to another release"
                )
            return validate(9, "result", json.loads(saved["result"]))
        bundle = uuid4().hex
        audit = f"package/{bundle}"
        status = "rejected"
        packages: Json = {"codex": None, "claude": None}
        try:
            runtime.control.authorize_tool(context, release["tool_id"], "review")
            approved = evolution.transition_receipt(payload["approval_ref"])
            if (
                approved["audit_ref"] != payload["approval_ref"]
                or approved["status"] != "applied"
                or approved["current"] != release
                or payload["capability_matrix_ref"] != RELEASE_MATRIX
            ):
                raise ATRError("staging_approval", "package needs a matching applied host approval")
            program, current = runtime.registry.program(release["tool_id"], release["version"])
            if not current["reviewed"] or current["state"] not in ("temporary", "persistent"):
                raise ATRError("staging_approval", "package release is unavailable")
            runtime._trusted_closure(program)
            runtime._replay_dependencies(program)
            if program.manifest.scope != "global":
                raise ATRError("staging_scope", "native package requires a global pure workflow")
        except ATRError:
            pass
        else:
            parent = runtime.home / "staged-releases"
            parent.mkdir(exist_ok=True)
            if parent.resolve() != parent:
                raise ATRError(
                    "staging_path", "staging directory must stay under the host control directory"
                )
            with tempfile.TemporaryDirectory(prefix="stage-", dir=parent) as work:
                temp = Path(work) / "bundle"
                for client in ("codex", "claude"):
                    entry = temp / client
                    entry.mkdir(parents=True)
                    manifest = {
                        "client": client,
                        "release": release,
                        "approval_ref": approved["audit_ref"],
                        "entrypoints": ["atr_run"],
                        "capability_matrix_ref": RELEASE_MATRIX,
                        "permission": "pure_inline",
                        "package": audit,
                    }
                    launcher = _server("@ATR_HOME@", client, audit)
                    launcher["command"] = "@ATR_PYTHON@"
                    skill = (
                        "---\nname: atr-release\ndescription: Run the operator-approved ATR workflow.\n---\n\n"
                        f'Call `atr_run` with tool_id="{release["tool_id"]}", version="{release["version"]}", '
                        "inline inputs, and a stable business_key. Reuse that key when retrying.\n"
                    )
                    (entry / "manifest.json").write_text(
                        canonical(manifest) + "\n", encoding="utf-8"
                    )
                    (entry / "mcp.json").write_text(canonical(launcher) + "\n", encoding="utf-8")
                    (entry / "SKILL.md").write_text(skill, encoding="utf-8")
                    packages[client] = f"{audit}/{client}"
                temp.rename(parent / bundle)
            status = "staged"
        result = record(
            9,
            "result",
            {
                "status": status,
                "release": release,
                "packages": packages,
                "leakage_review_ref": "host/fixed-data-only-fragments/v1"
                if status == "staged"
                else None,
                "installed": False,
                "audit_ref": audit,
            },
        )
        db.execute(
            "INSERT INTO staged_releases VALUES (?,?,?,?,?)",
            (*key, audit, canonical(envelope), canonical(result)),
        )
    return result


def staged_release(runtime: Runtime, audit: str) -> Json:
    saved = runtime.store.one("SELECT result FROM staged_releases WHERE audit=?", (audit,))
    if not saved:
        raise ATRError("package_approval", "host-staged package is unavailable")
    result = validate(9, "result", json.loads(saved["result"]))["payload"]
    if result["status"] != "staged":
        raise ATRError("package_approval", "host-staged package is unavailable")
    return result


def preview_staged_configs(
    runtime: Runtime, audit: str, codex: str, claude: Json
) -> tuple[str, Json]:
    staged_release(runtime, audit)
    if runtime.store.one("SELECT 1 FROM rollout_revoked_packages WHERE package=?", (audit,)):
        raise ATRError(
            "package_revoked", "the host revoked this package after a protected regression"
        )
    copied = copy.deepcopy(claude)
    copied.setdefault("mcpServers", {})["atr"] = _server(runtime.home, "claude", audit)
    return _merge_codex(codex, _server(runtime.home, "codex", audit)), copied


def default_native_home() -> Path:
    return (
        Path(os.environ.get("LOCALAPPDATA", str(Path.home() / ".local/share"))) / "atr" / "native"
    )


def main() -> int:
    from atr.native import NativeSession, register

    parser = argparse.ArgumentParser(
        description="Operator-only ATR native setup; no Docker image needed"
    )
    parser.add_argument("--home", type=Path, default=default_native_home())
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("install-clients")
    sub.add_parser("install-codex")
    sub.add_parser("enable-desktop", help="Add local, scoped ATR workflows to Codex AGENTS.md")
    sub.add_parser("disable-desktop", help="Remove just the desktop workflow instructions")
    sub.add_parser("init")
    sub.add_parser(
        "adaptive-status",
        help="Show local routing and feedback counts without messages or file names",
    )
    approve = sub.add_parser(
        "register", help="Trust operator-reviewed pure Python code, cases and call rule"
    )
    approve.add_argument("entry", type=Path)
    args = parser.parse_args()
    if args.command == "adaptive-status":
        from atr.adaptive import status

        print(json.dumps(status(args.home.resolve()), ensure_ascii=False))
        return 0
    if args.command in {"enable-desktop", "disable-desktop"}:
        from atr.desktop_workflows import configure

        enabled = args.command == "enable-desktop"
        try:
            changed = configure(Path(os.getenv("CODEX_HOME", str(Path.home() / ".codex"))), enabled)
        except (OSError, ValueError) as exc:
            parser.error(str(exc))
        print(json.dumps(dict(enabled=enabled, changed=changed)))
        return 0
    if args.command == "register":
        register(args.home, json.loads(args.entry.read_text(encoding="utf-8-sig")))
    with NativeSession(args.home):
        pass
    result: dict[str, Any] = {"home": str(args.home), "ready": True}
    if args.command == "install-codex":
        install_codex(args.home, Path(os.getenv("CODEX_HOME", str(Path.home() / ".codex"))))
        result["activation"] = (
            "Review any new hook in Codex /hooks or Settings > Hooks and reload MCP."
        )
    if args.command == "install-clients":
        result["configured"] = install_clients(
            args.home, Path.home() / ".codex", Path.home() / ".claude", Path.home() / ".claude.json"
        )
        result["activation"] = (
            "Restart/reload MCP in both clients. Review the new Codex hook with /hooks."
        )
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
