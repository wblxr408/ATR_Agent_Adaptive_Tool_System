"""Binding-aware API migrations learned from before/after Python sources.

The learned language contains only public module, function and keyword names.
Nothing imports or runs a supplied module. Rewrites splice UTF-8 source spans,
then a separate AST interpretation checks the complete resulting program.
"""

from __future__ import annotations

import ast
import io
import keyword
import re
import tokenize
from typing import NamedTuple

_INVALID = (
    ValueError,
    SyntaxError,
    UnicodeError,
    OverflowError,
    RecursionError,
    tokenize.TokenError,
)


def _name(value: object) -> bool:
    return (
        type(value) is str
        and 1 <= len(value) <= 64
        and value.isascii()
        and value.isidentifier()
        and not keyword.iskeyword(value)
        and not value.startswith("__")
    )


def validate(program: dict) -> bool:
    """Check JSON shape, canonical ordering and bounds before interpreting."""
    if type(program) is not dict or set(program) != {"v", "level", "module", "target", "rules"}:
        return False
    if type(program["v"]) is not int or program["v"] != 1:
        return False
    if type(program["level"]) is not int or program["level"] not in (1, 2, 3):
        return False
    for k in ("module", "target"):
        path = program[k]
        if type(path) is not str or len(path) > 192 or not all(map(_name, path.split("."))):
            return False
    rules = program["rules"]
    limit = 8 if program["level"] == 3 else 1
    if type(rules) is not list or not 1 <= len(rules) <= limit:
        return False
    previous = ""
    for rule in rules:
        if type(rule) is not list or len(rule) != 3:
            return False
        old, new, pairs = rule
        if not _name(old) or not _name(new) or old <= previous:
            return False
        previous = old
        if type(pairs) is not list or len(pairs) > 12:
            return False
        if old == new and not pairs and program["module"] == program["target"]:
            return False
        prior = ""
        for pair in pairs:
            if type(pair) is not list or len(pair) != 2:
                return False
            left, right = pair
            if not _name(left) or not _name(right) or left == right or left <= prior:
                return False
            prior = left
        replacements = {right for _, right in pairs}
        if len(replacements) != len(pairs) or replacements.intersection(left for left, _ in pairs):
            return False
    if program["module"] == program["target"]:
        old_names = {old for old, _, _ in rules}
        if any(old != new and new in old_names for old, new, _ in rules):
            return False
    return True


def family(program: dict) -> str:
    if not validate(program):
        return ""
    return program["module"] + ":" + ",".join(old for old, _, _ in program["rules"])


class _Binding(NamedTuple):
    module: str
    alias: ast.alias
    owner: ast.ImportFrom | None


def _parse(raw: bytes) -> ast.Module:
    if type(raw) is not bytes or not 0 < len(raw) <= 524_288 or b"\r" in raw.replace(b"\r\n", b""):
        raise ValueError("Unsupported source")
    if tokenize.detect_encoding(io.BytesIO(raw).readline)[0] != "utf-8":
        raise ValueError("Expected UTF-8")
    source = raw.decode()
    tree = ast.parse(source, type_comments=True)
    if sum(1 for _ in ast.walk(tree)) > 50_000:
        raise ValueError("Too many nodes")
    compile(tree, "<recipe>", "exec", dont_inherit=True)
    return tree


def _imports(tree: ast.Module, level: int) -> dict[str, _Binding]:
    imports: dict[str, _Binding] = {}
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                if "." not in alias.name or alias.asname:
                    imports[alias.asname or alias.name] = _Binding(alias.name, alias, None)
        if level >= 2 and isinstance(node, ast.ImportFrom) and not node.level and node.module:
            for alias in node.names:
                imports[alias.asname or alias.name] = _Binding(node.module, alias, node)
    return imports


def _call(call: ast.Call, imports: dict[str, _Binding]) -> tuple[str, str] | None:
    func = call.func
    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
        binding = imports.get(func.value.id)
        if binding and not binding.owner:
            return binding.module, func.attr
    if isinstance(func, ast.Name):
        binding = imports.get(func.id)
        if binding and binding.owner:
            return binding.module, binding.alias.name
    return None


def learn(before: bytes, after: bytes, *, level: int = 3) -> dict | None:
    """Unify corresponding calls, accepting only exact whole-example replay."""
    if type(level) is not int or level not in (1, 2, 3):
        return None
    try:
        left, right = _parse(before), _parse(after)
        prior, revised = _imports(left, level), _imports(right, level)
        olds = (n for n in ast.walk(left) if isinstance(n, ast.Call))
        news = (n for n in ast.walk(right) if isinstance(n, ast.Call))
        edits: dict[tuple[str, str, str, str], set[tuple[str, str]]] = {}
        for a, b in zip(olds, news, strict=True):
            old, new = _call(a, prior), _call(b, revised)
            if not old or not new:
                continue
            changed = {
                (x.arg, y.arg)
                for x, y in zip(a.keywords, b.keywords, strict=True)
                if x.arg and y.arg and x.arg != y.arg
            }
            if old != new or changed:
                edits.setdefault((*old, *new), set()).update(changed)
        modules = {(src, dst) for src, _, dst, _ in edits}
        if len(modules) != 1:
            return None
        module, target = next(iter(modules))
        program = {
            "v": 1,
            "level": level,
            "module": module,
            "target": target,
            "rules": sorted(
                [old_name, new_name, [list(p) for p in sorted(pairs)]]
                for (_, old_name, _, new_name), pairs in edits.items()
            ),
        }
        return program if verify(program, before, after) else None
    except _INVALID:
        return None


def _bound_names(node: ast.AST) -> tuple[str, ...]:
    if isinstance(node, ast.Name):
        return (node.id,)
    if isinstance(node, ast.arg):
        return (node.arg,)
    if isinstance(node, ast.alias):
        return (node.asname or node.name.partition(".")[0],)
    if isinstance(node, ast.Global | ast.Nonlocal):
        return tuple(node.names)
    if isinstance(node, ast.MatchMapping) and node.rest:
        return (node.rest,)
    name = getattr(node, "name", None)
    return (name,) if isinstance(name, str) else ()


class _Edit(NamedTuple):
    node: ast.alias | ast.Name | ast.Attribute | ast.keyword | ast.ImportFrom
    field: str
    old: str
    new: str


def _guard_indirection(tree: ast.Module, moved: str | None, renamed: set[str]) -> None:
    """Reject constructs whose references are not accounted for by direct calls."""
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and not node.level and node.module:
            if moved and node.module.startswith(moved + "."):
                raise ValueError("Submodule outside migration")
            if (
                node.module == "importlib" and any(a.name == "import_module" for a in node.names)
            ) or (node.module == "sys" and any(a.name == "modules" for a in node.names)):
                raise ValueError("Indirect module lookup")
        if (
            isinstance(node, ast.Import)
            and moved
            and any(a.name.startswith(moved + ".") for a in node.names)
        ):
            raise ValueError("Submodule outside migration")
        if isinstance(node, ast.Attribute) and node.attr in {
            "import_module",
            "modules",
            "__import__",
            "globals",
            "locals",
            "eval",
            "exec",
        }:
            raise ValueError("Dynamic lookup")
        if isinstance(node, ast.Name) and node.id in {
            "globals",
            "locals",
            "eval",
            "exec",
            "__import__",
            "vars",
        }:
            raise ValueError("Dynamic name resolution")
        if not renamed:
            continue
        if isinstance(node, ast.Name) and node.id == "__all__":
            raise ValueError("Public re-export may be stale")
        annotation = getattr(node, "annotation", None) or getattr(node, "returns", None)
        if annotation:
            for item in ast.walk(annotation):
                if isinstance(item, ast.Constant) and isinstance(item.value, str):
                    if renamed.intersection(re.findall(r"\w+", item.value)):
                        raise ValueError("Stale forward reference")
        comment = getattr(node, "type_comment", None)
        if comment and renamed.intersection(re.findall(r"\w+", comment)):
            raise ValueError("Stale type comment")


def _plan(tree: ast.Module, program: dict) -> list[_Edit]:
    module, target = program["module"], program["target"]
    rules = {old: (new, dict(keys)) for old, new, keys in program["rules"]}
    bindings = {
        k: b
        for k, b in _imports(tree, program["level"]).items()
        if b.module == module and (not b.owner or b.alias.name in rules or module != target)
    }
    if not bindings:
        raise ValueError("No applicable imports")
    edits: list[_Edit] = []
    reserved = set(bindings)
    allowed: set[ast.AST] = set()
    local_names = set()
    for local, binding in bindings.items():
        alias = binding.alias
        allowed.add(alias)
        if binding.owner:
            if alias.name not in rules:
                raise ValueError("Unseen symbol on a moved module")
            if binding.owner not in allowed and module != target:
                edits.append(_Edit(binding.owner, "module", module, target))
            allowed.add(binding.owner)
            destination = rules[alias.name][0]
        else:
            destination = target
            if "." in destination and not alias.asname:
                raise ValueError("Qualified import requires an alias")
        if alias.name != destination:
            edits.append(_Edit(alias, "name", alias.name, destination))
        new_local = alias.asname or destination
        if new_local in local_names or (local != new_local and new_local in reserved):
            raise ValueError("Import collision")
        local_names.add(new_local)
        reserved.add(new_local)
    _guard_indirection(tree, module if module != target else None, set(bindings) - local_names)
    seen = set()
    for call in ast.walk(tree):
        if not isinstance(call, ast.Call):
            continue
        found = _call(call, bindings)
        if not found:
            continue
        _, symbol = found
        func = call.func
        name = func.value if isinstance(func, ast.Attribute) else func
        assert isinstance(name, ast.Name)
        alias = bindings[name.id].alias
        if (name.lineno, name.col_offset) < (alias.lineno, alias.col_offset):
            raise ValueError("Call precedes its import")
        allowed.add(name)
        if symbol not in rules:
            if module != target:
                raise ValueError("Unseen call on a moved module")
            continue
        seen.add(symbol)
        if any(isinstance(arg, ast.Starred) for arg in call.args):
            raise ValueError("Dynamic arguments")
        new, keys = rules[symbol]
        new_id = new if isinstance(func, ast.Name) else target
        if new_id != name.id and not bindings[name.id].alias.asname:
            edits.append(_Edit(name, "id", name.id, new_id))
        if isinstance(func, ast.Attribute) and symbol != new:
            edits.append(_Edit(func, "attr", symbol, new))
        for kw in call.keywords:
            if not kw.arg:
                raise ValueError("Dynamic keyword arguments")
            if kw.arg in keys:
                edits.append(_Edit(kw, "arg", kw.arg, keys[kw.arg]))
    if not seen or not edits:
        raise ValueError("No edits")
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and not node.level and node.module == module:
            if any(a not in allowed and (a.name in rules or module != target) for a in node.names):
                raise ValueError("Unresolved imported binding")
        if node in allowed:
            continue
        if isinstance(node, ast.alias) and node.name == "*":
            raise ValueError("Unknown imports")
        if isinstance(node, ast.Import) and any(
            a.name == module and a not in allowed for a in node.names
        ):
            raise ValueError("Unresolved module binding")
        if reserved.intersection(_bound_names(node)):
            raise ValueError("Shadowing, capture or escaping reference")
    return edits


def _render(raw: bytes, edits: list[_Edit]) -> bytes:
    offsets = [0]
    for line in raw.split(b"\n"):
        offsets.append(offsets[-1] + len(line) + 1)
    changes: list[tuple[int, bytes, bytes]] = []
    for node, field, old, new in edits:
        start = offsets[node.lineno - 1] + node.col_offset
        if field == "module":
            start += len(b"from")
            while raw[start : start + 1] in (b" ", b"\t"):
                start += 1
        elif field == "attr":
            if not node.end_lineno or not node.end_col_offset:
                raise ValueError("Unknown attribute position")
            start = offsets[node.end_lineno - 1] + node.end_col_offset - len(old)
        changes.append((start, old.encode(), new.encode()))
    parts: list[bytes] = []
    pos = 0
    for start, left, right in sorted(changes):
        if start < pos or not raw.startswith(left, start):
            raise ValueError("Ambiguous source position")
        parts.extend((raw[pos:start], right))
        pos = start + len(left)
    return b"".join([*parts, raw[pos:]])


def _calls(tree: ast.Module, program: dict | None = None) -> list[tuple]:
    """Project ordered resolved calls, independently of the source edit list."""
    imports = _imports(tree, 3)
    changes = {a: (b, dict(pairs)) for a, b, pairs in program["rules"]} if program else {}
    calls = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        binding = _call(node, imports)
        keys = [kw.arg for kw in node.keywords]
        if program and binding and binding[0] == program["module"] and binding[1] in changes:
            symbol, mapping = changes[binding[1]]
            binding = (program["target"], symbol)
            keys = [mapping.get(k, k) for k in keys]
        calls.append((binding, keys))
    return calls


def _checked(program: dict, raw: bytes, expected: bytes | None) -> bytes | None:
    if not validate(program):
        return None
    try:
        tree = _parse(raw)
        edits = _plan(tree, program)
        output = _render(raw, edits)
        if expected is not None and output != expected:
            return None
        parsed = _parse(output)
        if _calls(tree, program) != _calls(parsed):
            return None
        # Independently interpret the substitutions on AST fields. Source offsets
        # cannot authorize additional edits or change a literal or expression.
        for edit in edits:
            setattr(edit.node, edit.field, edit.new)
        if ast.dump(tree) == ast.dump(parsed):
            return output
    except _INVALID:
        pass
    return None


def apply(program: dict, raw: bytes) -> bytes | None:
    return _checked(program, raw, None)


def verify(program: dict, raw: bytes, result: bytes) -> bool:
    return type(result) is bytes and _checked(program, raw, result) is not None
