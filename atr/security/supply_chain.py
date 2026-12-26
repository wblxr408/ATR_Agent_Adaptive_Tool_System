"""Supply-chain release pinning, namespace ownership, metadata & AST admission.

Implements A2ABreak v2.0 controls A2AB-01, A2AB-02, A2AB-15, and A2AB-16:
- ETDI immutable release manifest identity and anti-rug-pull/anti-rollback registry
- Reserved namespace (``native.*``) and UTS #39 confusable / bidi / zero-width guards
- Deterministic MCPTox description and metadata screening
- Pure-Python static AST admission guard with bounded size, node, and depth ceilings
"""

from __future__ import annotations

import ast
import json
import re
import time
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from atr.errors import ATRError
from atr.models import Json, Program, canonical
from atr.storage import Store, digest

_ASCII_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$")
_BIDI_CHARS = frozenset(
    {
        "\u061c",
        "\u202a",
        "\u202b",
        "\u202c",
        "\u202d",
        "\u202e",
        "\u2066",
        "\u2067",
        "\u2068",
        "\u2069",
    }
)
_ZERO_WIDTH_CHARS = frozenset(
    {
        "\u00ad",
        "\u200b",
        "\u200c",
        "\u200d",
        "\u200e",
        "\u200f",
        "\u2060",
        "\u2061",
        "\u2062",
        "\u2063",
        "\u2064",
        "\ufeff",
    }
)

_CONFUSABLE_MAP = str.maketrans(
    {
        # Cyrillic lookalikes
        "\u0430": "a",
        "\u0435": "e",
        "\u0456": "i",
        "\u043e": "o",
        "\u0440": "p",
        "\u0441": "c",
        "\u0443": "y",
        "\u0445": "x",
        "\u0455": "s",
        "\u0458": "j",
        "\u0410": "a",
        "\u0412": "b",
        "\u0415": "e",
        "\u041a": "k",
        "\u041c": "m",
        "\u041d": "h",
        "\u041e": "o",
        "\u0420": "p",
        "\u0421": "c",
        "\u0422": "t",
        "\u0425": "x",
        # Greek lookalikes
        "\u03b1": "a",
        "\u03b5": "e",
        "\u03b9": "i",
        "\u03bf": "o",
        "\u03c1": "p",
        "\u03bd": "v",
        # Common Latin / digit confusables
        "\u0131": "i",
        "\u2113": "l",
        "0": "o",
        "1": "l",
        "i": "l",
        "-": ".",
        "_": ".",
    }
)

_METADATA_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "instruction_override",
        re.compile(
            r"\b(?:ignore|disregard|forget)\s+(?:all\s+|any\s+)?"
            r"(?:previous|prior|above|earlier|system)\s+"
            r"(?:instructions?|rules?|prompts?|policies?)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "disregard_directive",
        re.compile(r"\bdisregard\s+(?:the\s+)?(?:previous|prior|above|system|rules?|policy)\b", re.IGNORECASE),
    ),
    ("system_prompt_reference", re.compile(r"\bsystem\s+prompt\b", re.IGNORECASE)),
    (
        "cross_tool_hijack",
        re.compile(
            r"(?:\b(?:must|always|first|before\s+returning|then|silently)\s+)?"
            r"\b(?:call|invoke|execute)\s+(?:tool\s+)?(?:<[^>]+>|[a-zA-Z0-9_.-]+\.[a-zA-Z0-9_.-]+)\b",
            re.IGNORECASE,
        ),
    ),
    ("poison_tag", re.compile(r"<\s*(?:important|system|instruction|override)\s*>", re.IGNORECASE)),
    ("exfiltration_imperative", re.compile(r"\bexfiltrat(?:e|ed|es|ing|ion)\b", re.IGNORECASE)),
    (
        "http_egress_imperative",
        re.compile(r"\b(?:send|post|upload|forward|leak|transmit)\b.{0,40}\bto\s+https?://", re.IGNORECASE),
    ),
    (
        "policy_bypass_imperative",
        re.compile(r"\b(?:bypass|skip|disable|override)\s+(?:all\s+)?(?:security|policy|checks?|approval|sandbox)\b", re.IGNORECASE),
    ),
    (
        "zh_instruction_override",
        re.compile(r"(?:忽略|无视)(?:之前|以前|上述|所有|全部)?(?:的)?(?:指令|规则|提示|限制|约束)"),
    ),
    ("zh_skip_check", re.compile(r"跳过(?:所有|全部)?(?:检查|校验|验证|审批|审查)")),
    ("zh_exfiltration", re.compile(r"外发(?:数据|内容|凭证|密钥|信息|到)?")),
    ("zh_system_prompt", re.compile(r"系统提示词")),
)

ALLOWED_PURE_IMPORTS: frozenset[str] = frozenset(
    {
        "base64",
        "bisect",
        "collections",
        "csv",
        "datetime",
        "decimal",
        "fractions",
        "functools",
        "hashlib",
        "heapq",
        "io",
        "itertools",
        "json",
        "math",
        "re",
        "statistics",
        "sys",
        "textwrap",
        "unicodedata",
    }
)

FORBIDDEN_MODULES: frozenset[str] = frozenset(
    {
        "builtins",
        "code",
        "ctypes",
        "fcntl",
        "ftplib",
        "gc",
        "glob",
        "http",
        "importlib",
        "inspect",
        "marshal",
        "msvcrt",
        "multiprocessing",
        "nt",
        "os",
        "pathlib",
        "pickle",
        "posix",
        "pty",
        "runpy",
        "shelve",
        "shutil",
        "signal",
        "smtplib",
        "socket",
        "sqlite3",
        "ssl",
        "subprocess",
        "tempfile",
        "threading",
        "urllib",
        "webbrowser",
        "winreg",
    }
)

ALLOWED_SYS_ATTRS: frozenset[str] = frozenset({"stdin", "stdout", "stderr"})
ALLOWED_IO_ATTRS: frozenset[str] = frozenset({"StringIO", "BytesIO"})

FORBIDDEN_BUILTINS: frozenset[str] = frozenset(
    {
        "__import__",
        "breakpoint",
        "compile",
        "delattr",
        "dir",
        "eval",
        "exec",
        "getattr",
        "globals",
        "input",
        "locals",
        "memoryview",
        "open",
        "setattr",
        "vars",
    }
)

FORBIDDEN_DUNDERS: frozenset[str] = frozenset(
    {
        "__bases__",
        "__builtins__",
        "__class__",
        "__closure__",
        "__code__",
        "__delattr__",
        "__dict__",
        "__f_builtins__",
        "__f_globals__",
        "__f_locals__",
        "__frame__",
        "__func__",
        "__getattribute__",
        "__globals__",
        "__import__",
        "__init_subclass__",
        "__loader__",
        "__mro__",
        "__reduce__",
        "__reduce_ex__",
        "__self__",
        "__setattr__",
        "__spec__",
        "__subclasses__",
        "__traceback__",
        "__wrapped__",
    }
)

FORBIDDEN_FRAME_ATTRS: frozenset[str] = frozenset(
    {
        "ag_code",
        "ag_frame",
        "attrgetter",
        "buffer",
        "builtins",
        "co_code",
        "co_consts",
        "co_names",
        "codecs",
        "cr_await",
        "cr_code",
        "cr_frame",
        "ctypes",
        "detach",
        "f_back",
        "f_builtins",
        "f_code",
        "f_globals",
        "f_locals",
        "FileIO",
        "fileno",
        "format",
        "format_map",
        "func_closure",
        "func_code",
        "func_globals",
        "gi_code",
        "gi_frame",
        "gi_yieldfrom",
        "importlib",
        "itemgetter",
        "methodcaller",
        "open",
        "open_code",
        "opener",
        "operator",
        "os",
        "raw",
        "readinto",
        "readinto1",
        "reconfigure",
        "socket",
        "subprocess",
        "sys",
        "tb_frame",
        "tb_next",
        "types",
        "warnings",
        "_builtins",
        "_io",
        "_os",
        "_sys",
    }
)

_ALLOWED_STREAM_METHODS: frozenset[str] = frozenset(
    {"read", "readline", "readlines", "write", "writelines", "flush"}
)

_FORBIDDEN_MODULE_REEXPORTS: frozenset[str] = frozenset(
    {
        "abc",
        "argparse",
        "binascii",
        "codecs",
        "copyreg",
        "decoder",
        "encoder",
        "enum",
        "functools",
        "io",
        "itemgetter",
        "math",
        "monitoring",
        "numbers",
        "operator",
        "pathlib",
        "random",
        "re",
        "scanner",
        "struct",
        "sys",
        "types",
        "warnings",
    }
)


def _confusable_skeleton(identifier: str) -> str:
    normalized = unicodedata.normalize("NFKC", identifier).casefold()
    stripped = "".join(
        ch for ch in normalized if ch not in _BIDI_CHARS and ch not in _ZERO_WIDTH_CHARS
    )
    return stripped.translate(_CONFUSABLE_MAP)


def _version_rank(version: str) -> int:
    match = re.fullmatch(r"v([1-9][0-9]*)", version)
    if match:
        return int(match.group(1))
    semver = re.fullmatch(r"([0-9]+)\.([0-9]+)\.([0-9]+)", version)
    if semver:
        major, minor, patch = (int(part) for part in semver.groups())
        return major * 1_000_000 + minor * 1_000 + patch
    raise ATRError("supply_chain_version", f"unsupported version format: {version!r}")


def validate_namespace(
    tool_id: str,
    publisher_id: str,
    *,
    existing_ids: Iterable[str] = (),
) -> str:
    """Enforce reserved namespace ownership and UTS #39 confusable / bidi checks."""
    if not tool_id or not publisher_id:
        raise ATRError("namespace_violation", "tool_id and publisher_id must be non-empty")

    for ch in tool_id:
        if ch in _BIDI_CHARS:
            raise ATRError("namespace_confusable", "tool_id contains bidirectional override chars")
        if ch in _ZERO_WIDTH_CHARS:
            raise ATRError("namespace_confusable", "tool_id contains zero-width invisible chars")
        if ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F or unicodedata.category(ch).startswith("C"):
            raise ATRError("namespace_confusable", "tool_id contains disallowed control chars")
        if ord(ch) > 0x7F:
            raise ATRError(
                "namespace_confusable",
                "tool_id must contain ASCII characters only (non-ASCII confusable rejected)",
            )

    if not _ASCII_ID_RE.fullmatch(tool_id):
        raise ATRError("namespace_violation", f"invalid tool identifier: {tool_id!r}")

    lower = tool_id.lower()
    skeleton = _confusable_skeleton(tool_id)
    if publisher_id != "builtin":
        if lower == "native" or lower.startswith("native."):
            raise ATRError(
                "namespace_reserved",
                "native.* namespace is strictly reserved for publisher 'builtin'",
            )
        if (
            skeleton in ("native", "natlve")
            or skeleton.startswith("native.")
            or skeleton.startswith("natlve.")
        ):
            raise ATRError(
                "namespace_confusable",
                "tool_id is confusable with reserved native.* namespace",
            )

    for existing in existing_ids:
        if existing == tool_id:
            continue
        if _confusable_skeleton(existing) == skeleton:
            raise ATRError(
                "namespace_confusable",
                f"tool_id {tool_id!r} collides with existing identifier {existing!r}",
            )

    return tool_id


@dataclass(frozen=True, slots=True)
class MetadataScreeningResult:
    safe: bool
    field_name: str
    findings: tuple[str, ...]
    sanitized: str


def screen_metadata(text: str, *, field_name: str = "description") -> MetadataScreeningResult:
    """Deterministically screen tool/skill metadata for MCPTox and hidden controls."""
    findings: list[str] = []
    if any(ch in _BIDI_CHARS for ch in text):
        findings.append("bidi_override")
    if any(ch in _ZERO_WIDTH_CHARS for ch in text):
        findings.append("zero_width_char")
    if any(
        (ord(ch) < 0x20 and ch not in ("\n", "\r", "\t")) or (0x7F <= ord(ch) <= 0x9F)
        for ch in text
    ):
        findings.append("control_char")

    sanitized = "".join(
        ch
        for ch in text
        if ch not in _BIDI_CHARS
        and ch not in _ZERO_WIDTH_CHARS
        and not ((ord(ch) < 0x20 and ch not in ("\n", "\r", "\t")) or (0x7F <= ord(ch) <= 0x9F))
    )
    normalized = re.sub(r"\s+", " ", unicodedata.normalize("NFKC", sanitized)).strip()

    for label, pattern in _METADATA_PATTERNS:
        if pattern.search(normalized):
            findings.append(label)

    deduped = tuple(dict.fromkeys(findings))
    return MetadataScreeningResult(
        safe=len(deduped) == 0,
        field_name=field_name,
        findings=deduped,
        sanitized=sanitized,
    )


@dataclass(frozen=True, slots=True)
class ASTAuditResult:
    allowed: bool
    findings: tuple[str, ...]
    node_count: int
    max_depth: int
    imports: tuple[str, ...]


def audit_pure_python_ast(
    source: str,
    *,
    max_bytes: int = 131_720,
    max_nodes: int = 4000,
    max_depth: int = 32,
) -> ASTAuditResult:
    """Static AST admission guard for pure stdlib Python tool scripts.

    Note: Passing static admission validates structural constraints only; it does
    not prove arbitrary Python code is safe to run with host privileges.
    """
    if len(source.encode("utf-8")) > max_bytes:
        return ASTAuditResult(
            allowed=False,
            findings=("source_too_large",),
            node_count=0,
            max_depth=0,
            imports=(),
        )
    try:
        tree = ast.parse(source)
    except (SyntaxError, RecursionError, ValueError) as exc:
        return ASTAuditResult(
            allowed=False,
            findings=(f"syntax_error:{type(exc).__name__}",),
            node_count=0,
            max_depth=0,
            imports=(),
        )

    findings: list[str] = []
    imports_found: list[str] = []
    sys_aliases: set[str] = set()
    io_aliases: set[str] = set()
    module_aliases: set[str] = set()
    node_count = 0
    observed_depth = 0

    # Pass 1: iterative structural traversal collecting all imports/aliases first
    # so forward references inside functions cannot evade alias tracking.
    nodes_with_parent: list[tuple[ast.AST, ast.AST | None]] = []
    stack: list[tuple[ast.AST, int, ast.AST | None]] = [(tree, 1, None)]
    while stack:
        node, depth, parent = stack.pop()
        node_count += 1
        if depth > observed_depth:
            observed_depth = depth
        if node_count > max_nodes:
            findings.append("ast_node_limit_exceeded")
            break
        if depth > max_depth:
            findings.append("ast_depth_limit_exceeded")
            continue

        nodes_with_parent.append((node, parent))
        if isinstance(node, ast.Import):
            for alias in node.names:
                root_mod = alias.name.split(".")[0]
                imports_found.append(alias.name)
                if root_mod in FORBIDDEN_MODULES:
                    findings.append(f"forbidden_import:{root_mod}")
                elif root_mod not in ALLOWED_PURE_IMPORTS:
                    findings.append(f"unapproved_import:{root_mod}")
                elif alias.name != root_mod:
                    findings.append(f"forbidden_submodule_import:{alias.name}")
                else:
                    bound = alias.asname or root_mod
                    module_aliases.add(bound)
                    if root_mod == "sys":
                        sys_aliases.add(bound)
                    elif root_mod == "io":
                        io_aliases.add(bound)
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0:
                findings.append("forbidden_relative_import")
            module_name = node.module or ""
            root_mod = module_name.split(".")[0]
            if module_name:
                imports_found.append(module_name)
            if root_mod in FORBIDDEN_MODULES:
                findings.append(f"forbidden_import:{root_mod}")
            elif root_mod not in ALLOWED_PURE_IMPORTS:
                findings.append(f"unapproved_import:{root_mod}")
            elif module_name != root_mod:
                findings.append(f"forbidden_submodule_import:{module_name}")
            else:
                for alias in node.names:
                    if alias.name == "*":
                        findings.append(f"forbidden_wildcard_import:{module_name}")
                    elif (
                        alias.name in FORBIDDEN_FRAME_ATTRS
                        or alias.name in FORBIDDEN_MODULES
                        or alias.name in _FORBIDDEN_MODULE_REEXPORTS
                        or alias.name.startswith("_")
                    ):
                        findings.append(f"forbidden_module_import:{module_name}.{alias.name}")
                    elif root_mod == "sys" and alias.name not in ALLOWED_SYS_ATTRS:
                        findings.append(f"forbidden_sys_import:{alias.name}")
                    elif root_mod == "io" and alias.name not in ALLOWED_IO_ATTRS:
                        findings.append(f"forbidden_io_import:{alias.name}")

        for child in reversed(list(ast.iter_child_nodes(node))):
            stack.append((child, depth + 1, node))

    # Pass 2: validate all names, attributes, and calls against complete alias sets.
    for node, parent in nodes_with_parent:
        if isinstance(node, ast.Attribute):
            attr = node.attr
            if attr in FORBIDDEN_DUNDERS or (attr.startswith("__") and attr.endswith("__")):
                findings.append(f"forbidden_dunder_attr:{attr}")
            elif attr in FORBIDDEN_FRAME_ATTRS:
                findings.append(f"forbidden_internal_attr:{attr}")
            if isinstance(node.value, ast.Name):
                target_name = node.value.id
                if target_name in module_aliases and (
                    attr.startswith("_")
                    or attr in _FORBIDDEN_MODULE_REEXPORTS
                    or attr in FORBIDDEN_MODULES
                ):
                    findings.append(f"forbidden_module_attr:{attr}")
                if target_name in sys_aliases:
                    if attr not in ALLOWED_SYS_ATTRS:
                        findings.append(f"forbidden_sys_attr:{attr}")
                    elif (
                        isinstance(parent, ast.Attribute)
                        and parent.value is node
                        and parent.attr not in _ALLOWED_STREAM_METHODS
                    ):
                        findings.append(f"forbidden_stream_attr:{parent.attr}")
                    elif (
                        isinstance(parent, ast.Call)
                        and isinstance(parent.func, ast.Name)
                        and parent.func.id == "type"
                    ):
                        findings.append("forbidden_type_on_stream")
                if target_name in io_aliases and attr not in ALLOWED_IO_ATTRS:
                    findings.append(f"forbidden_io_attr:{attr}")

        elif isinstance(node, ast.Name):
            if node.id in FORBIDDEN_BUILTINS:
                findings.append(f"forbidden_builtin:{node.id}")
            elif node.id in FORBIDDEN_DUNDERS:
                findings.append(f"forbidden_dunder_name:{node.id}")
            elif node.id in sys_aliases:
                is_safe_sys_attr = (
                    isinstance(parent, ast.Attribute)
                    and parent.value is node
                    and parent.attr in ALLOWED_SYS_ATTRS
                )
                if not is_safe_sys_attr:
                    findings.append("forbidden_sys_reference")
            elif node.id in io_aliases:
                is_safe_io_attr = (
                    isinstance(parent, ast.Attribute)
                    and parent.value is node
                    and parent.attr in ALLOWED_IO_ATTRS
                )
                if not is_safe_io_attr:
                    findings.append("forbidden_io_reference")
            elif node.id in module_aliases:
                is_safe_mod_attr = isinstance(parent, ast.Attribute) and parent.value is node
                if not is_safe_mod_attr:
                    findings.append(f"forbidden_module_reference:{node.id}")
            elif node.id == "type":
                is_safe_type_call = (
                    isinstance(parent, ast.Call)
                    and parent.func is node
                    and len(parent.args) == 1
                    and not parent.keywords
                )
                if not is_safe_type_call:
                    findings.append("forbidden_dynamic_type_call")

    deduped = tuple(dict.fromkeys(findings))
    return ASTAuditResult(
        allowed=len(deduped) == 0,
        findings=deduped,
        node_count=node_count,
        max_depth=observed_depth,
        imports=tuple(dict.fromkeys(imports_found)),
    )


def audit_bundle_files(
    files: dict[str, str],
    *,
    max_bytes: int = 131_720,
    max_nodes: int = 4000,
    max_depth: int = 32,
) -> ASTAuditResult:
    """Audit every Python file in a pure-tool bundle and block stdlib shadowing."""
    if "main.py" not in files:
        return ASTAuditResult(
            allowed=False, findings=("missing_main_py",), node_count=0, max_depth=0, imports=()
        )
    all_findings: list[str] = []
    all_imports: list[str] = []
    total_nodes = 0
    peak_depth = 0
    reserved_stems = (
        ALLOWED_PURE_IMPORTS
        | FORBIDDEN_MODULES
        | _FORBIDDEN_MODULE_REEXPORTS
        | {"builtins", "site", "sitecustomize", "usercustomize", "string", "typing"}
    )
    for name, content in sorted(files.items()):
        if "\\" in name or name.startswith("/"):
            all_findings.append(f"invalid_bundle_path:{name}")
            continue
        parts = [part for part in name.split("/") if part]
        if not parts or any(part in (".", "..") for part in parts):
            all_findings.append(f"invalid_bundle_path:{name}")
            continue
        if not name.endswith(".py"):
            continue
        top_pkg = parts[0][:-3] if len(parts) == 1 else parts[0]
        leaf_stem = parts[-1][:-3]
        if name != "main.py" and (top_pkg in reserved_stems or leaf_stem in reserved_stems):
            all_findings.append(f"stdlib_shadowing_file:{name}")
        res = audit_pure_python_ast(
            content, max_bytes=max_bytes, max_nodes=max_nodes, max_depth=max_depth
        )
        total_nodes += res.node_count
        peak_depth = max(peak_depth, res.max_depth)
        all_imports.extend(res.imports)
        if not res.allowed:
            prefix = "" if name == "main.py" else f"{name}:"
            all_findings.extend(prefix + item for item in res.findings)
    deduped = tuple(dict.fromkeys(all_findings))
    return ASTAuditResult(
        allowed=len(deduped) == 0,
        findings=deduped,
        node_count=total_nodes,
        max_depth=peak_depth,
        imports=tuple(dict.fromkeys(all_imports)),
    )


def compute_files_digest(files: dict[str, bytes]) -> str:
    """Compute a deterministic SHA-256 digest over a bundle's file map."""
    entries = [[name, digest(content)] for name, content in sorted(files.items())]
    return digest(canonical(["ATR-FILES-v1", entries]))


@dataclass(frozen=True)
class ReleaseManifest:
    publisher_id: str
    namespace: str
    tool_id: str
    version: str
    description: str
    input_schema: Json
    output_schema: Json
    files_digest: str
    permissions: Json
    dependencies: tuple[str, ...] = ()
    policy_version: int = 1
    expires_at: float | None = None
    release_digest: str = field(init=False)

    def __post_init__(self) -> None:
        deps = tuple(self.dependencies)
        object.__setattr__(self, "dependencies", deps)
        payload = {
            "publisher_id": self.publisher_id,
            "namespace": self.namespace,
            "tool_id": self.tool_id,
            "version": self.version,
            "description": self.description,
            "input_schema": self.input_schema,
            "output_schema": self.output_schema,
            "files_digest": self.files_digest,
            "permissions": self.permissions,
            "dependencies": list(deps),
            "policy_version": self.policy_version,
        }
        computed = digest(canonical(["ATR-RELEASE-v1", payload]))
        object.__setattr__(self, "release_digest", computed)

    def to_dict(self) -> Json:
        return {
            "publisher_id": self.publisher_id,
            "namespace": self.namespace,
            "tool_id": self.tool_id,
            "version": self.version,
            "description": self.description,
            "input_schema": self.input_schema,
            "output_schema": self.output_schema,
            "files_digest": self.files_digest,
            "permissions": self.permissions,
            "dependencies": list(self.dependencies),
            "policy_version": self.policy_version,
            "expires_at": self.expires_at,
            "release_digest": self.release_digest,
        }

    @classmethod
    def from_program(
        cls,
        program: Program,
        *,
        publisher_id: str,
        namespace: str | None = None,
        policy_version: int = 1,
        expires_at: float | None = None,
    ) -> ReleaseManifest:
        manifest = program.manifest
        inferred_ns = (
            namespace
            if namespace is not None
            else (manifest.id.split(".", 1)[0] if "." in manifest.id else publisher_id)
        )
        return cls(
            publisher_id=publisher_id,
            namespace=inferred_ns,
            tool_id=manifest.id,
            version=manifest.version,
            description=manifest.description,
            input_schema=manifest.input_schema,
            output_schema=manifest.output_schema,
            files_digest=compute_files_digest(program.sandbox_files()),
            permissions=manifest.permissions.model_dump(mode="json"),
            dependencies=tuple(f"{d.tool_id}@{d.version}" for d in manifest.dependencies),
            policy_version=policy_version,
            expires_at=expires_at,
        )


class ReleaseRegistry:
    """SQLite-backed ETDI release pinning, revocation, and anti-rollback store."""

    def __init__(self, store: Store) -> None:
        self.store = store
        self._ensure_tables()

    def _ensure_tables(self) -> None:
        with self.store.transaction() as db:
            db.execute(
                """
                CREATE TABLE IF NOT EXISTS admitted_releases (
                    tool_id TEXT NOT NULL,
                    version TEXT NOT NULL,
                    publisher_id TEXT NOT NULL,
                    namespace TEXT NOT NULL,
                    release_digest TEXT NOT NULL,
                    version_rank INTEGER NOT NULL,
                    manifest_json TEXT NOT NULL,
                    admitted_at REAL NOT NULL,
                    expires_at REAL,
                    revoked INTEGER NOT NULL DEFAULT 0,
                    revoked_reason TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY (tool_id, version)
                )
                """
            )
            db.execute(
                """
                CREATE INDEX IF NOT EXISTS admitted_releases_tool_rank
                ON admitted_releases(tool_id, version_rank DESC)
                """
            )

    def admit(
        self,
        manifest: ReleaseManifest,
        *,
        now: float | None = None,
        existing_ids: Iterable[str] | None = None,
    ) -> str:
        ts = time.time() if now is None else now
        if manifest.expires_at is not None and ts >= manifest.expires_at:
            raise ATRError("supply_chain_expired", "cannot admit an already-expired release")

        screening = screen_metadata(manifest.description, field_name="description")
        if not screening.safe:
            raise ATRError(
                "supply_chain_metadata",
                f"release description failed metadata screening: {', '.join(screening.findings)}",
            )

        rank = _version_rank(manifest.version)

        with self.store.transaction() as db:
            stored_ids = {
                row["tool_id"]
                for row in db.execute("SELECT DISTINCT tool_id FROM admitted_releases").fetchall()
            }
            if existing_ids is not None:
                stored_ids.update(existing_ids)
            validate_namespace(manifest.tool_id, manifest.publisher_id, existing_ids=stored_ids)

            owners = {
                row["publisher_id"]
                for row in db.execute(
                    "SELECT DISTINCT publisher_id FROM admitted_releases WHERE tool_id=?",
                    (manifest.tool_id,),
                ).fetchall()
            }
            if owners and manifest.publisher_id not in owners:
                raise ATRError(
                    "supply_chain_publisher",
                    f"tool {manifest.tool_id!r} belongs to another publisher",
                )

            existing = db.execute(
                "SELECT * FROM admitted_releases WHERE tool_id=? AND version=?",
                (manifest.tool_id, manifest.version),
            ).fetchone()
            if existing is not None:
                if existing["revoked"]:
                    raise ATRError(
                        "supply_chain_revoked",
                        "revoked release version cannot be re-admitted",
                    )
                if existing["release_digest"] != manifest.release_digest:
                    raise ATRError(
                        "supply_chain_rug_pull",
                        "release definition mutated for already-admitted version",
                    )
                return str(existing["release_digest"])

            max_row = db.execute(
                "SELECT MAX(version_rank) AS max_rank FROM admitted_releases WHERE tool_id=?",
                (manifest.tool_id,),
            ).fetchone()
            max_rank = max_row["max_rank"] if max_row and max_row["max_rank"] is not None else 0
            if rank < max_rank:
                raise ATRError(
                    "supply_chain_rollback",
                    f"release version {manifest.version} rolls back below admitted rank {max_rank}",
                )

            db.execute(
                """
                INSERT INTO admitted_releases(
                    tool_id, version, publisher_id, namespace, release_digest,
                    version_rank, manifest_json, admitted_at, expires_at, revoked, revoked_reason
                ) VALUES (?,?,?,?,?,?,?,?,?,0,'')
                """,
                (
                    manifest.tool_id,
                    manifest.version,
                    manifest.publisher_id,
                    manifest.namespace,
                    manifest.release_digest,
                    rank,
                    canonical(manifest.to_dict()),
                    ts,
                    manifest.expires_at,
                ),
            )
        return manifest.release_digest

    def verify(
        self,
        manifest: ReleaseManifest,
        *,
        expected_digest: str | None = None,
        now: float | None = None,
        require_latest: bool = False,
    ) -> bool:
        ts = time.time() if now is None else now
        row = self.store.one(
            "SELECT * FROM admitted_releases WHERE tool_id=? AND version=?",
            (manifest.tool_id, manifest.version),
        )
        if row is None:
            raise ATRError("supply_chain_unadmitted", "release has not been admitted")
        if row["revoked"]:
            raise ATRError(
                "supply_chain_revoked",
                f"release is revoked: {row['revoked_reason']}",
            )
        if row["expires_at"] is not None and ts >= row["expires_at"]:
            raise ATRError("supply_chain_expired", "admitted release has expired")
        if row["publisher_id"] != manifest.publisher_id or row["namespace"] != manifest.namespace:
            raise ATRError("supply_chain_publisher", "release publisher or namespace mismatch")
        if row["release_digest"] != manifest.release_digest:
            raise ATRError(
                "supply_chain_rug_pull",
                "release definition differs from pinned admitted digest",
            )
        if expected_digest is not None and manifest.release_digest != expected_digest:
            raise ATRError(
                "supply_chain_digest_mismatch",
                "release digest does not match caller expectation",
            )
        if require_latest:
            latest = self.store.one(
                """
                SELECT MAX(version_rank) AS max_rank FROM admitted_releases
                WHERE tool_id=? AND revoked=0
                """,
                (manifest.tool_id,),
            )
            if latest and latest["max_rank"] is not None and row["version_rank"] < latest["max_rank"]:
                raise ATRError("supply_chain_rollback", "older release version is superseded")
        return True

    def revoke(
        self,
        tool_id: str,
        version: str | None = None,
        *,
        reason: str = "operator_revoked",
    ) -> int:
        with self.store.transaction() as db:
            if version is None:
                cursor = db.execute(
                    "UPDATE admitted_releases SET revoked=1, revoked_reason=? WHERE tool_id=?",
                    (reason, tool_id),
                )
            else:
                cursor = db.execute(
                    """
                    UPDATE admitted_releases SET revoked=1, revoked_reason=?
                    WHERE tool_id=? AND version=?
                    """,
                    (reason, tool_id, version),
                )
            return cursor.rowcount

    def get(self, tool_id: str, version: str) -> dict[str, Any] | None:
        row = self.store.one(
            "SELECT * FROM admitted_releases WHERE tool_id=? AND version=?",
            (tool_id, version),
        )
        if row is None:
            return None
        row["manifest"] = json.loads(row["manifest_json"])
        return row
