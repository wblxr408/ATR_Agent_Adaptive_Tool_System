"""Streaming diagnostics for pytest, compiler output and text or JSONL logs."""

from __future__ import annotations

import json
import re
from collections import Counter, defaultdict, deque
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

_ANSI = re.compile(r"\x1b\[[0-9;?]*[a-zA-Z]")
_EXIT = re.compile(
    r"\b(?:exit(?:ed)?(?:\s+with)?(?:[_ ](?:code|status))?|return[_ ]?code)"
    r"[\s:=]+(-?\d{1,10})\b",
    re.I,
)
_TOTALS = re.compile(
    r"\b(\d{1,12}) (failed|passed|skipped|errors?|warnings?|xfailed|xpassed|deselected)\b"
)
_SHORT = re.compile(r"^(FAILED|ERROR) (\S.*?)(?: - (.+))?$")
_UNIT_CASE = re.compile(r"^(FAIL|ERROR|UNEXPECTED SUCCESS): \S+ \(([^)]+)\)")
_UNIT_RAN = re.compile(r"^Ran (\d{1,12}) tests? in ")
_UNIT_RESULT = re.compile(r"^(FAILED|OK)(?: \(([^)]*)\))?$")
_UNIT_TOTALS = re.compile(r"([\w ]+)=(\d{1,12})")
_UNIT_FRAME = re.compile(r'^File "(.{1,768})", line (\d+),')
_PY_ERROR = re.compile(
    r"^(?:E\s+)?([\w.]+(?:Error|Exception|Warning)|Failed|Exception|SystemExit):?\s*(.*)$"
)
_TRACE = re.compile(r"^(.{1,768}?\.py:\d+):\s*(.*)$")
_BUILD = re.compile(
    r"^(?:(?P<source>.{1,768}?)(?::(?P<line>\d+)(?::(?P<col>\d+))?"
    r"|\((?P<lineno>\d+)(?:,(?P<column>\d+))?\)):\s*)?"
    r"(?P<severity>fatal error|error|warning|fatal)"
    r"(?:\[(?P<rust>[\w-]+)\]|\s+(?P<code>[a-z]+\d+))?:\s*(?P<message>.*)$",
    re.I,
)
_LEVEL = re.compile(
    r"(?:^|[\s\[:|])(FATAL|CRITICAL|ERROR|WARN(?:ING)?|PANIC|FAIL(?:ED)?|INFO|DEBUG|TRACE)\b[\s\]:|.-]*(.*)",
    re.I,
)
_MAX_GROUPS = 1024
_MAX_SAMPLES = 32
_MAX_MESSAGE = 384


@dataclass
class _Groups:
    """Keep totals exact even when the sample of distinct diagnostics must be bounded."""

    records: dict[tuple[str, str, str | None], dict[str, Any]] = field(default_factory=dict)
    count: int = 0
    clipped: bool = False

    def add(self, error: dict[str, Any], test: str = "", count: int = 1) -> None:
        self.count += count
        key = error["kind"], error["message"], error["location"]
        if key not in self.records and len(self.records) >= _MAX_GROUPS:
            self.clipped = True
            return
        group = self.records.setdefault(key, {**error, "count": 0, "tests": []})
        group["count"] += count
        if test:
            if len(group["tests"]) < _MAX_SAMPLES:
                group["tests"].append(test[:384])
            else:
                self.clipped = True

    def merge(self, other: _Groups) -> None:
        # Fold samples from one file without re-counting repeated observations.
        previous = self.count
        for group in other.records.values():
            self.add(group, count=group["count"])
            for test in group["tests"]:
                self.add(group, test, count=0)
        self.count = previous + other.count
        self.clipped |= other.clipped


@dataclass
class _TestRun:
    """Accumulate a single runner report, ending at its totals line."""

    detail: _Groups = field(default_factory=_Groups)
    summary: _Groups = field(default_factory=_Groups)
    pending: dict[tuple[str, str], deque[dict[str, Any]]] = field(
        default_factory=lambda: defaultdict(deque)
    )
    case: str = ""
    location: str | None = None
    exception: dict[str, Any] | None = None
    unit_count: int | None = None
    errors: int = 0
    warnings: int = 0

    def end_case(self) -> None:
        if self.exception:
            error = self.exception
            if self.detail.count < _MAX_GROUPS:
                self.pending[(error["kind"], error["message"])].append(error)
            self.detail.add(error, self.case)
        self.case = ""
        self.exception = None
        self.location = None

    def consume(self, line: str, record: dict[str, Any]) -> Counter[str] | None:
        if unit := _UNIT_CASE.match(line):
            self.end_case()
            self.case = unit[2]
            self.errors += unit[1] == "ERROR"
            self.exception = {**record, "kind": unit[1], "message": ""}
        elif ran := _UNIT_RAN.match(line):
            self.end_case()
            self.unit_count = int(ran[1])
        elif self.unit_count is not None and (result := _UNIT_RESULT.match(line)):
            counts = {k.strip(): int(v) for k, v in _UNIT_TOTALS.findall(result[2] or "")}
            return Counter(
                failed=counts.get("failures", 0) + counts.get("unexpected successes", 0),
                error=counts.get("errors", 0),
                skipped=counts.get("skipped", 0),
                passed=max(0, self.unit_count - sum(counts.values())),
            )
        elif _TOTALS.match(clean := line.strip("= ")):
            totals: Counter[str] = Counter()
            for number, key in _TOTALS.findall(clean):
                totals[key.removesuffix("s") if key in ("warnings", "errors") else key] += int(
                    number
                )
            return totals
        elif line.startswith(("__", "===")):
            self.end_case()
            if line.startswith("__"):
                self.case = line.strip("_ ")
        elif frame := _UNIT_FRAME.match(line):
            self.location = f"{frame[1]}:{frame[2]}"
        elif trace := _TRACE.match(line):
            self.location = trace[1]
            kind, message = _parts(trace[2], "")
            if kind and not self.case and message:
                # pytest --tb=line closes each failure with file:line: exception,
                # without a case heading between consecutive tracebacks.
                if not self.exception:
                    self.exception = {**record, "kind": kind, "message": message[:_MAX_MESSAGE]}
                self.exception["location"] = self.location
                self.end_case()
            elif self.exception and not self.exception["location"]:
                self.exception["location"] = self.location
        elif test := _SHORT.match(line):
            self.end_case()
            kind, message = _parts(test[3] or "", test[1])
            record.update(kind=kind, message=message[:_MAX_MESSAGE])
            queue = self.pending.get((kind, record["message"]))
            self.summary.add(queue.popleft() if queue else record, test[2])
            self.errors += test[1] == "ERROR"
        elif (error := _PY_ERROR.match(line)) or line.startswith("E "):
            # Pytest prefixes assertion diff hints and chained causes with E as well.
            # Keep the primary assertion or the last explicit exception in this case.
            if not error and self.exception and not line.startswith("E   assert "):
                return None
            kind, message = _parts(
                line[1:].strip() if line.startswith("E ") else line, "AssertionError"
            )
            if kind.endswith("Warning"):
                self.warnings += 1
            else:
                record.update(kind=kind, message=message[:_MAX_MESSAGE], location=self.location)
                self.exception = record
                self.detail.clipped |= len(message) > _MAX_MESSAGE
        return None


def _parts(text: str, fallback: str) -> tuple[str, str]:
    hit = _PY_ERROR.match(text)
    if hit:
        return hit[1], hit[2]
    if text.startswith("assert "):
        return "AssertionError", text
    return fallback, text


def _generic(line: str) -> tuple[str, str] | None:
    if line.startswith("{"):
        try:
            data = json.loads(line)
        except (ValueError, RecursionError):
            data = None
        if isinstance(data, dict):
            level = str(data.get("level", data.get("severity", ""))).upper()
            if level in {"FATAL", "CRITICAL", "ERROR", "WARN", "WARNING", "PANIC"}:
                return level, str(data.get("message", data.get("msg", "")))
            return None
    hit = _LEVEL.search(line)
    if hit and hit[1].upper() not in {"INFO", "DEBUG", "TRACE"}:
        return _parts(hit[2], hit[1].upper())
    return None


class Diagnostics:
    def __init__(self, operation: str, limit: int) -> None:
        self.tests = operation == "test.diagnose"
        self.limit = limit
        self.groups = _Groups()
        self.totals: Counter[str] = Counter()
        self.first: dict[str, Any] | None = None
        self.exit_code: int | None = None
        self.lines = 0
        self.truncated = False

    def _finish_tests(self, run: _TestRun, totals: Counter[str] | None = None) -> None:
        run.end_case()
        chosen = run.summary if run.summary.count else run.detail
        if totals is None:
            totals = Counter(error=run.errors, failed=max(0, chosen.count - run.errors))
        totals["warning"] = max(totals["warning"], run.warnings)
        self.totals.update(totals)
        if totals["error"] or totals["failed"]:
            if chosen.records and not self.first:
                group = next(iter(chosen.records.values()))
                self.first = {k: v for k, v in group.items() if k not in {"tests", "count"}}
            self.groups.merge(chosen)

    def add(self, path: str, lines: Iterator[tuple[int, str, bool]]) -> None:
        warnings = 0
        detail = _Groups()
        run = _TestRun()
        rust: dict[str, Any] | None = None
        for index, raw, clipped in lines:
            self.lines += 1
            self.truncated |= clipped
            line = _ANSI.sub("", raw).strip()
            if not line:
                continue
            if rust:
                if line.startswith("--> "):
                    rust["location"] = line[4:388]
                detail.add(rust)
                rust = None
            if (code := _EXIT.search(line)) and not self.exit_code:
                self.exit_code = int(code[1])
            record: dict[str, Any] = {"path": path, "line": index, "location": None}
            if self.tests:
                if (totals := run.consume(line, record)) is not None:
                    self._finish_tests(run, totals)
                    run = _TestRun()
                continue
            build = None
            if error := _PY_ERROR.match(line):
                kind, message = error[1], error[2]
            elif build := _BUILD.match(line):
                kind = build["rust"] or build["code"] or build["severity"].upper()
                message = build["message"]
                if build["source"]:
                    column = build["col"] or build["column"]
                    record["location"] = f"{build['source']}:{build['line'] or build['lineno']}" + (
                        f":{column}" if column else ""
                    )
                if build["severity"].upper() == "WARNING":
                    warnings += 1
                    continue
            elif generic := _generic(line):
                kind, message = generic
            else:
                continue
            if kind.upper().endswith(("WARN", "WARNING")):
                warnings += 1
                continue
            self.truncated |= len(message) > _MAX_MESSAGE
            record.update(kind=kind, message=message[:_MAX_MESSAGE])
            self.first = self.first or record
            if build and build["rust"]:
                rust = record
            else:
                detail.add(record)
        if rust:
            detail.add(rust)
        if self.tests:
            self._finish_tests(run)
        else:
            self.groups.merge(detail)
            self.totals.update(failed=detail.count, warning=warnings)

    def report(self, exit_code: int | None) -> dict[str, Any]:
        code = self.exit_code if exit_code is None else exit_code
        groups = sorted(self.groups.records.values(), key=lambda g: -g["count"])
        if code or self.exit_code or self.totals["failed"] or self.totals["error"]:
            outcome = "failed"
        elif not self.truncated and (code == 0 or self.totals["passed"]):
            outcome = "passed"
        else:
            outcome = "unknown"
        return {
            "outcome": outcome,
            "exit_code": code,
            "lines": self.lines,
            "failures": self.totals["failed"],
            "errors": self.totals["error"],
            "passed": self.totals["passed"],
            "skipped": self.totals["skipped"],
            "warnings": self.totals["warning"],
            "group_count": len(groups),
            "groups": groups[: self.limit],
            "first_error": self.first,
            "truncated": self.truncated or self.groups.clipped or len(groups) > self.limit,
        }
