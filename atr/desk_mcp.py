"""Small, read-only MCP surface. The client cannot change the host's file grants."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any
from uuid import uuid4

from atr.desk import Desk
from atr.errors import ATRError
from atr.models import Json, canonical
from atr.native import NativeSession
from atr.security.policy_guard import KillSwitch
from atr.security.projection import EnhancedRedactor


def install_desk(
    server: Any,
    session: NativeSession,
    workspace: Path | None,
    grants: list[str],
    run: Callable[..., Json],
) -> None:
    runtime = session.runtime
    task = session.context
    stop = KillSwitch(runtime.store)

    def guard() -> None:
        runtime.control.authenticate(task)
        stop.assert_active(root_task_id=task.root_task_id)

    desk = (
        Desk(session.home, workspace, task_id=task.root_task_id, read_paths=grants, guard=guard)
        if workspace
        else None
    )

    def serve(kind: str, action: Callable[[], Json]) -> Json:
        try:
            guard()
            runtime.control.consume_call(task)
            data = action()
            guard()
            result = EnhancedRedactor().data(
                {
                    k: v
                    for k, v in data.items()
                    if k
                    not in {"nodes", "roots", "inputs", "reused_steps", "candidate", "artifacts"}
                }
            )
            result["output_trust"] = "untrusted"
            if len(canonical(result).encode()) > 12288:
                if result.get("result_ref") and kind == "execute":
                    result = {
                        k: v
                        for k, v in result.items()
                        if k in {"result_ref", "run_id", "status", "total_rows", "output_trust"}
                    }
                    result["truncated"] = True
                else:
                    result = {"status": "failed", "error": "reduce_page_or_select_fields"}
            runtime.store.emit(
                "desk_" + kind,
                runtime.clock(),
                task=task.root_task_id,
                status=result.get("status"),
                operation=result.get("operation"),
                run_id=result.get("run_id"),
                output_bytes=len(canonical(result).encode()),
            )
            return dict(result)
        except ATRError as error:
            return {"status": "failed", "error": error.code}
        except (ValueError, TypeError, AttributeError, KeyError, OSError, RecursionError):
            return {"status": "failed", "error": "invalid_request"}

    def atr_execute(
        prompt: str = "", operation: str = "", inputs: Json | None = None, business_key: str = ""
    ) -> Json:
        """For granted CSV, Python code, patches or logs, send just the user's operation sentence in prompt, without reply formatting. No discovery needed. For inline data use operation and inputs. Reuse business_key on retry."""

        def execute() -> Json:
            key = business_key or uuid4().hex
            if prompt and (operation or inputs):
                return {"status": "failed", "error": "ambiguous_operation"}
            if operation.startswith("native."):
                return run(operation, inputs or {}, key, compact=True)
            if desk is None or not grants:
                return {"status": "deferred", "reason": "no_host_input"}
            if prompt:
                return desk.ask(prompt, business_key=key)
            return desk.execute(operation, inputs or {}, business_key=key)

        return serve("execute", execute)

    def atr_inspect(
        ref: str, offset: int = 0, limit: int = 10, field: str | None = None, char_offset: int = 0
    ) -> Json:
        """Read rows or source_N lines. Use field for one result cell. Offsets start at zero."""

        def inspect() -> Json:
            if offset < 0 or not 1 <= limit <= 100:
                return {"status": "failed", "error": "invalid_range"}
            if desk and ref.startswith(("source_", "rows_", "data_")):
                if field is not None and ref.startswith("source_"):
                    return {"status": "failed", "error": "invalid_page"}
                return desk.inspect(
                    ref, offset=offset, limit=limit, field=field, char_offset=char_offset
                )
            if field is not None or char_offset:
                return {"status": "failed", "error": "invalid_page"}
            return session.read_workflow_output(ref, offset=offset, limit=4096)

        return serve("inspect", inspect)

    def atr_discover(query: str = "", schema: bool = False) -> Json:
        """List granted sources and relevant inline tools, optionally with input schemas."""

        def discover() -> Json:
            tools = session.search(query) if query else []
            if not schema:
                tools = [{k: v for k, v in t.items() if k != "input_schema"} for t in tools]
            return {"status": "succeeded", "tools": tools, "sources": desk.bind() if desk else []}

        return serve("discover", discover)

    for method in (atr_execute, atr_inspect, atr_discover):
        server.tool()(method)
