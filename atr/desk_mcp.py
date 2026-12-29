"""Small, read-only MCP surface. The client cannot change the host's file grants."""

from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import Context

from atr.desk import Desk
from atr.desk_binding import Binding, DeskBindings
from atr.desk_feedback import dispatch
from atr.devtools import DEV_OPERATIONS
from atr.errors import ATRError
from atr.models import Json, canonical
from atr.native import NativeSession
from atr.security.policy_guard import KillSwitch
from atr.security.projection import EnhancedRedactor
from atr.storage import digest


def install_desk(
    server: Any,
    session: NativeSession,
    workspace: Path | None,
    grants: list[str],
    run: Callable[..., Json],
    measure: Callable[..., None] | None = None,
) -> None:
    runtime = session.runtime
    stop = KillSwitch(runtime.store)
    bindings = DeskBindings(session, workspace)

    def guard(binding: Binding) -> None:
        task = binding.task
        runtime.control.authenticate(task)
        stop.assert_active(root_task_id=task.root_task_id)
        bindings.check(binding)

    # Hold the operator's original snapshot throughout this process. A fresh
    # host grant for revised input starts a new file/result namespace only.
    sources = (
        Desk(session.home, workspace, task_id=session.context.root_task_id, read_paths=grants)
        if workspace and grants
        else None
    )
    revision = digest(
        canonical(
            [
                [name, m.st_dev, m.st_ino, m.st_mtime_ns, m.st_size]
                for name, m in (sources.versions.items() if sources else ())
            ]
        )
    )

    def files(binding: Binding) -> Desk | None:
        if sources is None or workspace is None:
            return None
        sources.check()
        desk = Desk(
            session.home,
            workspace,
            task_id=digest(canonical([binding.task.root_task_id, binding.thread, revision])),
            read_paths=grants,
            guard=lambda: guard(binding),
        )
        sources.check()
        return desk

    def serve(ctx: Context, kind: str, action: Callable[[Binding], Json]) -> Json:
        try:
            stop.assert_active()
            binding = bindings.bind(ctx.request_context.meta)
            with session.desk_context(binding.task, binding.thread):
                guard(binding)
                data = action(binding)
                guard(binding)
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
                task=binding.task.root_task_id,
                thread=binding.thread,
                turn=binding.turn or None,
                status=result.get("status"),
                operation=result.get("operation"),
                version=result.get("version"),
                run_id=result.get("run_id"),
                output_bytes=len(canonical(result).encode()),
            )
            return dict(result)
        except ATRError as error:
            return {"status": "failed", "error": error.code}
        except (ValueError, TypeError, AttributeError, KeyError, OSError, RecursionError):
            return {"status": "failed", "error": "invalid_request"}

    def atr_execute(
        ctx: Context,
        prompt: str = "",
        operation: str = "",
        inputs: Json | None = None,
        business_key: str = "",
        version: str | None = None,
    ) -> Json:
        """Use prompt for granted files. For inline inputs use a discovered tool_id as operation and optionally pin its version. Identical requests reuse results. Reuse an explicit business_key on retry."""

        def execute(binding: Binding) -> Json:
            if prompt and (operation or inputs or version is not None):
                return {"status": "failed", "error": "ambiguous_operation"}
            if operation and operation not in (*DEV_OPERATIONS, "workflow"):
                if operation not in session.rules:
                    return {"status": "failed", "error": "native_not_approved"}
                selected = session.rules[operation][0]
                if version is not None and version != selected:
                    return {"status": "failed", "error": "native_version_not_approved"}
                request = [operation, selected, inputs or {}]
                key = binding.operation_key(business_key, request)
                bindings.reserve(binding, key, request, local=False)
                result = dispatch(
                    session.home,
                    binding,
                    key,
                    workspace or Path.cwd(),
                    f"{operation}@{selected}",
                    len(canonical(inputs or {}).encode()),
                    automatic=False,
                    run=lambda _: run(operation, inputs or {}, key, version=version, compact=True),
                )
                return {**result, "operation": operation, "version": selected}
            if version is not None:
                return {"status": "failed", "error": "native_version_not_approved"}
            desk = files(binding)
            if desk is None:
                return {"status": "deferred", "reason": "no_host_input"}
            request = [prompt, operation, inputs or {}, revision]
            key = binding.operation_key(business_key, request)
            route = desk.route(prompt) if prompt else {}
            label = operation
            if prompt:
                if route["decision"] not in ("LOCAL", "COMPOSE"):
                    return desk._execute_route(route, business_key=key)
                label = route["operation"]
                if label == "workflow":
                    label += "." + ".".join(s["op"] for s in route["inputs"]["steps"])

            def perform(history: dict[str, float] | None) -> Json:
                bindings.reserve(binding, key, request, local=True)
                if prompt:
                    desk.history = history
                    desk.learn = True
                    return desk._execute_route(route, business_key=key)
                return desk.execute(operation, inputs or {}, business_key=key)

            return dispatch(
                session.home,
                binding,
                key,
                desk.workspace,
                label,
                sum(m.st_size for m in desk.versions.values()),
                automatic=bool(prompt),
                run=perform,
            )

        started = time.perf_counter()
        response = serve(ctx, "execute", execute)
        if measure:
            measure(
                "run",
                started,
                {"prompt": prompt, "operation": operation, "inputs": inputs},
                response,
                tool_id=response.get("operation") or "atr_execute",
                run_id=response.get("run_id"),
                status=response["status"],
            )
        return response

    def atr_inspect(
        ctx: Context,
        ref: str,
        offset: int = 0,
        limit: int = 10,
        field: str | None = None,
        char_offset: int = 0,
    ) -> Json:
        """Read rows or source_N lines. Use field for one result cell. Offsets start at zero."""

        def inspect(binding: Binding) -> Json:
            if offset < 0 or not 1 <= limit <= 100:
                return {"status": "failed", "error": "invalid_range"}
            if ref.startswith(("source_", "rows_", "data_")):
                runtime.control.consume_call(binding.task)
                desk = files(binding)
                if desk is None:
                    return {"status": "failed", "error": "permission_denied"}
                if field is not None and ref.startswith("source_"):
                    return {"status": "failed", "error": "invalid_page"}
                return desk.inspect(
                    ref, offset=offset, limit=limit, field=field, char_offset=char_offset
                )
            if field is not None or char_offset:
                return {"status": "failed", "error": "invalid_page"}
            return session.read_workflow_output(ref, offset=offset, limit=4096)

        return serve(ctx, "inspect", inspect)

    def atr_discover(ctx: Context, query: str = "", schema: bool = False) -> Json:
        """List granted sources and relevant inline tools, optionally with input schemas."""

        def discover(binding: Binding) -> Json:
            if not query:
                runtime.control.consume_call(binding.task)
            desk = files(binding)
            tools = session.search(query) if query else []
            if not schema:
                tools = [{k: v for k, v in t.items() if k != "input_schema"} for t in tools]
            return {"status": "succeeded", "tools": tools, "sources": desk.bind() if desk else []}

        started = time.perf_counter()
        response = serve(ctx, "discover", discover)
        if measure:
            measure(
                "search",
                started,
                query,
                response,
                matched=bool(response.get("tools") or response.get("sources")),
            )
        return response

    for method in (atr_execute, atr_inspect, atr_discover):
        server.tool()(method)
