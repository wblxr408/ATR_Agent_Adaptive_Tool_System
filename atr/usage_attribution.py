"""Recognize observed tool invocations without retaining command lines or model text."""

from __future__ import annotations

import re
import shlex
from typing import Any

Row = dict[str, Any]
_ATR_TOOLS = {
    "atr_skills",
    "atr_run",
    "atr_search",
    "atr_assist",
    "atr_execute",
    "atr_inspect",
    "atr_discover",
}
ATR_NAMES = {prefix + tool for prefix in ("", "mcp__atr__", "mcp__atr.") for tool in _ATR_TOOLS}


def is_atr_mcp(item: Row) -> bool:
    name = item.get("tool", item.get("name"))
    server = item.get("server")
    namespace = item.get("namespace")
    if server not in (None, "atr") or namespace not in (None, "", "mcp__atr"):
        return False
    return isinstance(name, str) and name in ATR_NAMES


def _is_workbench(argv: list[str]) -> bool:
    """Recognize a direct Python CLI command, ignoring examples in arguments."""
    args = [v.strip("\"'") for v in argv]
    if args[:1] == ["&"]:
        args.pop(0)
    if not args:
        return False
    executable = args.pop(0).replace("\\", "/").split("/")[-1].lower()
    if not re.fullmatch(r"(?:python[\d.]*|py)(?:\.exe)?|\$\w+", executable):
        return False
    while args and re.fullmatch(r"-(?:[0-9.]+|[BuIO]+)", args[0]):
        args.pop(0)
    return args[:2] == ["-m", "atr.workbench"] or (
        bool(args) and args[0].replace("\\", "/").lower().endswith("atr/workbench.py")
    )


def count_workbench(row: Row, item: Row, failed: bool) -> None:
    """Inspect only CommandExecution argv, never tool code, stdout or messages.

    The shell exposes a single final exit status. Earlier commands and pipeline
    stages are attempts of unknown outcome. This does not trace process trees.
    """
    command = item.get("command")
    if isinstance(command, list):
        if not command or not all(isinstance(v, str) for v in command):
            return
        exe = command[0].replace("\\", "/").split("/")[-1].lower().removesuffix(".exe")
        if exe in ("powershell", "pwsh", "sh", "bash", "cmd"):
            if not any(v.lower() in ("-command", "-c", "-lc", "/c") for v in command[1:-1]):
                return
            command = command[-1]
    if isinstance(command, str):
        if "workbench" not in command.lower():
            return
        lexer = shlex.shlex(command, posix=False, punctuation_chars=";&|\n")
        lexer.whitespace = " \t\r"
        lexer.wordchars += "$:.\\"
        try:
            tokens = list(lexer)
        except ValueError:
            return
        segments: list[list[str]] = [[]]
        for token in tokens:
            if re.fullmatch(r"[;\n|]+&?|&&", token):
                segments.append([])
            else:
                segments[-1].append(token)
        segments = [s for s in segments if s]
    elif isinstance(command, list):
        segments = [command]
    else:
        return
    for i, segment in enumerate(segments):
        if not _is_workbench(segment):
            continue
        # argparse exits before the workbench starts a calculation. Keep this
        # in the command count and bill, but it cannot have an execution receipt.
        if "workbench_help" in row and any(x in ("--help", "-h") for x in segment):
            row["workbench_help"] += 1
            continue
        row["workbench_calls"] += 1
        if i != len(segments) - 1 or item.get("status") not in ("completed", "failed"):
            row["workbench_unknown"] += 1
        elif failed:
            row["workbench_failures"] += 1
