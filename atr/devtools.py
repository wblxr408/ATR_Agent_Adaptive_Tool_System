"""Read-only development tools for host-approved workspace files."""

from __future__ import annotations

import csv
import io
import os
import stat
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path, PureWindowsPath
from typing import Any, TextIO

from atr.errors import ATRError
from atr.policy import Policy
from atr.security.projection import EnhancedRedactor

DEV_OPERATIONS = (
    "repo.symbol",
    "repo.impact",
    "repo.diff",
    "test.diagnose",
    "build.diagnose",
    "log.analyze",
    "context.retrieve",
)

_MAX_LINE = 65536
_MAX_SOURCE = 2097152
_MAX_TOTAL_BYTES = 2**33
_MAX_FILES = 2048
_PAGE_CHARS = 16384


def _read_grants(workspace: Path, grants: Sequence[str], names: list[str]) -> dict[str, Path]:
    if not names or len(names) > _MAX_FILES:
        raise ATRError("input_limit", "Select a bounded set of files")
    if isinstance(grants, str):
        raise ATRError("permission_denied", "Expected a list of explicit file grants")
    granted = {name.replace("\\", "/") for name in grants if isinstance(name, str)}
    policy = Policy(read_paths=sorted(granted))
    result: dict[str, Path] = {}
    for raw in names:
        name = raw.replace("\\", "/")
        if (
            name not in granted
            or ":" in name
            or "\x00" in name
            or len(name) > 1024
            or PureWindowsPath(name).anchor
            or name in result
            or any(
                p in {"", ".", ".."} or p.endswith((" ", ".")) or PureWindowsPath(p).is_reserved()
                for p in name.split("/")
            )
        ):
            raise ATRError("permission_denied", "Path outside explicit read scope")
        result[name] = policy.readable_path(workspace, name)
    return result


def _version(st: os.stat_result) -> tuple[int, ...]:
    # Windows lstat and fstat disagree about the deprecated st_ctime value.
    stamp = st.st_birthtime_ns if os.name == "nt" else st.st_ctime_ns
    return st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size, stamp


def _check_header(stream: TextIO, extension: str) -> None:
    # Raw line readers cannot reliably censor individual CSV cells (quoted records
    # may span lines). Retain the table projection path for protected columns.
    text = stream.read(_MAX_LINE + 1)
    stream.seek(0)
    rows = csv.reader(
        io.StringIO(text), delimiter="," if extension == ".csv" else "\t", strict=True
    )
    try:
        header = next(rows, [])
    except csv.Error as exc:
        raise ATRError("permission_denied", "Ambiguous table header") from exc
    if not header or (len(text) > _MAX_LINE and rows.line_num >= len(text.splitlines())):
        raise ATRError("permission_denied", "Invalid table header")
    probe = dict.fromkeys(header, "field")
    if EnhancedRedactor().data(probe) != probe:
        raise ATRError("permission_denied", "Protected table requires field-aware reading")


@contextmanager
def _read(path: Path, version: tuple[int, ...]) -> Iterator[TextIO]:
    # Recheck the opened handle, not just the name validated before opening it.
    with path.open(encoding="utf-8-sig") as stream:
        if _version(os.fstat(stream.fileno())) != version:
            raise ATRError("source_changed", "Source replaced before opening")
        if path.suffix.lower() in (".csv", ".tsv"):
            _check_header(stream, path.suffix.lower())
        yield stream
        if _version(os.fstat(stream.fileno())) != version:
            raise ATRError("source_changed", "Input changed while reading")


def _bounded_lines(stream: TextIO) -> Iterator[tuple[int, str, bool]]:
    """Consume a long physical line once and preserve its original evidence index."""
    number = 0
    private = False
    while line := stream.readline(_MAX_LINE + 1):
        number += 1
        clipped = len(line) > _MAX_LINE
        if clipped:
            tail = line
            while tail and not tail.endswith("\n"):
                tail = stream.readline(_MAX_LINE + 1)
        if "\x00" in line:
            raise ATRError("invalid_encoding", "Only UTF-8 text is accepted")
        if "-----BEGIN " in line and "PRIVATE KEY-----" in line:
            private = True
        if private:
            if "-----END " in line and "PRIVATE KEY-----" in line:
                private = False
            line = "[REDACTED]"
        yield number, line[:_MAX_LINE].rstrip("\n"), clipped


def _int(value: Any, low: int, high: int) -> int:
    if type(value) is not int or value < low or value > high:
        raise ATRError("invalid_input", "Invalid numeric argument")
    return value


def _page(
    name: str, lines: Iterator[tuple[int, str, bool]], inputs: dict[str, Any], limit: int
) -> dict[str, Any]:
    start = _int(inputs.get("start_line", 1), 1, 2**32)
    end = _int(inputs.get("end_line", start + limit - 1), start, 2**33)
    buf: list[str] = []
    capacity = _PAGE_CHARS
    next_line = None
    incomplete = False
    for number, line, clipped in lines:
        if number < start:
            continue
        if number > end:
            break
        if len(buf) >= limit or (buf and len(line) > capacity):
            next_line = number
            break
        if clipped or len(line) > capacity:
            incomplete = True
        buf.append(line[:capacity])
        capacity -= len(line) + 1
    return {
        "path": name,
        "start_line": start,
        "end_line": start + len(buf) - 1,
        "text": "\n".join(buf),
        "next_line": next_line,
        "truncated": incomplete or next_line is not None,
    }


def _source_files(
    files: dict[str, Path], versions: dict[str, tuple[int, ...]]
) -> Iterator[tuple[str, str]]:
    for name, path in files.items():
        if versions[name][3] > _MAX_SOURCE:
            raise ATRError("input_limit", "Source too large for structural analysis")
        with _read(path, versions[name]) as stream:
            text = stream.read(_MAX_SOURCE + 1)
            if len(text) > _MAX_SOURCE:
                raise ATRError("input_limit", "Source size exceeded bound")
            yield name, text


def _dispatch(
    operation: str,
    inputs: dict[str, Any],
    files: dict[str, Path],
    versions: dict[str, tuple[int, ...]],
    limit: int,
) -> dict[str, Any]:
    if operation == "context.retrieve":
        if len(files) != 1:
            raise ATRError("invalid_input", "Select one evidence file")
        name, path = next(iter(files.items()))
        with _read(path, versions[name]) as stream:
            return _page(name, _bounded_lines(stream), inputs, limit)
    if operation.startswith("repo."):
        from atr.devtools_code import compare, symbols

        sources = _source_files(files, versions)
        if operation == "repo.diff":
            if len(files) not in (1, 2):
                raise ATRError("invalid_input", "Expected patch or two files")
            return compare(list(sources), limit)
        target = inputs.get("symbol")
        if not isinstance(target, str) or not target or len(target) > 512:
            raise ATRError("invalid_input", "Expected symbol name")
        return symbols(sources, target, limit, impact=operation == "repo.impact")
    from atr.devtools_diagnostics import Diagnostics

    exit_code = inputs.get("exit_code")
    if exit_code is not None:
        exit_code = _int(exit_code, -(2**31), 2**32 - 1)
    diagnostics = Diagnostics(operation, limit)
    for name, path in files.items():
        with _read(path, versions[name]) as stream:
            diagnostics.add(name, _bounded_lines(stream))
    return diagnostics.report(exit_code)


def run_devtool(
    operation: str,
    inputs: dict[str, Any],
    *,
    workspace: Path,
    allowed_paths: Sequence[str],
) -> dict[str, Any]:
    """Inspect explicit host grants. Never run tests, commands, or user code."""
    try:
        if operation not in DEV_OPERATIONS:
            raise ATRError("unsupported_operation", "Unknown development operation")
        names = inputs.get("paths", list(allowed_paths))
        if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
            raise ATRError("invalid_input", "Expected paths")
        limit = _int(inputs.get("limit", 20), 1, 100)
        files = _read_grants(workspace, allowed_paths, names)
        versions = {}
        size = 0
        for name, path in files.items():
            meta = path.lstat()
            if not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1:
                raise ATRError("permission_denied", "Requires a regular unlinked file")
            versions[name] = _version(meta)
            size += meta.st_size
        if size > _MAX_TOTAL_BYTES:
            raise ATRError("input_limit", "Input exceeds reading budget")
        output = _dispatch(operation, inputs, files, versions, limit)
        if any(_version(path.lstat()) != versions[name] for name, path in files.items()):
            raise ATRError("source_changed", "Input changed while reading")
        return {
            "status": "succeeded",
            "operation": operation,
            "output_trust": "untrusted",
            "output": EnhancedRedactor().data(output),
        }
    except ATRError as exc:
        code = exc.code
    except UnicodeError:
        code = "invalid_encoding"
    except (OSError, RuntimeError):
        code = "source_unavailable"
    except (TypeError, ValueError, OverflowError):
        code = "invalid_input"
    return {"status": "failed", "operation": operation, "error": code}
