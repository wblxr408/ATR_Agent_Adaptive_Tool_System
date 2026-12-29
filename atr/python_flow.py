"""Bounded may-call analysis over in-memory source. Does not import any target code."""

from __future__ import annotations

import ast
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass

Function = ast.FunctionDef | ast.AsyncFunctionDef
Targets = frozenset[str]
Environment = dict[str, Targets]
UNKNOWN: Targets = frozenset({""})


def _values(values: Iterable[str]) -> Targets:
    names = frozenset(values)
    # Never select one arbitrary binding when a site has too many candidates.
    return names if 0 < len(names) <= 24 else UNKNOWN


def _merge(states: list[Environment]) -> Environment:
    if len(states) == 1:
        return states[0]
    out: dict[str, set[str]] = {}
    counts: dict[str, int] = {}
    for state in states:
        for name, targets in state.items():
            out.setdefault(name, set()).update(targets)
            counts[name] = counts.get(name, 0) + 1
    for name in out:
        if counts[name] < len(states):
            out[name].add("")
    return {name: _values(targets) for name, targets in out.items()}


@dataclass
class Site:
    caller: str
    line: int
    targets: Targets
    positional: list[Targets]
    keywords: dict[str, Targets]


class CallFlow(ast.NodeVisitor):
    """Join bindings at control-flow boundaries. A blank target means unknown.

    Parameter and return slots use '$qualified.name:slot'. They are local to this
    analysis and never leave the resolver. Only real definitions can form edges.
    """

    def __init__(self, module: str, package: str) -> None:
        self.module = module
        self.package = package
        self.aliases: Environment = {}
        self.scope = ""
        self.functions: dict[str, Function] = {}
        self.sites: list[Site] = []
        self.returns: Environment = {}
        self.incomplete: set[str] = set()
        self._terminated = False
        self._budget = 500_000
        self._loop_exits: list[Environment] = []
        self._continue: list[Environment] = []
        self._loop_depth = 0

    @property
    def symbol(self) -> str:
        return f"{self.module}.{self.scope}"

    def _copy(self, state: Environment) -> Environment:
        self._budget -= len(state) + 1
        if self._budget < 0:
            raise ValueError("flow budget exceeded")
        return state.copy()

    def _targets(self, node: ast.expr) -> Targets:
        if isinstance(node, ast.Name):
            return self.aliases.get(node.id, frozenset({f"{self.module}.{node.id}"}))
        if isinstance(node, ast.Attribute):
            return _values(
                f"{base}.{node.attr}" if base else "" for base in self._targets(node.value)
            )
        if isinstance(node, ast.IfExp):
            return _values(self._targets(node.body) | self._targets(node.orelse))
        if isinstance(node, ast.Call):
            choices: set[str] = set()
            for target in self._targets(node.func):
                if not target or target.startswith("$"):
                    choices.add("")
                elif target.split(".")[-1][:1].isupper():
                    choices.add(target)
                else:
                    choices.add(f"${target}:return")
            return _values(choices)
        if isinstance(node, (ast.Await, ast.NamedExpr)):
            return self._targets(node.value)
        return UNKNOWN

    def _bind(self, target: ast.expr, values: Targets) -> None:
        if isinstance(target, ast.Name):
            self.aliases[target.id] = values
        elif isinstance(target, (ast.List, ast.Tuple)):
            for item in target.elts:
                self._bind(item, UNKNOWN)
        elif isinstance(target, ast.Starred):
            self._bind(target.value, UNKNOWN)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        package = self.package.split(".")
        prefix = package[: len(package) - node.level + 1] if node.level else []
        if node.module:
            prefix.append(node.module)
        for item in node.names:
            if item.name == "*":
                self.incomplete.add(self.symbol)
                continue
            full = ".".join([*prefix, item.name]).lstrip(".")
            self.aliases[item.asname or item.name] = frozenset({full})

    def visit_Import(self, node: ast.Import) -> None:
        for item in node.names:
            root = item.name.split(".")[0]
            self.aliases[item.asname or root] = frozenset({item.name if item.asname else root})

    def visit_Module(self, node: ast.Module) -> None:
        # Functions resolve global imports and module aliases at call time.
        for stmt in node.body:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                self.aliases.pop(stmt.name, None)
            else:
                self.visit(stmt)
        for stmt in node.body:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                self.visit(stmt)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        old, aliases = self.scope, self.aliases
        self.scope = f"{old}.{node.name}" if old else node.name
        self.aliases = self._copy(aliases)
        self._body(node.body)
        self.scope, self.aliases = old, aliases

    def _function(self, node: Function) -> None:
        old, aliases = self.scope, self.aliases
        self.scope = f"{old}.{node.name}" if old else node.name
        self.functions[self.symbol] = node
        self.aliases = self._copy(aliases)
        for child in node.body:
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                self.aliases[child.name] = frozenset({f"{self.symbol}.{child.name}"})
        for arg in ast.walk(node.args):
            if isinstance(arg, ast.arg):
                if old and arg.arg in ("self", "cls"):
                    values = frozenset({f"{self.module}.{old}"})
                else:
                    values = frozenset({f"${self.symbol}:{arg.arg}"})
                    if arg.annotation and isinstance(arg.annotation, (ast.Name, ast.Attribute)):
                        values |= self._targets(arg.annotation)
                self.aliases[arg.arg] = values
        self._body(node.body)
        self.scope, self.aliases = old, aliases

    visit_FunctionDef = visit_AsyncFunctionDef = _function

    def _body(self, body: list[ast.stmt]) -> bool:
        """Return whether this path reaches the next statement."""
        before = self._terminated
        self._terminated = False
        for stmt in body:
            self.visit(stmt)
            if self._terminated:
                break
        live = not self._terminated
        self._terminated = before
        return live

    def _finish(self, states: list[Environment]) -> None:
        if states:
            self.aliases = _merge(states)
        else:
            self._terminated = True

    def visit_If(self, node: ast.If) -> None:
        self.visit(node.test)
        if isinstance(node.test, ast.Constant) and isinstance(node.test.value, (bool, int)):
            self._terminated = not self._body(node.body if node.test.value else node.orelse)
            return
        entry = self.aliases
        states = []
        for body in (node.body, node.orelse):
            self.aliases = self._copy(entry)
            if self._body(body):
                states.append(self.aliases)
        self._finish(states)

    def visit_Match(self, node: ast.Match) -> None:
        self.visit(node.subject)
        entry = self.aliases
        states = []
        for case in node.cases:
            self.aliases = self._copy(entry)
            for part in ast.walk(case.pattern):
                if isinstance(part, (ast.MatchAs, ast.MatchStar)) and part.name:
                    self.aliases[part.name] = UNKNOWN
            if case.guard:
                self.visit(case.guard)
            if self._body(case.body):
                states.append(self.aliases)
            if (
                not case.guard
                and isinstance(case.pattern, ast.MatchAs)
                and not case.pattern.pattern
            ):
                break
        else:
            states.append(entry)
        self._finish(states)

    def _loop(self, node: ast.For | ast.AsyncFor | ast.While) -> None:
        # Include the zero-iteration case and carry body bindings to the next
        # iteration. Bound nesting and widening to limit work on large modules.
        self.visit(node.test if isinstance(node, ast.While) else node.iter)
        entry = self.aliases
        exits, continuing = self._loop_exits, self._continue
        self._loop_depth += 1
        start = len(self.sites)
        state = entry
        for _ in range(max(1, 5 - self._loop_depth)):
            self._loop_exits, self._continue = [], []
            self.aliases = self._copy(state)
            if not isinstance(node, ast.While):
                self._bind(node.target, UNKNOWN)
            # Widened inputs already include previous paths. Do not report one
            # syntactic call site more than once.
            del self.sites[start:]
            if self._body(node.body):
                self._continue.append(self.aliases)
            merged = _merge([entry, *self._continue])
            if merged == state:
                break
            state = merged
        else:
            self.incomplete.add(self.symbol)
        self._loop_depth -= 1
        early, self._loop_exits, self._continue = self._loop_exits, exits, continuing
        self.aliases = self._copy(state)
        if self._body(node.orelse):
            early.append(self.aliases)
        self._finish(early)

    visit_For = visit_AsyncFor = visit_While = _loop

    def _exit(self, node: ast.Break | ast.Continue) -> None:
        target = self._loop_exits if isinstance(node, ast.Break) else self._continue
        target.append(self._copy(self.aliases))
        self._terminated = True

    visit_Break = visit_Continue = _exit

    def _try(self, node: ast.Try | ast.TryStar) -> None:
        self.incomplete.add(self.symbol)
        entry = self._copy(self.aliases)
        normal = self._body(node.body)
        exception = _merge([entry, self.aliases])
        states = []
        if normal and self._body(node.orelse):
            states.append(self.aliases)
        for handler in node.handlers:
            self.aliases = self._copy(exception)
            if handler.name:
                self.aliases[handler.name] = UNKNOWN
            if self._body(handler.body):
                states.append(self.aliases)
        self.aliases = _merge(states) if states else exception
        self._terminated = not self._body(node.finalbody) or not states

    visit_Try = visit_TryStar = _try

    def _assign(self, node: ast.Assign | ast.AnnAssign | ast.NamedExpr) -> None:
        self.generic_visit(node)
        if node.value is not None:
            values = self._targets(node.value)
            for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
                self._bind(target, values)

    visit_Assign = visit_AnnAssign = visit_NamedExpr = _assign

    def visit_Return(self, node: ast.Return) -> None:
        if node.value:
            self.visit(node.value)
            key = f"${self.symbol}:return"
            self.returns[key] = _values(
                self.returns.get(key, frozenset()) | self._targets(node.value)
            )
        self._terminated = True

    def visit_Raise(self, node: ast.Raise) -> None:
        self.generic_visit(node)
        self._terminated = True

    def visit_Call(self, node: ast.Call) -> None:
        if self.scope:
            positional = []
            for arg in node.args:
                if isinstance(arg, ast.Starred):
                    break
                positional.append(self._targets(arg))
            if (
                isinstance(node.func, ast.Name)
                and node.func.id in ("map", "filter")
                and node.func.id not in self.aliases
                and positional
            ):
                # Lazy iterators may never be consumed.
                self.sites.append(Site(self.symbol, node.lineno, positional[0] | UNKNOWN, [], {}))
            self.sites.append(
                Site(
                    self.symbol,
                    node.lineno,
                    self._targets(node.func),
                    positional,
                    {k.arg: self._targets(k.value) for k in node.keywords if k.arg},
                )
            )
        self.generic_visit(node)


def _resolve(names: Targets, slots: Environment) -> Targets:
    # Keep unknown alongside known actuals. Other callers may be outside this grant.
    resolved: set[str] = set()
    for _ in range(6):
        pending: set[str] = set()
        for name in names:
            if not name.startswith("$"):
                if name in slots:
                    pending.update(slots[name])
                else:
                    resolved.add(name)
                continue
            symbol, _, rest = name.partition(":")
            arg, sep, attribute = rest.partition(".")
            resolved.add("")
            for binding in slots.get(symbol + ":" + arg, ()):
                if binding:
                    pending.add(binding + sep + attribute)
        if not pending:
            break
        names = _values(pending)
    else:
        resolved.add("")
    return _values(resolved)


def resolve_calls(
    sources: Mapping[str, CallFlow], indexes: list[CallFlow]
) -> Iterator[tuple[str, str, int, bool]]:
    """Bound cross-function value propagation to the already granted source set."""
    slots = {k: v for index in indexes for k, v in index.returns.items()}
    for index in indexes:
        for name, targets in index.aliases.items():
            key = f"{index.module}.{name}"
            if key not in targets and key not in sources:
                slots[key] = targets
    sites = [site for index in indexes for site in index.sites if site.caller in sources]
    # Bind actual arguments to callable slots. Multiple invocations are joined,
    # including named arguments, without importing or invoking the project.
    for _ in range(4):
        changed = False
        for site in sites:
            for target in _resolve(site.targets, slots):
                if target not in sources:
                    continue
                args = sources[target].functions[target].args
                formal = [*args.posonlyargs, *args.args]
                if formal and formal[0].arg in ("self", "cls"):
                    formal = formal[1:]
                actual = dict(site.keywords)
                actual.update((p.arg, v) for p, v in zip(formal, site.positional, strict=False))
                for name, raw in actual.items():
                    key = f"${target}:{name}"
                    before = slots.get(key, frozenset())
                    after = _values(before | _resolve(raw, slots))
                    if before != after:
                        slots[key] = after
                        changed = True
        if not changed:
            break
    for site in sites:
        resolved = _resolve(site.targets, slots)
        if "" in resolved:
            sources[site.caller].incomplete.add(site.caller)
        for name in sorted(resolved):
            if name:
                yield site.caller, name, site.line, len(resolved) > 1
