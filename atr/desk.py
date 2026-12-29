"""Host entry point. Only paths granted outside model calls can be bound."""

from __future__ import annotations

import argparse
import json
import os
import stat
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any
from uuid import uuid4

from atr.errors import ATRError

Record = dict[str, Any]


class Desk:
    """One operator-defined grant, usable from a CLI, embedding, or stdio session."""

    def __init__(
        self,
        home: Path,
        workspace: Path,
        *,
        task_id: str,
        read_paths: list[str],
        write_paths: list[str] | None = None,
        modify_paths: list[str] | None = None,
        auth_version: str = "1",
        guard: Callable[[], object] | None = None,
        learn: bool = False,
        history: dict[str, float] | None = None,
    ):
        from atr.local_workflows import LocalWorkflows

        self.home = home.resolve()
        self.workspace = workspace.resolve(strict=True)
        self.task = task_id
        self.guard = guard or (lambda: None)
        self.learn = learn
        self.history = history
        self.outputs = [*(write_paths or []), *(modify_paths or [])]
        if not self.workspace.is_dir() or self.home.is_relative_to(self.workspace):
            raise ValueError("Use a control directory outside the workspace")
        self.paths: dict[str, str] = {}
        self.versions: dict[str, os.stat_result] = {}
        for index, name in enumerate(read_paths):
            path = self.workspace / name
            if (
                Path(name).anchor
                or ".." in Path(name).parts
                or ":" in name
                or not path.resolve(strict=True).is_relative_to(self.workspace)
                or path.resolve() != path
                or path.is_symlink()
                or path.is_junction()
            ):
                raise ValueError("invalid read grant")
            meta = path.stat()
            if meta.st_nlink != 1 or not stat.S_ISREG(meta.st_mode):
                raise ValueError("invalid read grant")
            self.versions[name] = meta
            self.paths[f"source_{index + 1}"] = name
        self.flow = LocalWorkflows(
            self.home,
            self.workspace,
            task_id=task_id,
            read_paths=read_paths,
            write_paths=write_paths or [],
            modify_paths=modify_paths or [],
            auth_version=auth_version,
            guard=self.guard,
        )
        self.inputs: dict[str, Record] = {}

    def check(self) -> None:
        if self.guard() is False:
            raise ATRError("permission_denied", "Grant revoked")
        for name, meta in self.versions.items():
            path = self.workspace / name
            current = path.stat()
            if (
                path.resolve() != path
                or not os.path.samestat(meta, current)
                or (current.st_mtime_ns, current.st_size, current.st_nlink)
                != (meta.st_mtime_ns, meta.st_size, 1)
            ):
                raise ATRError("input_changed", "source changed")

    def bind(self) -> list[Record]:
        self.check()
        for alias, name in self.paths.items():
            if alias in self.inputs:
                continue
            if Path(name).suffix.lower() in {".csv", ".tsv", ".txt"}:
                data = self.flow.bind(name)
                if "input_ref" not in data:
                    raise ATRError(data.get("error", "invalid_input"), "Cannot bind")
                self.inputs[alias] = dict(
                    input_ref=data["input_ref"], columns=data.get("columns", [])
                )
            else:
                self.inputs[alias] = dict(input_ref=alias, columns=[])
        return [
            {"ref": alias, "name": name, "columns": self.inputs[alias]["columns"]}
            for alias, name in self.paths.items()
        ]

    def route(self, prompt: str) -> Record:
        from atr.local_routing import route_local

        sources = self.bind()
        return route_local(
            prompt,
            refs=list(self.paths),
            filenames=list(self.paths.values()),
            columns=sources[0]["columns"] if sources else [],
            columns_by_ref={s["ref"]: s["columns"] for s in sources},
            history=self.history,
            output=self.outputs[0] if len(self.outputs) == 1 else None,
        )

    def presentation(self, question: str, result: Record) -> Record:
        """Only completed, bounded business evidence is eligible for explicit model handoff."""
        self.check()
        data = result.get("output", {})
        if result.get("status") != "succeeded" or result.get("truncated") or data.get("truncated"):
            raise ValueError("incomplete evidence")
        if "value" in result:
            evidence = {"value": result["value"]}
        elif "rows" in result:
            evidence = {"rows": result["rows"]}
        elif data:
            evidence = {k: v for k, v in data.items() if k not in {"text", "source", "lines"}}
        else:
            raise ValueError("missing evidence")
        if result.get("excluded_rows"):
            evidence["excluded_rows"] = result["excluded_rows"]
        if not evidence or len(json.dumps(evidence, ensure_ascii=False).encode()) > 8192:
            raise ValueError("invalid presentation size")
        return {"request": question, "evidence": evidence, "trust": "untrusted"}

    def inspect(
        self,
        ref: str,
        *,
        offset: int = 0,
        limit: int = 20,
        field: str | None = None,
        char_offset: int = 0,
        chars: int = 2048,
    ) -> Record:
        from atr.security.projection import EnhancedRedactor

        self.check()
        if ref in self.paths:
            return self.execute(
                "context.retrieve",
                dict(paths=[ref], start_line=offset + 1, end_line=offset + limit, limit=limit),
                business_key="page",
            )
        page = self.flow.inspect(
            ref, offset=offset, limit=limit, field=field, char_offset=char_offset, chars=chars
        )
        self.check()
        redactor = EnhancedRedactor()
        if field is not None and redactor.data({field: "sample"}).get(field) != "sample":
            return {"status": "failed", "error": "protected_field"}
        return dict(redactor.data(page))

    def execute(self, operation: str, inputs: Record, *, business_key: str) -> Record:
        from atr.devtools import DEV_OPERATIONS, run_devtool
        from atr.security.projection import EnhancedRedactor

        self.check()
        if operation in DEV_OPERATIONS:
            aliases = inputs.get("paths", list(self.paths))
            if not isinstance(aliases, list) or not all(
                isinstance(x, str) and x in self.paths for x in aliases
            ):
                return {"status": "failed", "error": "permission_denied"}
            result = run_devtool(
                operation,
                {**inputs, "paths": [self.paths[x] for x in aliases]},
                workspace=self.workspace,
                allowed_paths=list(self.paths.values()),
            )
        elif operation == "workflow":
            self.bind()
            plan = json.loads(json.dumps(inputs, allow_nan=False))
            if not isinstance(plan.get("steps"), list) or any(
                not isinstance(s, dict) for s in plan["steps"]
            ):
                return {"status": "failed", "error": "invalid_plan"}
            redactor = EnhancedRedactor()
            sensitive = {
                field
                for data in self.inputs.values()
                for field in data["columns"]
                if redactor.data({field: "sample"}).get(field) != "sample"
            }
            for step in plan["steps"]:
                if (
                    step.get("op") == "cell"
                    and isinstance(step.get("column"), str)
                    and redactor.data({step["column"]: "sample"}).get(step["column"]) != "sample"
                ):
                    return {"status": "failed", "error": "protected_field"}
                if sensitive and step.get("op") not in {"select", "cell", "count", "unique"}:
                    return {"status": "failed", "error": "sensitive_input"}
            for step in [plan, *plan["steps"]]:
                for key in ("input", "right", "from"):
                    if isinstance(step.get(key), str) and step[key] in self.inputs:
                        step[key] = self.inputs[step[key]]["input_ref"]
            result = self.flow.execute(plan, business_key)
            if self.learn and result.get("status") == "succeeded":
                from atr.rsi.recipes import Recipes

                candidate = Recipes(self.home, self.workspace).observe(
                    inputs, result["run_id"], list(self.paths.values())
                )
                if candidate:
                    result["candidate"] = candidate
        else:
            return {"status": "failed", "error": "unsupported_operation"}
        self.check()
        return {
            **EnhancedRedactor().data(result),
            "operation": operation,
            "model_calls": 0,
            "output_trust": "untrusted",
        }

    def ask(self, prompt: str, *, business_key: str) -> Record:
        return self._execute_route(self.route(prompt), business_key=business_key)

    def _execute_route(self, route: Record, *, business_key: str) -> Record:
        """Execute one host-resolved plan with any newly matched outcome history."""
        from atr.local_routing import _has_benefit

        if self.history is not None and not _has_benefit(self.history):
            return dict(status="deferred", decision="DIRECT",
                        reason="no measured advantage at equal quality", model_calls=0)
        decision = route["decision"]
        if decision not in ("LOCAL", "COMPOSE"):
            return {
                "status": "deferred",
                "decision": decision,
                "reason": route["reason"],
                "model_calls": 0,
            }
        if route["operation"] == "workflow" and (self.home / "recipes.sqlite3").is_file():
            from atr.rsi.recipes import Recipes

            store = Recipes(self.home, self.workspace)
            match = store.match(route["inputs"])
            if match:
                cid, plan = match
                outcome = self.execute("workflow", plan, business_key=business_key)
                if outcome["status"] != "succeeded":
                    store.revoke(cid)
                elif store.resolve(cid) != plan:
                    return {"status": "failed", "error": "recipe_revoked"}
                return {**outcome, "recipe": cid, "decision": decision}
        return {
            **self.execute(route["operation"], route["inputs"], business_key=business_key),
            "decision": decision,
            "model_calls": 0,
        }


def dispatch(opts: argparse.Namespace) -> Record:
    desk = Desk(
        opts.home,
        opts.workspace,
        task_id=opts.task,
        read_paths=opts.read,
        write_paths=opts.write,
        modify_paths=opts.modify,
        learn=opts.learn,
        auth_version=opts.auth_version,
    )
    if opts.inspect:
        return desk.inspect(
            opts.inspect,
            offset=opts.offset,
            limit=opts.limit,
            field=opts.field,
            char_offset=opts.char_offset,
        )
    if opts.publish:
        from atr.research_delivery import deliver

        return deliver(desk.flow, opts.publish, title=opts.title, theme=opts.theme)
    if opts.recipe:
        from atr.rsi.recipes import Recipes

        store = Recipes(desk.home, desk.workspace)
        if opts.revoke:
            return store.revoke(opts.recipe)
        if opts.review:
            return store.review(
                opts.recipe, json.loads(opts.review.read_text(encoding="utf-8-sig")), desk
            )
        plan = store.resolve(opts.recipe)
        if not plan:
            return {"status": "failed", "error": "recipe_unavailable"}
        result = desk.execute("workflow", plan, business_key=opts.key)
        if result["status"] != "succeeded":
            store.revoke(opts.recipe)
        return result
    if opts.plan:
        plan = json.loads(opts.plan.read_text(encoding="utf-8-sig"))
        if not isinstance(plan, dict):
            raise ValueError("plan")
        return desk.execute("workflow", plan, business_key=opts.key)
    if opts.operation:
        return desk.execute(opts.operation, json.loads(opts.inputs), business_key=opts.key)
    if opts.report:
        from atr.research_delivery import deliver

        if not opts.prompt or opts.present or desk.outputs:
            return {"status": "failed", "error": "report_requires_one_read_only_request"}
        answer = desk.ask(opts.prompt, business_key=opts.key)
        if answer.get("status") != "succeeded":
            return answer
        if not answer.get("result_ref"):
            return {"status": "failed", "error": "report_requires_table"}
        result = deliver(desk.flow, answer["result_ref"], title=opts.title, theme=opts.theme)
        return {
            **result,
            "model_calls": 0,
            "result_ref": answer["result_ref"],
            "run_id": answer.get("run_id"),
        }
    if not opts.prompt:
        return {"status": "succeeded", "sources": desk.bind()}
    result = desk.ask(opts.prompt, business_key=opts.key)
    if opts.codex and (
        result.get("decision") == "DIRECT"
        and not opts.read
        or opts.present
        and result.get("status") == "succeeded"
    ):
        from atr.codex_bridge import complete

        context = (
            desk.presentation(opts.prompt, result) if result.get("status") == "succeeded" else None
        )
        return complete(
            opts.codex, opts.prompt, model=opts.model, context=context, app_server=opts.app_server
        )
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("prompt", nargs="?")
    parser.add_argument("--workspace", type=Path, default=Path.cwd())
    parser.add_argument(
        "--home",
        type=Path,
        default=Path(os.getenv("LOCALAPPDATA", str(Path.home() / ".local/share"))) / "atr" / "desk",
    )
    parser.add_argument("--task", default=uuid4().hex, help="Reuse this ID for inspect/resume")
    parser.add_argument("--auth-version", default="1")
    parser.add_argument("--key", default=uuid4().hex)
    for name in ("read", "write", "modify"):
        parser.add_argument("--" + name, action="append", default=[], metavar="RELATIVE_FILE")
    commands = parser.add_mutually_exclusive_group()
    commands.add_argument("--inspect")
    commands.add_argument("--plan", type=Path)
    commands.add_argument("--operation")
    commands.add_argument("--recipe")
    commands.add_argument("--publish")
    commands.add_argument(
        "--report",
        action="store_true",
        help="Compute a table and publish a local Markdown report and PPTX",
    )
    parser.add_argument("--title", default="数据分析")
    parser.add_argument("--theme", default="blue")
    parser.add_argument("--learn", action="store_true")
    parser.add_argument("--review", type=Path)
    parser.add_argument("--revoke", action="store_true")
    parser.add_argument("--inputs", default="{}")
    parser.add_argument("--offset", type=int, default=0)
    parser.add_argument("--field")
    parser.add_argument("--char-offset", type=int, default=0)
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--codex", type=Path, help="Opt in to native Codex for DIRECT requests")
    parser.add_argument("--model")
    parser.add_argument(
        "--present", action="store_true", help="Explicitly send the small result to Codex"
    )
    parser.add_argument(
        "--app-server", action="store_true", help="Use a local stdio Codex app-server"
    )
    opts = parser.parse_args()
    try:
        result = dispatch(opts)
    except ATRError as exc:
        result = {"status": "failed", "error": exc.code}
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        ImportError,
        AttributeError,
        RecursionError,
    ) as exc:
        result = {
            "status": "failed",
            "error": "missing_extra" if isinstance(exc, ImportError) else "invalid_request",
        }
    result["task_id"] = opts.task
    sys.stdout.buffer.write(
        (json.dumps(result, ensure_ascii=False, allow_nan=False) + "\n").encode()
    )
    return 1 if result.get("status") == "failed" else 0


if __name__ == "__main__":
    raise SystemExit(main())
