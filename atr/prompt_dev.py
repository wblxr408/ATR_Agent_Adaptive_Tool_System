"""Bounded, in-memory Python evidence for the native user prompt hook."""

from __future__ import annotations

import ast
import json
import re
from pathlib import PurePosixPath
from typing import Any

from atr.devtools_diagnostics import Diagnostics

Record = dict[str, Any]
_Fn = ast.FunctionDef | ast.AsyncFunctionDef
_INTENT = re.compile(
    r"审查|审计|评审|调用|引用|影响|定位|修复|排查|根因|故障|失败|异常|分析|测试|报错|错误|函数|方法|实现|代码|重构|缺陷|查找|诊断|调试|定义|回归"
    r"|\b(?:review|audit|bug|call(?:s|ers?|ed|ing)?|trace|traceback|impact|references?|identify|fix|debug|diagnos\w*|exception|fail\w*|error|tests?|pytest|inspect|refactor|analy[sz]\w*|function|method|definition|regression)\b",
    re.I | re.ASCII,
)
_DENY = re.compile(
    r"(?:不要|禁止|不得|无需|不用|别)(?:再|去|自动)?(?:读|看|分析|审查|检查|打开|访问|使用|调用|检索)"
    r"|(?:do not|don't|never|without) (?:read|access|use|inspect|open|analy[sz]e)\b",
    re.I,
)
_EDIT = re.compile(
    r"(?<!不要)(?<!禁止)(?<!不得)(?<!别)(?:修改|编辑|修复|调整|改进)"
    r"|\b(?:edit|fix|change|modify|update|implement)\b",
    re.I | re.ASCII,
)
_EXPAND = re.compile(
    r"调用|影响|审查|审计|根因|定位|排查|分析|失败|错误|测试|关联"
    r"|\b(?:review|calls?|callers?|impact|diagnose|trace|tests?|failure|audit|root cause)\b",
    re.I | re.ASCII,
)
_OFFLINE = re.compile(
    r"(?:不|禁止|不要|不用|无需)(?:使用|访问|调用)外部(?:服务|接口|api)"
    r"|(?:without using|do not use|never use) external (?:services?|apis?)\b",
    re.I | re.ASCII,
)
_WORD = re.compile(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*", re.ASCII)
_SPECIFIC = re.compile(
    r"(?:函数|方法|\b(?:function|method|definition of|callers of|references to)\b)"
    r"\s*[`'\"]?([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*)",
    re.I | re.ASCII,
)
_FRAME = re.compile(r'(?:File "([^"]{1,500}\.py)", line |^(.{1,500}\.py):)([0-9]{1,8})')
_ASSERTION = re.compile(r"^E\s+assert ([+-]?[\d.]{1,36} (?:==|!=|<=?|>=?) [+-]?[\d.]{1,36})$")
_TEST = re.compile(r"^(?:ERROR|FAILED) ([\w./\\-]+\.py)((?:::\w+)+)")
_SAFE_PATH = re.compile(r"[\w .()/+-]{1,150}")
_BOUND = 3150
_LABEL = re.compile(r"[A-Za-z_][A-Za-z_0-9.-]{0,15}|[\u4e00-\u9fff]{1,6}|[-+.0-9]{1,12}")
_SECRET = re.compile(r"token|password|key|secret|auth|credential|private|cookie|passwd|pwd", re.I)
_PATTERN = re.compile(r"[a-zA-Z0-9_\u4e00-\u9fff'’→。！？，、\\.?+*^$[\]()|{}:,!<>=/-]{1,220}")
_FIELD = re.compile(r"[a-zA-Z_][a-zA-Z_0-9]{0,47}")
_METRIC = re.compile(r"(?:[a-z]+_)*tokens(?:_[a-z]+)*")
_SENSITIVE = re.compile(
    r"password|key(?!s\b)|secret|auth|credential|private|cookie|passwd|pwd|access_token|refresh_token",
    re.I,
)


def _field_name(text: str) -> bool:
    return bool(
        _FIELD.fullmatch(text)
        and (not _SECRET.search(text) or (_METRIC.fullmatch(text) and not _SENSITIVE.search(text)))
    )


def _compiled(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "re"
        and node.func.attr == "compile"
    )


def _scrub(tree: ast.Module) -> None:
    """Keep only short enum-like values and field names in limited expression roles."""
    eligible: set[ast.AST] = set()
    fields: set[ast.AST] = set()
    patterns: set[ast.AST] = set()
    for t in ast.walk(tree):
        if isinstance(t, ast.arguments):
            args = [*t.posonlyargs, *t.args]
            for arg, value in zip(reversed(args), reversed(t.defaults), strict=False):
                if not _SECRET.search(arg.arg):
                    eligible.add(value)
            for arg, default in zip(t.kwonlyargs, t.kw_defaults, strict=True):
                if default and not _SECRET.search(arg.arg):
                    eligible.add(default)
        elif isinstance(t, ast.Dict):
            fields.update(key for key in t.keys if key is not None)
            for k, v in zip(t.keys, t.values, strict=True):
                if (
                    isinstance(k, ast.Constant)
                    and isinstance(k.value, str)
                    and _field_name(k.value)
                ):
                    eligible.add(v)
        elif isinstance(t, (ast.For, ast.comprehension)) and isinstance(t.iter, ast.Tuple):
            eligible.update(t.iter.elts)
        elif isinstance(t, ast.IfExp):
            eligible.update((t.body, t.orelse))
        elif (
            isinstance(t, ast.Assign) and len(t.targets) == 1 and isinstance(t.targets[0], ast.Name)
        ):
            if t.targets[0].id.isupper() and not _SECRET.search(t.targets[0].id):
                eligible.add(t.value)
        elif isinstance(t, ast.Subscript):
            fields.add(t.slice)
        elif isinstance(t, ast.Compare):
            eligible.update(t.comparators)
        elif isinstance(t, ast.Call):
            eligible.update(t.args)
            if (
                isinstance(t.func, ast.Attribute)
                and t.func.attr in ("get", "pop", "setdefault")
                and t.args
            ):
                fields.add(t.args[0])
            if _compiled(t) and t.args:
                patterns.add(t.args[0])
        elif isinstance(t, ast.keyword) and t.arg and not _SECRET.search(t.arg):
            eligible.add(t.value)
        elif isinstance(t, ast.Return) and t.value:
            eligible.add(t.value)
        elif isinstance(t, ast.Constant) and isinstance(t.value, (str, bytes)):
            if isinstance(t.value, str) and (
                t in fields
                and _field_name(t.value)
                or t in patterns
                and _PATTERN.fullmatch(t.value)
                and not _SENSITIVE.search(t.value)
                and "token" not in t.value.lower()
            ):
                continue
            if not (
                (t in eligible or t in fields)
                and isinstance(t.value, str)
                and (t.value in ("", "\n", "\r", "\r\n", "\t", " ") or _LABEL.fullmatch(t.value))
                and not _SECRET.search(t.value)
            ):
                t.value = "…"


def _trace(name: str, source: str, files: dict[str, bytes]) -> Record:
    """Extract typed diagnostics only. Don't relay free-form exception text or paths."""
    lines = source.splitlines()
    if len(lines) > 30000 or any(len(line) > 8192 for line in lines):
        return {}
    result: Record = {"at": name}
    frames: list[str] = []
    tests: list[str] = []
    for line in lines:
        line = line.strip()
        if m := _FRAME.match(line):
            path = (m[1] or m[2]).replace("\\", "/")
            matches = [p for p in files if path == p or path.endswith("/" + p)]
            if len(matches) == 1 and len(frames) < 8:
                frames.append(f"{matches[0]}:{m[3]}")
        if m := _TEST.match(line):
            path = m[1].replace("\\", "/")
            if path in files and len(tests) < 4:
                tests.append(path + m[2])
        if m := _ASSERTION.fullmatch(line):
            result.setdefault("assertion", m[1])
    if frames:
        result["frames"] = frames
    if tests:
        result["tests"] = tests
    pytest = bool(tests or any(re.match(r"^=*\s*\d+ (?:failed|passed|error)", s) for s in lines))
    diag = Diagnostics("test.diagnose" if pytest else "log.analyze", 1)
    diag.add(name, ((n, s, False) for n, s in enumerate(lines, 1)))
    report = diag.report(None)
    for key in ("failures", "errors", "passed", "skipped", "warnings"):
        if report[key]:
            result[key] = report[key]
    first = report["first_error"]
    if first:
        result["line"] = first["line"]
        if re.fullmatch(r"[\w.]{1,64}", first["kind"]):
            result["kind"] = first["kind"]
    return result if len(result) > 1 else {}


def _dotted(node: ast.expr, aliases: dict[str, str], module: str) -> str:
    if isinstance(node, ast.Name):
        return aliases.get(node.id, module + "." + node.id)
    if isinstance(node, ast.Attribute):
        base = _dotted(node.value, aliases, module)
        return f"{base}.{node.attr}" if base else ""
    if isinstance(node, ast.Call):
        cls = _dotted(node.func, aliases, module)
        if cls.split(".")[-1][:1].isupper():
            return cls
    return ""


def _bind(stmt: ast.stmt, aliases: dict[str, str], package: str) -> None:
    if isinstance(stmt, ast.ImportFrom):
        prefix = (
            package.split(".")[: len(package.split(".")) - stmt.level + 1] if stmt.level else []
        )
        if stmt.module:
            prefix.append(stmt.module)
        for item in stmt.names:
            aliases[item.asname or item.name] = ".".join([*prefix, item.name]).lstrip(".")
    elif isinstance(stmt, ast.Import):
        for item in stmt.names:
            root = item.name.split(".")[0]
            aliases[item.asname or root] = item.name if item.asname else root


class _Calls(ast.NodeVisitor):
    """Resolve direct syntactic imports, constructors and methods, without loading modules."""

    def __init__(self, path: str, module: str, package: str, words: dict[str, int]) -> None:
        self.path, self.module, self.package = path, module, package
        self.aliases: dict[str, str] = {}
        self.scope = ""
        self.functions: dict[str, _Fn] = {}
        self.calls: list[tuple[str, str, int]] = []
        self.constants: dict[str, str] = {}
        self.words = words
        self.hits: dict[str, list[tuple[int, int, int]]] = {}

    def _field(self, key: ast.expr | None, write: bool) -> None:
        if (
            self.scope
            and isinstance(key, ast.Constant)
            and isinstance(key.value, str)
            and key.value in self.words
            and _field_name(key.value)
        ):
            self.hits.setdefault(f"{self.module}.{self.scope}", []).append(
                (int(not write), self.words[key.value], key.lineno)
            )

    def visit_Dict(self, node: ast.Dict) -> None:
        for key in node.keys:
            self._field(key, True)
        self.generic_visit(node)

    def visit_Subscript(self, node: ast.Subscript) -> None:
        self._field(node.slice, isinstance(node.ctx, ast.Store))
        self.generic_visit(node)

    def visit_Module(self, node: ast.Module) -> None:
        for stmt in node.body:
            _bind(stmt, self.aliases, self.package)
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                # Local resolution is the default. Only imported symbols need aliases.
                self.aliases.pop(stmt.name, None)
            if (
                isinstance(stmt, ast.Assign)
                and len(stmt.targets) == 1
                and isinstance(stmt.targets[0], ast.Name)
            ):
                key = stmt.targets[0].id
                if not _SECRET.search(key) and (
                    key.isupper() and isinstance(stmt.value, ast.Constant) or _compiled(stmt.value)
                ):
                    definition = ast.unparse(stmt)
                    if len(definition) <= 244:
                        self.constants[key] = f"{self.path}:{stmt.lineno}:{definition}"
        self.generic_visit(node)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        old = self.scope
        self.scope = node.name
        self.generic_visit(node)
        self.scope = old

    def _function(self, node: _Fn) -> None:
        old, aliases = self.scope, self.aliases
        self.scope = f"{old}.{node.name}" if old else node.name
        self.functions[f"{self.module}.{self.scope}"] = node
        self.aliases = aliases.copy()
        for child in node.body:
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                self.aliases[child.name] = f"{self.module}.{self.scope}.{child.name}"
        for arg in ast.walk(node.args):
            if isinstance(arg, ast.arg):
                self.aliases[arg.arg] = (
                    f"{self.module}.{old}" if old and arg.arg in ("self", "cls") else ""
                )
        for stmt in node.body:
            _bind(stmt, self.aliases, self.package)
            self.visit(stmt)
        self.scope, self.aliases = old, aliases

    visit_FunctionDef = visit_AsyncFunctionDef = _function

    def _assign(self, node: ast.Assign | ast.AnnAssign) -> None:
        self.generic_visit(node)
        if node.value is None:
            return
        for t in node.targets if isinstance(node, ast.Assign) else [node.target]:
            if isinstance(t, ast.Name):
                self.aliases[t.id] = _dotted(node.value, self.aliases, self.module)

    visit_Assign = visit_AnnAssign = _assign

    def visit_Call(self, node: ast.Call) -> None:
        if self.scope:
            if isinstance(node.func, ast.Attribute) and node.func.attr == "get" and node.args:
                self._field(node.args[0], False)
            target = _dotted(node.func, self.aliases, self.module)
            if target:
                self.calls.append((f"{self.module}.{self.scope}", target, node.lineno))
        self.generic_visit(node)


def _span(body: list[ast.stmt]) -> str:
    first, last = body[0].lineno, body[-1].end_lineno
    return str(first) if first == last else f"{first}-{last}"


def _abbreviate(stmt: ast.AST) -> str:
    """When a single statement cannot fit, label excerpts instead of inventing code."""
    expr = stmt.test if isinstance(stmt, (ast.If, ast.While)) else stmt
    comparisons: list[str] = []
    fields: list[str] = []
    for part in ast.walk(expr):
        if isinstance(part, ast.Compare) and len(comparisons) < 8:
            text = ast.unparse(part)
            if len(text) <= 105:
                comparisons.append(f"{part.lineno}:{text}")
        if isinstance(part, ast.keyword) and part.arg and len(fields) < 24:
            fields.append(part.arg)
    if comparisons:
        return "comparisons only: " + "; ".join(comparisons)
    if fields:
        target = (
            ast.unparse(stmt.value.func)
            if isinstance(stmt, ast.Return) and isinstance(stmt.value, ast.Call)
            else ""
        )
        return f"{target[:64]} fields only: " + ", ".join(fields)
    return ""


def _uses(root: ast.AST) -> set[str]:
    return {
        item.id
        for item in ast.walk(root)
        if isinstance(item, ast.Name) and isinstance(item.ctx, ast.Load)
    }


def _logic(node: _Fn, priority: set[int], limit: int, hits: list[int]) -> tuple[Record, bool]:
    statements: list[tuple[int, int, ast.AST]] = []
    # Do not present code from a nested scope as a statement executed by its parent.
    todo: list[ast.AST] = list(node.body)
    while todo:
        stmt = todo.pop()
        if isinstance(stmt, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        todo.extend(ast.iter_child_nodes(stmt))
        if isinstance(
            stmt,
            (
                ast.Return,
                ast.Assert,
                ast.Raise,
                ast.If,
                ast.While,
                ast.For,
                ast.AsyncFor,
                ast.ExceptHandler,
            ),
        ):
            rank = 1
        elif isinstance(stmt, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            rank = 2
        elif isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
            rank = 3
        else:
            continue
        if stmt.lineno in priority:
            rank = -2
        elif isinstance(stmt, ast.Return):
            rank = -1
        elif (
            isinstance(stmt, ast.Assert)
            or isinstance(stmt, ast.Assign)
            and any(isinstance(t, ast.Subscript) for t in stmt.targets)
        ):
            rank = 0
        elif (
            isinstance(stmt, ast.Expr)
            and isinstance(stmt.value, ast.Call)
            and isinstance(stmt.value.func, ast.Attribute)
            and stmt.value.func.attr in ("append", "extend", "update", "setdefault")
        ):
            rank = 0
        for i, line in enumerate(hits[:12]):
            if stmt.lineno <= line <= (stmt.end_lineno or stmt.lineno):
                rank = min(
                    rank,
                    (-8 if isinstance(stmt, (ast.If, ast.For, ast.While)) else -10) + min(3, i),
                )
                break
        statements.append((rank, stmt.lineno, stmt))

    # Trace arguments to returns and guards back through transformations before
    # spending the remaining space on setup. Never traverse a nested function.
    needed: set[str] = set()
    selected = []
    for rank, lineno, stmt in sorted(statements, key=lambda row: -row[1]):
        if isinstance(stmt, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
            if any(
                isinstance(n, ast.Name) and n.id in needed
                for target in targets
                for n in ast.walk(target)
            ):
                rank = min(0, rank)
            if rank <= 0 and stmt.value:
                if stmt.col_offset == node.body[0].col_offset and not isinstance(
                    stmt, ast.AugAssign
                ):
                    needed.difference_update(t.id for t in targets if isinstance(t, ast.Name))
                needed.update(_uses(stmt.value))
        elif isinstance(stmt, (ast.If, ast.While)):
            needed.update(_uses(stmt.test))
        elif isinstance(stmt, (ast.Return, ast.Assert, ast.Raise)):
            needed.update(_uses(stmt))
        selected.append((rank, lineno, stmt))

    lines: list[tuple[int, str]] = []
    branches: list[tuple[int, str]] = []
    condition_lines: dict[str, list[int]] = {}
    clipped = False
    for rank, lineno, stmt in sorted(selected, key=lambda r: (r[0], -r[1] if r[0] <= 0 else r[1]))[
        : limit * 2
    ]:
        if rank >= 2 and len(statements) > limit and len(lines) >= 5:
            break
        if isinstance(stmt, ast.If):
            code = "if " + ast.unparse(stmt.test) + ":"
            if stmt.orelse:
                branches.append((lineno, f"then {_span(stmt.body)} else {_span(stmt.orelse)}"))
            if isinstance(stmt.test, ast.BoolOp) and stmt.test.end_lineno != lineno:
                condition_lines[str(lineno)] = [part.lineno for part in stmt.test.values][:16]
        elif isinstance(stmt, ast.While):
            code = f"while {ast.unparse(stmt.test)}:"
        elif isinstance(stmt, (ast.For, ast.AsyncFor)):
            prefix = "async " if isinstance(stmt, ast.AsyncFor) else ""
            code = f"{prefix}for {ast.unparse(stmt.target)} in {ast.unparse(stmt.iter)}:"
        elif isinstance(stmt, ast.ExceptHandler):
            code = "except " + ast.unparse(stmt.type) + ":" if stmt.type else "except:"
        else:
            code = ast.unparse(stmt)
        if len(code) > 720:
            code = _abbreviate(stmt)
            clipped = True
        if code and len(code) <= 720 and "\n" not in code:
            lines.append((lineno, code))
        if len(lines) == limit:
            break
    repeated: dict[str, list[str]] = {}
    for n, code in sorted(lines):
        repeated.setdefault(code, []).append(str(n))
    model: Record = {"logic": [f"{','.join(numbers)}:{code}" for code, numbers in repeated.items()]}
    if branches:
        model["branches"] = [f"{n}:{s}" for n, s in sorted(branches)]
    if condition_lines:
        model["condition_lines"] = condition_lines
    return model, clipped or len(lines) < len(statements)


def _patch_context(path: str, source: bytes, line: int) -> Record | None:
    """Use exact source only for simple field lines. Exclude strings, comments and credentials."""
    rows = source.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n").split("\n")

    def safe(i: int) -> bool:
        if not 0 <= i < len(rows) or len(rows[i]) > 200:
            return False
        row = rows[i]
        if not row.strip() or _SENSITIVE.search(row):
            return False
        cleaned = re.sub(
            r"""(['"])([a-zA-Z_]\w{0,47})\1(?=\s*[:\]])""",
            lambda m: m[2] if _field_name(m[2]) else m[0],
            row,
            flags=re.ASCII,
        )
        return bool(re.fullmatch(r"[a-zA-Z0-9_.,(){}\[\]+*/:=<>!% \t-]+", cleaned))

    if not safe(line - 1):
        return None
    start = line - 1 - int(safe(line - 2))
    end = line + int(safe(line))
    return {"at": f"{path}:{start + 1}", "text": "\n".join(rows[start:end])}


def _collect(prompt: str, files: dict[str, bytes]) -> Record:
    diagnostics = []
    sources: dict[str, _Calls] = {}
    terms = {
        s: i for i, s in enumerate(dict.fromkeys(re.findall(r"[a-zA-Z_]\w*", prompt, re.ASCII)))
    }
    partial = False
    for path, raw in sorted(files.items()):
        try:
            text = raw.decode("utf-8-sig")
            if path.endswith((".log", ".txt", ".out", ".err")):
                if info := _trace(path, text, files):
                    diagnostics.append(info)
                continue
            if not path.endswith((".py", ".pyi")):
                continue
            tree = ast.parse(text)
            _scrub(tree)
            module = path.removeprefix("src/").rsplit(".", 1)[0].replace("/", ".")
            index = _Calls(path, module.removesuffix(".__init__"), module.rpartition(".")[0], terms)
            index.visit(tree)
            for symbol in index.functions:
                if symbol in sources:
                    return {}
                sources[symbol] = index
        except (SyntaxError, ValueError, RecursionError, OverflowError):
            partial = True
    result: Record = {"analysis": "python-static"}
    if diagnostics:
        result["diagnostics"] = diagnostics
    words = set(_WORD.findall(prompt))
    frames = {f for diag in diagnostics for f in diag.get("frames", [])}
    tests = {t for diag in diagnostics for t in diag.get("tests", [])}
    roots: set[str] = set()
    for symbol, index in sources.items():
        node = index.functions[symbol]
        local = symbol.removeprefix(index.module + ".")
        if (
            {symbol, local, node.name} & words
            or f"{index.path}::{local.replace('.', '::')}" in tests
            or any(
                f.startswith(index.path + ":")
                and node.lineno <= int(f.rsplit(":", 1)[1]) <= (node.end_lineno or node.lineno)
                for f in frames
            )
        ):
            roots.add(symbol)

    if not roots and not diagnostics and _SPECIFIC.search(prompt):
        return {}
    if not roots and not diagnostics:
        roots.update(s for s, index in sources.items() if s in index.hits)
    editing = bool(
        roots
        and not diagnostics
        and _EDIT.search(prompt)
        and not re.search(r"只读|read.only", prompt, re.I)
    )
    if editing:
        sites = sorted((hit, s) for s in roots for hit in sources[s].hits.get(s, []))
        if sites:
            (_, _, line), s = sites[0]
            path = sources[s].path
            if context := _patch_context(path, files[path], line):
                result["patch_context"] = context

    pairs = []
    # A host may grant a flat selection of package files. Infer an omitted package
    # only on a unique module+symbol suffix, never just a matching function name.
    omitted_modules: dict[str, set[str]] = {}
    candidates: list[tuple[str, str, int]] = []
    for index in dict.fromkeys(sources.values()):
        for caller, target, line in index.calls:
            if caller not in sources:
                continue
            if target in sources:
                candidates.append((caller, target, line))
            elif not target.startswith(index.module + "."):
                parts = target.split(".")
                matches = [
                    key for i in range(1, len(parts) - 1) if (key := ".".join(parts[i:])) in sources
                ]
                if len(matches) == 1:
                    key = matches[0]
                    omitted_modules.setdefault(sources[key].module, set()).add(target[: -len(key)])
                    candidates.append((caller, key, line))
    for edge in candidates:
        if len(omitted_modules.get(sources[edge[1]].module, set())) < 2:
            pairs.append(edge)
        else:
            partial = True
    # Expand in each direction separately. A caller's unrelated sibling call
    # is neither a dependency of the requested function nor a caller of it.
    callers, callees = set(roots), set(roots)
    for _ in range(3):
        callers.update({u for u, v, _ in pairs if v in callers})
        callees.update({v for u, v, _ in pairs if u in callees})
    edit = editing and ("patch_context" in result or not _EXPAND.search(prompt))
    focus = roots if edit else callers | callees or set(sources)
    # Prefer explicit queries and failure locations over incidental edges.
    if len(pairs) > 6:
        pairs.sort(key=lambda row: not (row[0] in roots or row[1] in roots))
    sites_by_pair: dict[tuple[str, str], list[int]] = {}
    for u, v, line in pairs:
        if u in focus and v in focus:
            sites_by_pair.setdefault((u, v), []).append(line)
    links = [
        {
            "at": f"{sources[u].path}:{locations[0]}",
            "caller": u.removeprefix(sources[u].module + "."),
            "target": v,
            **({"also": locations[1:6]} if len(locations) > 1 else {}),
        }
        for (u, v), locations in sites_by_pair.items()
    ]
    if links:
        result["calls"] = links[:6]
        partial |= len(links) > 6 or any(len(locations) > 6 for locations in sites_by_pair.values())
    connected = {name for u, v, _line in pairs for name in (u, v)}
    defs: list[Record] = []
    constants: dict[str, None] = {}
    for symbol in sorted(focus, key=lambda name: (name not in roots, name not in connected, name)):
        if len(defs) == 6:
            partial = True
            break
        index = sources[symbol]
        n = index.functions[symbol]
        priority = {int(f.rsplit(":", 1)[1]) for f in frames if f.startswith(index.path + ":")}
        priority.update(locations[0] for (u, v), locations in sites_by_pair.items() if u == symbol)
        hits = [hit[2] for hit in sorted(index.hits.get(symbol, []))]
        snippet, omitted = _logic(n, priority, 9 if edit else 21 if symbol in roots else 10, hits)
        partial |= omitted
        if index.constants:
            for value in ast.walk(n):
                if isinstance(value, ast.Name) and value.id in index.constants:
                    constants[index.constants[value.id]] = None
        parameters = ast.unparse(n.args)
        partial |= len(parameters) > 128
        item: Record = {
            "at": f"{index.path}:{n.lineno}",
            "name": symbol.removeprefix(index.module + "."),
            "end": n.end_lineno,
            "args": parameters[:128],
            **snippet,
        }
        defs.append(item)
    if defs:
        result["definitions"] = defs
    if constants:
        result["constants"] = list(constants)[:5]
        partial |= len(constants) > 5
    if len(result) == 1:
        return {}
    if partial:
        result["partial"] = True
    while len(json.dumps(result, ensure_ascii=False)) > (1550 if edit else _BOUND):
        result["partial"] = True
        if len(diagnostics) > 1:
            diagnostics.pop()
        elif len(defs) > max(1, len(roots)):
            defs.pop()
        elif result.get("constants") and len(result["constants"]) > 2:
            result["constants"].pop()
        elif len(defs) > 1:
            defs.pop()
        elif result.get("calls"):
            result["calls"].pop()
        elif defs and defs[0]["logic"]:
            defs[0]["logic"].pop()
        else:
            return {}
    return result


_COUNT_INTENT = re.compile(
    r"统计|计数|多少|调用(?:点|次数|数)|\b(?:count|counts|how many|number of|tally)\b",
    re.ASCII | re.I,
)
_CALL_TARGET = re.compile(
    r"\b(?:calls?|call\s?sites?)\s+(?:to|of)\s+(?:function\s+)?"
    r"[`'\"]?([a-zA-Z_]\w{0,95})[`'\"]?(?:\(\))?(?![\w.]\w)",
    re.ASCII | re.I,
)
_CALL_TARGET_ZH = re.compile(
    r"(?<![\w.])[`'\"]?([a-zA-Z_]\w{0,95})[`'\"]?(?:\(\))?"
    r"\s*(?:的)?(?:直接|静态){0,2}调用",
    re.ASCII | re.I,
)


def _body_calls(function: _Fn) -> list[ast.Call]:
    pending: list[ast.AST] = list(function.body)
    found = []
    while pending:
        item = pending.pop()
        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            continue
        if isinstance(item, ast.Call):
            found.append(item)
        pending.extend(ast.iter_child_nodes(item))
    return sorted(found, key=lambda c: (c.lineno, c.col_offset))


def call_counts(prompt: str, files: dict[str, bytes]) -> Record:
    """Numeric evidence only, in the caller's file order. Count direct unqualified calls."""
    if (
        not 1 <= len(files) <= 12
        or len(prompt) > 16384
        or not _COUNT_INTENT.search(prompt)
        or _DENY.search(_OFFLINE.sub("", prompt))
        or sum(map(len, files.values())) > 3 * 1024**2
    ):
        return {}
    targets = set(_CALL_TARGET.findall(prompt)) | set(_CALL_TARGET_ZH.findall(prompt))
    if len(targets) != 1:
        return {}
    target = targets.pop()
    tests_only = bool(re.search(r"test_|测试函数|\btest functions?\b", prompt, re.ASCII | re.I))
    groups = []
    second_names = set()
    for path, raw in files.items():
        if not path.endswith(".py") or len(raw) > 1024**2:
            return {}
        try:
            module = ast.parse(raw.decode("utf-8-sig"))
        except (SyntaxError, ValueError, RecursionError, OverflowError):
            return {}
        functions = [
            f for f in module.body if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef))
        ]
        defs = [f for f in functions if f.name == target]
        if len(defs) > 1:
            return {}
        if defs:
            args = defs[0].args
            params = [*args.posonlyargs, *args.args, *args.kwonlyargs]
            if len(params) > 1:
                second_names.add(params[1].arg)
        groups.append((functions, defs))
    out = []
    for functions, defs in groups:
        hits = []
        callers = twice = second = 0
        for f in functions:
            if tests_only and not f.name.startswith("test_"):
                continue
            count = 0
            for call in _body_calls(f):
                if not isinstance(call.func, ast.Name) or call.func.id != target:
                    continue
                if (
                    any(isinstance(a, ast.Starred) for a in call.args)
                    or any(k.arg is None for k in call.keywords)
                    or len(call.args) < 2
                    and call.keywords
                    and len(second_names) != 1
                ):
                    return {}
                count += 1
                second += int(
                    len(call.args) >= 2 or any(k.arg in second_names for k in call.keywords)
                )
                hits.append((call.lineno, len(call.args) + len(call.keywords)))
            callers += int(count > 0)
            twice += int(count == 2)
        out.append(
            {
                "sites": len(hits),
                "callers": callers,
                "twice": twice,
                "second": second,
                "lines": [x[0] for x in hits[:16]],
                "arity": [x[1] for x in hits[:16]],
                "definition": defs[0].lineno if defs else 0,
                "body_calls": list(dict.fromkeys(c.lineno for c in _body_calls(defs[0])))[:12]
                if defs
                else [],
            }
        )
    return {"files": out} if any(row["sites"] or row["definition"] for row in out) else {}


def evidence(prompt: str, files: dict[str, bytes]) -> Record:
    """Receive only host-authorized file bytes. Never resolve or open a named path."""
    if (
        not files
        or len(files) > 12
        or len(prompt) > 16384
        or _DENY.search(_OFFLINE.sub("", prompt))
        or not (_INTENT.search(prompt) or _EDIT.search(prompt))
    ):
        return {}
    normalized = {}
    keys: set[str] = set()
    if sum(map(len, files.values())) > 3 * 1024**2:
        return {}
    for path, data in files.items():
        path = path.replace("\\", "/")
        if (
            len(data) > 1024**2
            or not _SAFE_PATH.fullmatch(path)
            or PurePosixPath(path).as_posix() != path
            or path.startswith("/")
            or ".." in path.split("/")
            or path.casefold() in keys
        ):
            return {}
        normalized[path] = data
        keys.add(path.casefold())
    try:
        return _collect(prompt, normalized)
    except (RecursionError, SyntaxError, ValueError, OverflowError, TypeError):
        return {}
