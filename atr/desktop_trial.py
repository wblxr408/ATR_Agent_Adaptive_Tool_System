"""Short-lived, operator-owned desktop comparison switches. No conversation data."""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any

TICKET = re.compile(r"(?<![\w./\\])outputs/(case-[a-f0-9]{8})(?![\w-])")


def active(home: Path, event: dict[str, Any]) -> tuple[Path, str] | None:
    if event.get("hook_event_name") != "UserPromptSubmit":
        return None
    prompt = event.get("prompt")
    if not isinstance(prompt, str):
        return None
    tags = set(TICKET.findall(prompt))
    if len(tags) != 1:
        return None
    root = home / "desktop-meter"
    path = root / (tags.pop() + ".json")
    try:
        if (
            root.is_symlink()
            or root.is_junction()
            or path.is_symlink()
            or path.stat().st_size > 2048
        ):
            return None
        settings = json.loads(path.read_text(encoding="utf8"))
        if (
            settings["mode"] in ("off", "auto")
            and settings["cwd"] == event.get("cwd")
            and Path(settings["cwd"]) == Path.cwd()
            and 0 < settings["until"] - time.time() <= 7200
        ):
            return path.with_suffix(".jsonl"), settings["mode"]
    except (OSError, KeyError, ValueError, TypeError, OverflowError):
        pass
    return None


def record(ticket: tuple[Path, str], response: dict[str, Any], started: float) -> None:
    log, mode = ticket
    extra = response.get("hookSpecificOutput", {}).get("additionalContext", "")
    data = dict(
        mode=mode,
        bytes=len(extra.encode()),
        ms=round((time.perf_counter() - started) * 1000),
        evidence=extra.startswith("ATR/"),
    )
    try:
        if log.is_symlink() or (
            log.exists() and (log.stat().st_nlink != 1 or log.stat().st_size > 8192)
        ):
            return
        with log.open("a", encoding="utf8") as f:
            f.write(json.dumps(data) + "\n")
    except OSError:
        pass
