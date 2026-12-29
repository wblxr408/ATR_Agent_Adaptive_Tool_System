"""Fast host-only interruption of one previously bound Codex turn, never a whole session."""

from __future__ import annotations

import hashlib
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any


def interrupt(home: Path, event: dict[str, Any]) -> int:
    """Signal the runtime's durable Cancellation event. Children poll their ancestors."""
    try:
        thread, turn = event["session_id"], event["turn_id"]
        cwd = Path.cwd()
        if (
            event.get("hook_event_name") != "Interrupt"
            or Path(event["cwd"]) != cwd
            or not all(isinstance(x, str) and 0 < len(x) <= 128 for x in (thread, turn))
            or not home.is_absolute()
            or home.resolve() != home
            or home.is_relative_to(cwd)
        ):
            return 0
        path = home / "registry.sqlite3"
        if path.is_symlink() or not path.is_file() or path.stat().st_nlink != 1:
            return 0
        ids = tuple(
            hashlib.sha256(x.encode()).hexdigest()
            for x in (os.path.normcase(str(cwd.resolve())), thread, turn)
        )
        with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=0.5)) as db, db:
            count = db.execute(
                """UPDATE desk_requests SET interrupted=1
                   WHERE project=? AND thread=? AND turn=? AND interrupted=0""",
                ids,
            ).rowcount
            if count:
                db.execute(
                    """UPDATE runs SET cancel_requested=1 WHERE finished IS NULL
                       AND operation IN (
                         SELECT a.id FROM operation_authority a
                         JOIN desk_operation_turns o ON o.task=a.task AND o.operation=a.business_key
                         JOIN desk_requests d ON d.task=o.task AND d.thread=o.thread AND d.turn=o.turn
                         WHERE d.project=? AND d.thread=? AND d.turn=? AND d.interrupted=1
                       )""",
                    ids,
                )
            return count
    except (KeyError, TypeError, OSError, sqlite3.Error, ValueError):
        return 0
