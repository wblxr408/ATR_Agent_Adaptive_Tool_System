"""Syntactic Python navigation and bounded diffs, with no workspace imports."""

from __future__ import annotations

import ast
import difflib
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from atr.errors import ATRError

_Definition = ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef


def _signature(node: _Definition) -> str:
    if isinstance(node, ast.ClassDef):
        bases = ", ".join(ast.unparse(base) for base in node.bases)
        return "class " + node.name + (f"({bases})" if bases else "")
    prefix = "async " if isinstance(node, ast.AsyncFunctionDef) else ""
    result = f" -> {ast.unparse(node.returns)}" if node.returns else ""
    return f"{prefix}def {node.name}({ast.unparse(node.args)}){result}"


class _Navigation(ast.NodeVisitor):
    def __init__(self, target: str, limit: int, impact: bool) -> None:
        self.target = target
        self.limit = limit
        self.impact = impact
        self.definitions: list[dict[str, Any]] = []
        self.references: list[dict[str, Any]] = []
        self.tests: set[str] = set()
        self.truncated = False
        self.scope: list[str] = []
        self.classes: list[str] = []
        self.aliases: dict[str, str] = {}
        self.instances: dict[str, str] = {}

    def source(self, path: str, tree: ast.Module) -> None:
        self.path = path
        self.module = (
            Path(path).with_suffix("").as_posix().replace("/", ".").removesuffix(".__init__")
        )
        self.aliases.clear()
        self.instances.clear()
        self.visit(tree)

    def _matches(self, name: str) -> bool:
        return not self.target or name == self.target or name.endswith("." + self.target)

    def _definition(self, node: _Definition) -> None:
        self.scope.append(node.name)
        name = ".".join(self.scope)
        if self._matches(f"{self.module}.{name}"):
            if len(self.definitions) < self.limit:
                self.definitions.append(
                    {
                        "name": name,
                        "path": self.path,
                        "line": node.lineno,
                        "end_line": node.end_lineno,
                        "signature": _signature(node)[:512],
                    }
                )
            else:
                self.truncated = True
        aliases = self.aliases.copy()
        instances = self.instances.copy()
        if isinstance(node, ast.ClassDef):
            self.classes.append(name)
        else:
            args = node.args
            for parameter in (
                *args.posonlyargs,
                *args.args,
                *args.kwonlyargs,
                args.vararg,
                args.kwarg,
            ):
                if parameter:
                    self.aliases[parameter.arg] = ""
                    self.instances.pop(parameter.arg, None)
        self.generic_visit(node)
        if isinstance(node, ast.ClassDef):
            self.classes.pop()
        self.aliases = aliases
        self.instances = instances
        self.scope.pop()

    visit_ClassDef = visit_AsyncFunctionDef = visit_FunctionDef = _definition

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        module = node.module or ""
        if node.level:
            prefix = self.module.split(".")[: -node.level]
            module = ".".join(prefix + ([module] if module else []))
        for alias in node.names:
            self.aliases[alias.asname or alias.name] = f"{module}.{alias.name}"

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            if alias.asname:
                self.aliases[alias.asname] = alias.name

    def _assignment(self, node: ast.Assign | ast.AnnAssign) -> None:
        if isinstance(node, ast.AnnAssign):
            self.visit(node.annotation)
        if node.value is None:
            return
        self.visit(node.value)
        constructor = self._name(node.value.func) if isinstance(node.value, ast.Call) else ""
        for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
            self.visit(target)
            if isinstance(target, ast.Name):
                self.aliases[target.id] = ""
                self.instances.pop(target.id, None)
                # Match direct construction only, with no guesses about factory return types.
                if constructor and constructor.rsplit(".", 1)[-1][:1].isupper():
                    self.instances[target.id] = constructor

    visit_Assign = visit_AnnAssign = _assignment

    def _name(self, node: ast.expr) -> str:
        if isinstance(node, ast.Attribute):
            if isinstance(node.value, ast.Name) and node.value.id in self.instances:
                return self.instances[node.value.id] + "." + node.attr
            return self._name(node.value) + "." + node.attr
        if isinstance(node, ast.Name):
            if self.classes and node.id in ("self", "cls"):
                return f"{self.module}.{self.classes[-1]}"
            return self.aliases.get(node.id, node.id)
        if isinstance(node, ast.Call):
            return self._name(node.func)
        return ""

    def _record(self, node: ast.expr, kind: str) -> None:
        if not self.impact:
            return
        name = self._name(node)
        if not (self._matches(name) or self._matches(f"{self.module}.{name}")):
            return
        if len(self.references) < self.limit:
            self.references.append(
                {
                    "path": self.path,
                    "line": node.lineno,
                    "scope": ".".join(self.scope),
                    "kind": kind,
                }
            )
        else:
            self.truncated = True
        for index, scope in enumerate(self.scope):
            if scope.startswith("test_") and len(self.tests) < self.limit:
                self.tests.add("::".join([self.path, *self.scope[: index + 1]]))
                break

    def visit_Call(self, node: ast.Call) -> None:
        self._record(node.func, "call")
        # The callee itself was already counted; still visit nested calls/parameters.
        self.generic_visit(node.func)
        for param in (*node.args, *node.keywords):
            self.visit(param)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if isinstance(node.ctx, ast.Load):
            self._record(node, "read")
        self.generic_visit(node)

    def visit_Name(self, node: ast.Name) -> None:
        if isinstance(node.ctx, ast.Load):
            self._record(node, "read")


def symbols(
    sources: Iterator[tuple[str, str]], target: str, limit: int, *, impact: bool
) -> dict[str, Any]:
    nav = _Navigation(target, limit, impact)
    skipped: list[str] = []
    count = 0
    for path, text in sources:
        if not path.endswith((".py", ".pyi")):
            skipped.append(path)
            continue
        try:
            tree = ast.parse(text)
        except (SyntaxError, RecursionError):
            skipped.append(path)
            continue
        count += 1
        nav.source(path, tree)
    if not count:
        raise ATRError("no_parseable_source", "Python files required")
    data: dict[str, Any] = {
        "definitions": nav.definitions,
        "skipped": skipped[:limit],
        "files_analyzed": count,
        "truncated": nav.truncated or bool(skipped),
    }
    if impact:
        data.update(
            references=nav.references, affected_tests=sorted(nav.tests), analysis="syntactic"
        )
    return data


_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(.*)")


def compare(sources: list[tuple[str, str]], limit: int) -> dict[str, Any]:
    """Compare two authorized inputs or summarize a patch without opening its labels."""
    patch = len(sources) == 1
    changes: set[str] = set()
    definitions: list[list[dict[str, Any]]] = []
    if patch:
        path, text = sources[0]
        lines: Iterator[str] = iter(text.splitlines())
    else:
        (before, left), (path, right) = sources
        a, b = left.splitlines(keepends=True), right.splitlines(keepends=True)
        if len(a) + len(b) > 100000:
            raise ATRError("input_limit", "Supply a unified patch for large diffs")
        lines = difflib.unified_diff(a, b, before, path, n=0)
        for file, source in sources:
            nav = _Navigation("", 20000, False)
            if file.endswith((".py", ".pyi")):
                try:
                    nav.source(file, ast.parse(source))
                except SyntaxError:
                    pass
            definitions.append(nav.definitions)
    hunks: list[dict[str, Any]] = []
    before_left = after_left = added = removed = count = 0
    for line in lines:
        if line.startswith("\\ No newline at end of file"):
            continue
        if before_left or after_left:
            if line.startswith("-"):
                before_left -= 1
                removed += 1
            elif line.startswith("+"):
                after_left -= 1
                added += 1
            elif line.startswith(" "):
                before_left -= 1
                after_left -= 1
            else:
                raise ATRError("invalid_patch", "Missing patch data")
            if min(before_left, after_left) < 0:
                raise ATRError("invalid_patch", "Inconsistent patch hunk")
        elif line.startswith("+++ "):
            label = line[4:].split("\t")[0].strip()
            path = label.removeprefix("b/") if patch else label
        elif hunk := _HUNK.match(line):
            old, new = int(hunk[1]), int(hunk[3])
            before_left, after_left = int(hunk[2] or 1), int(hunk[4] or 1)
            count += 1
            if len(hunks) < limit:
                hunks.append(
                    {
                        "path": path[:512],
                        "old_line": old,
                        "new_line": new,
                        "old_count": before_left,
                        "new_count": after_left,
                    }
                )
            if patch:
                if match := re.search(r"\b(?:def|class) (\w+)", hunk[5]):
                    changes.add(match[1])
            else:
                for defs, start, length in zip(
                    definitions, (old, new), (before_left, after_left), strict=True
                ):
                    for d in defs:
                        if length and d["line"] < start + length and start <= d["end_line"]:
                            changes.add(d["name"])
    if before_left or after_left or (patch and not count):
        raise ATRError("invalid_patch", "Missing or incomplete unified patch")
    return {
        "additions": added,
        "deletions": removed,
        "hunks": hunks,
        "hunk_count": count,
        "changed_symbols": sorted(changes)[:limit],
        "truncated": count > limit or len(changes) > limit,
    }
