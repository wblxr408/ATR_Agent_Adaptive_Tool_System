"""Trusted, explicitly scoped local host for deterministic file workflows.

A host, never a submitted plan, selects task, workspace, grants, deadline, guard and home.
Input revisions are immutable copies. Independent pure node commits allow interrupted plans to
resume. Publication intents let a retry reconcile an already installed file without rewriting it.
"""

from __future__ import annotations

import csv
import hashlib
import json
import os
import re
import sqlite3
import stat
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import FIRST_EXCEPTION, ThreadPoolExecutor, wait
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from decimal import DecimalException, localcontext
from itertools import islice
from pathlib import Path
from typing import Any
from uuid import uuid4

from atr.errors import ATRError
from atr.local_data import PARAMETERS, PRECISION, Table, read_header, require, transform
from atr.local_flow_export import render, workbook
from atr.models import Json, canonical
from atr.policy import Policy, ensure_separate, is_link

_VERSION = "local-flow/1"
_PREVIEW_BYTES = 16384


def _digest(value: Any) -> str:
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def _node_token(left: Table, right: Table | None, spec: Json) -> str:
    # Older nodes lack cleaning provenance and had different aggregate semantics.
    return "node:v2:" + _digest([left.ref, right.ref if right else None, spec])


def _identity(path: Path) -> list[int]:
    info = path.stat(follow_symlinks=False)
    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "permission_denied")
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns]


def _relative(name: str) -> str:
    require(isinstance(name, str) and name and len(name) < 1024, "permission_denied")
    parts = name.replace("\\", "/").split("/")
    require(
        not Path(name).is_absolute()
        and all(
            p
            and p not in (".", "..")
            and not p.endswith((" ", "."))
            and ":" not in p
            and "\x00" not in p
            for p in parts
        ),
        "permission_denied",
    )
    return "/".join(parts)


def _get(db: sqlite3.Connection, key: str) -> Json | None:
    record = db.execute("SELECT value FROM entries WHERE key=?", (key,)).fetchone()
    if record:
        return dict(json.loads(record[0]))
    return None


def _save(db: sqlite3.Connection, key: str, data: Json) -> None:
    db.execute("INSERT OR REPLACE INTO entries VALUES(?,?)", (key, canonical(data)))


@dataclass
class _Publication:
    key: str
    path: Path
    name: str
    render_key: str
    old: list[int | str] | None
    temporary: Path | None


@dataclass(frozen=True)
class _Computed:
    file: Path
    columns: list[str]
    count: int
    info: Json
    exclusions: dict[str, int]


def _metric_columns(left: Table, right: Table | None, op: str, columns: list[str]) -> list[str]:
    if op == "count":
        return ["count"]
    if op == "diff":
        return []
    measured = set(left.metrics)
    if right:
        if op == "union":
            measured.intersection_update(right.metrics)
        elif op == "join":
            measured.update("right." + m for m in right.metrics)
    return [c for c in columns if c in measured]


class LocalWorkflows:
    """Local files are read only from explicit grants and never delegated to model code."""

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
        ttl_seconds: float = 28800,
        max_bytes: int = 8 * 1024**3,
        timeout_seconds: float = 600,
        max_store_bytes: int = 16 * 1024**3,
        on_step: Callable[[Json], object] | None = None,
    ) -> None:
        ensure_separate(home, workspace)
        require(
            task_id and workspace.is_dir() and not is_link(workspace) and not is_link(home),
            "unsafe_layout",
        )
        self.workspace = workspace.resolve()
        self.root = (
            home.resolve()
            / "local-workflows"
            / _digest([str(self.workspace), task_id, auth_version, _VERSION])
        )
        self.reads = {_relative(s) for s in read_paths}
        self.writes = {_relative(s) for s in write_paths or []}
        self.changes = {_relative(s) for s in modify_paths or []}
        self.policy = Policy(
            read_paths=sorted(self.reads),
            allow_workspace_write=True,
            write_rules={s: ["create", "modify"] for s in self.writes | self.changes},
        )
        self.guard = guard
        self.on_step = on_step
        self._verified: set[str] = set()
        self.ttl = ttl_seconds
        self.limit = max_bytes
        self.max_store = max_store_bytes
        self.timeout = timeout_seconds
        self._deadline = self._expires = 0.0

    def _check(self) -> None:
        require(time.time() < self._expires, "task_expired")
        require(time.monotonic() < self._deadline, "timeout")
        if self.guard is not None:
            require(self.guard() is not False, "permission_denied")

    @contextmanager
    def _session(self) -> Iterator[sqlite3.Connection]:
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        # Process-scoped SQLite lock releases on exceptions and host crashes. Node commits
        # happen on a different connection so resumed plans retain completed pure results.
        with closing(sqlite3.connect(self.root / "lease.sqlite3", timeout=20)) as gate:
            gate.execute("BEGIN IMMEDIATE")
            self._verified.clear()
            with closing(sqlite3.connect(self.root / "state.sqlite3", isolation_level=None)) as db:
                db.execute("CREATE TABLE IF NOT EXISTS entries(key TEXT PRIMARY KEY,value TEXT)")
                now = time.time()
                db.execute(
                    "INSERT OR IGNORE INTO entries VALUES('task',?)",
                    (canonical({"start": now, "expiry": now + self.ttl}),),
                )
                task = _get(db, "task")
                assert task
                self._expires = min(task["expiry"], task["start"] + self.ttl)
                self._deadline = time.monotonic() + self.timeout
                self._check()
                with localcontext() as ctx:
                    ctx.prec = PRECISION
                    yield db

    def _call(self, fn: Callable[[sqlite3.Connection], Json]) -> Json:
        try:
            with self._session() as db:
                return {"status": "succeeded", **fn(db)}
        except ATRError as e:
            return {"status": "failed", "error": e.code}
        except (UnicodeError, csv.Error):
            return {"status": "failed", "error": "invalid_data"}
        except (KeyError, ValueError, TypeError, DecimalException, OverflowError, RecursionError):
            return {"status": "failed", "error": "invalid_plan"}
        except (OSError, sqlite3.Error):
            return {"status": "failed", "error": "local_io"}

    def _source(self, name: str) -> Path:
        require(name in self.reads, "permission_denied")
        return self.policy.readable_path(self.workspace, name)

    def _budget(self) -> int:
        total = sum(p.stat().st_size for p in self.root.iterdir() if p.is_file())
        return min(self.limit, self.max_store - total)

    def _unchanged(self, source: Path, ref: str) -> bool:
        """Names, sizes and mtimes can all be preserved across edits."""
        if ref in self._verified:
            return True
        with source.open("rb") as current, (self.root / ref).open("rb") as snapshot:
            while True:
                self._check()
                part = current.read(1 << 20)
                if part != snapshot.read(1 << 20):
                    return False
                if not part:
                    self._verified.add(ref)
                    return True

    def _delivery_identity(self, path: Path) -> list[int | str]:
        """Anchor host publications so a user edit is never deliberately replaced on retry."""
        before = _identity(path)
        require(before[2] <= self.limit, "output_limit")
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            while chunk := handle.read(1 << 20):
                self._check()
                digest.update(chunk)
        require(before == _identity(path), "output_changed")
        return [*before, digest.hexdigest()]

    def bind(self, path: str) -> Json:
        """Snapshot a granted relative path. No absolute path is returned to the caller."""
        return self._call(lambda db: self._bind(db, _relative(path)))

    def _bind(self, db: sqlite3.Connection, name: str) -> Json:
        source = self._source(name)
        identity = _identity(source)
        kind = source.suffix.lower().lstrip(".")
        require(kind in ("txt", "csv", "tsv"), "unsupported_format")
        require(identity[2] <= self.limit, "input_limit")
        token = "snapshot:" + _digest([name, identity])
        item = _get(db, token)
        if item is None or not self._unchanged(source, item["ref"]):
            require(identity[2] <= self._budget(), "storage_limit")
            ref = "data_" + uuid4().hex
            saved = self.root / ref
            try:
                with source.open("rb") as reader, saved.open("xb") as writer:
                    at_open = os.fstat(reader.fileno())
                    require([at_open.st_dev, at_open.st_ino] == identity[:2], "input_changed")
                    while chunk := reader.read(1 << 20):
                        self._check()
                        require(writer.tell() + len(chunk) <= identity[2], "input_changed")
                        writer.write(chunk)
                    require(writer.tell() == identity[2], "input_changed")
                require(identity == _identity(self._source(name)), "input_changed")
                item = {
                    "ref": ref,
                    "name": name,
                    "identity": identity,
                    "kind": kind,
                    "columns": read_header(saved, kind),
                    "roots": [ref],
                }
                _save(db, "table:" + ref, item)
                _save(db, token, item)
            except BaseException:
                saved.unlink(missing_ok=True)
                raise
        return {
            "input_ref": item["ref"],
            "columns": item["columns"],
            "bytes": identity[2],
            "format": kind,
            "expires_at": self._expires,
        }

    def _resolve(self, db: sqlite3.Connection, ref: str) -> Table:
        self._check()
        require(isinstance(ref, str) and len(ref) < 80, "permission_denied")
        item = _get(db, "table:" + ref)
        if not item:
            raise ATRError("permission_denied", "unknown local reference")
        for key in item["roots"]:
            src = _get(db, "table:" + key)
            if not src:
                raise ATRError("permission_denied", "invalid source")
            try:
                source = self._source(src["name"])
                current = _identity(source)
            except FileNotFoundError as e:
                raise ATRError("input_changed", "source removed") from e
            require(current == src["identity"], "input_changed")
            require(current[2] <= self.limit, "input_limit")
            require(self._unchanged(source, key), "input_changed")
        return Table(
            item["ref"],
            self.root / item["ref"],
            item["kind"],
            item["columns"],
            item["roots"],
            item.get("count"),
            self._check,
            item.get("exclusions", {}),
            item.get("metrics", []),
        )

    def validate(self, ref: str) -> Json:
        return self._call(lambda db: {"columns": self._resolve(db, ref).columns})

    def inspect(
        self,
        ref: str,
        *,
        offset: int = 0,
        limit: int = 20,
        field: str | None = None,
        char_offset: int = 0,
        chars: int = 2048,
    ) -> Json:
        def read(db: sqlite3.Connection) -> Json:
            table = self._resolve(db, ref)
            if field is None:
                return self._page(table, offset, limit)
            require(
                type(offset) is int
                and 0 <= offset <= 2**40
                and field in table.columns
                and type(char_offset) is int
                and 0 <= char_offset <= 2**32
                and type(chars) is int
                and 1 <= chars <= 4096,
                "invalid_page",
            )
            with closing(table.rows()) as data:
                record = next(islice(data, offset, offset + 1), None)
            if record is None:
                raise ATRError("row_out_of_range", "unknown record")
            value = record[field]
            text = value[char_offset : char_offset + chars]
            self._check()
            return {
                "text": text,
                "next_char_offset": char_offset + len(text),
                "truncated": char_offset + len(text) < len(value),
            }

        return self._call(read)

    @staticmethod
    def _page(source: Table, offset: int, limit: int, *, preview: bool = False) -> Json:
        require(
            type(offset) is int
            and 0 <= offset <= 2**40
            and type(limit) is int
            and 1 <= limit <= 200,
            "invalid_page",
        )
        rows: list[dict[str, str]] = []
        size = 0
        more = False
        with closing(source.rows()) as data:
            for row in islice(data, offset, offset + limit + 1):
                size += len(canonical(row).encode())
                if len(rows) == limit or size > _PREVIEW_BYTES:
                    require(rows or preview, "row_too_large")
                    more = True
                    break
                rows.append(row)
        source.check()
        return {
            "rows": rows,
            "total_rows": source.count,
            "offset": offset,
            "next_offset": offset + len(rows),
            "truncated": more,
            "summary": {
                "columns": source.columns,
                "row_count": source.count,
                "excluded_rows": sum(source.exclusions.values()),
                "metrics": source.metrics,
            },
        }

    def _compute(
        self,
        db: sqlite3.Connection,
        left: Table,
        right: Table | None,
        spec: Json,
    ) -> tuple[Table, Json, bool]:
        token = _node_token(left, right, spec)
        cached = _get(db, token)
        if cached:
            return self._resolve(db, cached["ref"]), cached["info"], True
        quota = self._budget()
        require(quota > 0, "storage_limit")
        with tempfile.TemporaryDirectory(dir=self.root) as tmp:
            result = self._materialize(Path(tmp), left, right, spec, quota)
            roots = sorted(set(left.roots + (right.roots if right else [])))
            ref = self._commit_node(db, result, token, roots)
        return self._resolve(db, ref), result.info, False

    @staticmethod
    def _materialize(
        tmp: Path, left: Table, right: Table | None, spec: Json, quota: int
    ) -> _Computed:
        info: Json = {}
        # A worker gets a private scratch database and never accesses the authority store.
        with localcontext() as ctx:
            ctx.prec = PRECISION
            scratch = tmp / "scratch.sqlite3"
            with closing(sqlite3.connect(scratch)) as work:
                work.execute("PRAGMA journal_mode=OFF")
                work.execute("PRAGMA temp_store=FILE")
                work.execute("PRAGMA cache_size=-4096")
                work.execute(f"PRAGMA max_page_count={max(1, quota // 4096)}")
                columns, stream = transform(left, right, spec, work, info)
                require(
                    len(columns) <= 512 and len(canonical(columns).encode()) <= 8192,
                    "invalid_fields",
                )
                target = tmp / "result"
                count = 0
                with target.open("w", encoding="utf-8", newline="") as handle:
                    writer = csv.writer(handle)
                    writer.writerow(columns)
                    for count, row in enumerate(stream, 1):
                        writer.writerow(row[field] for field in columns)
                        if count % 512 == 0:
                            left.check()
                            require(handle.tell() <= quota, "storage_limit")
                    require(handle.tell() <= quota, "storage_limit")
                left.check()
        if "metrics" not in info:
            info["metrics"] = _metric_columns(left, right, spec["op"], columns)
        # Branches can share the same cleaning operation through a named node.
        exclusions = left.exclusions | (right.exclusions if right else {})
        return _Computed(target, columns, count, info, exclusions)

    def _commit_node(
        self,
        db: sqlite3.Connection,
        result: _Computed,
        token: str,
        roots: list[str],
    ) -> str:
        self._check()
        ref = "rows_" + uuid4().hex
        result.file.replace(self.root / ref)
        if result.info.get("excluded_rows"):
            result.exclusions[ref] = result.info["excluded_rows"]
        _save(
            db,
            "table:" + ref,
            {
                "ref": ref,
                "kind": "csv",
                "columns": result.columns,
                "roots": roots,
                "count": result.count,
                "exclusions": result.exclusions,
                "metrics": result.info["metrics"],
            },
        )
        _save(db, token, {"ref": ref, "info": result.info})
        return ref

    def _parallel_rollups(self, db: sqlite3.Connection, source: Table, steps: list[Json]) -> int:
        """Execute two independent, uncached input rollups under one deadline and guard."""
        if len(steps) < 2 or self.on_step is not None:
            return 0
        a, b = steps[:2]
        for raw in (a, b):
            if not isinstance(raw, dict) or raw.get("op") not in ("aggregate", "count"):
                return 0
            if set(raw) - PARAMETERS[raw["op"]] - {"op", "id", "from"}:
                return 0
        if a.get("from", source.ref) != source.ref or b.get("from") == source.ref:
            return 0
        if not isinstance(b.get("from"), str) or not b["from"].startswith("data_"):
            return 0
        second = self._resolve(db, b["from"])
        if set(source.roots).intersection(second.roots):
            return 0
        specs = [{k: v for k, v in x.items() if k not in ("from", "id")} for x in (a, b)]
        tables = [source, second]
        tokens = [_node_token(t, None, s) for t, s in zip(tables, specs, strict=True)]
        if any(_get(db, key) for key in tokens):
            return 0
        # Each worker has a separate scratch and result file. Keep all four bounded.
        quota = self._budget() // 4
        if quota < 65536 or any(t.path.stat().st_size * 2 > quota for t in tables):
            return 0
        cancelled = threading.Event()

        def check_worker() -> None:
            require(not cancelled.is_set(), "cancelled")
            require(time.monotonic() < self._deadline, "timeout")
            require(time.time() < self._expires, "task_expired")

        with tempfile.TemporaryDirectory(dir=self.root) as tmp:
            with ThreadPoolExecutor(max_workers=2, thread_name_prefix="atr-rollup") as pool:
                jobs = []
                try:
                    for i, (table, spec) in enumerate(zip(tables, specs, strict=True)):
                        self._check()
                        folder = Path(tmp) / str(i)
                        folder.mkdir()
                        reader = replace(table, check=check_worker)
                        jobs.append(
                            pool.submit(self._materialize, folder, reader, None, spec, quota)
                        )
                    pending = set(jobs)
                    while pending:
                        done, pending = wait(pending, timeout=0.05, return_when=FIRST_EXCEPTION)
                        self._check()
                        for job in done:
                            job.result()
                finally:
                    cancelled.set()
            for job, token, table in zip(jobs, tokens, tables, strict=True):
                self._resolve(db, table.ref)
                self._commit_node(db, job.result(), token, table.roots)
        return 2

    def _stage(self, db: sqlite3.Connection, source: Table, spec: Json) -> _Publication:
        name = _relative(spec["path"])
        require(name in self.writes | self.changes and name not in self.reads, "permission_denied")
        require(
            spec["format"] in ("csv", "json", "svg", "txt", "xlsx")
            and Path(name).suffix.lower() == "." + spec["format"],
            "invalid_format",
        )
        dest = self.policy.writable_path(self.workspace, name, "create")
        require(dest.parent.is_dir(), "permission_denied")
        key = "output:" + os.path.normcase(name)
        installed = _get(db, key)
        if dest.exists() and installed is None:
            raise ATRError("permission_denied", "target was not published by this task")
        current = self._delivery_identity(dest) if dest.exists() else None
        render_key = _digest([source.ref, spec])
        if installed is not None:
            if installed.get("pending") and current == installed["pending"]["identity"]:
                installed = installed["pending"]
                _save(db, key, installed)
            require(current == installed["identity"], "output_changed")
            if installed["render_key"] == render_key:
                return _Publication(key, dest, name, render_key, current, None)
        if current is None:
            require(name in self.writes, "permission_denied")
        else:
            require(installed and name in self.changes, "permission_denied")
        binary = spec["format"] == "xlsx"
        with tempfile.NamedTemporaryFile(
            dir=dest.parent,
            prefix=".atr-",
            mode="w+b" if binary else "w",
            encoding=None if binary else "utf-8",
            newline=None if binary else "",
            delete=False,
        ) as handle:
            part = Path(handle.name)
            try:

                def check_size() -> None:
                    self._check()
                    require(handle.tell() <= self.limit, "output_limit")

                if binary:
                    count = workbook(source, handle)
                    check_size()
                else:
                    count = render(source, spec, handle, check_size)
                handle.flush()
                os.fsync(handle.fileno())
            except BaseException:
                handle.close()
                part.unlink(missing_ok=True)
                raise
        if source.count is None:
            item = _get(db, "table:" + source.ref)
            assert item
            _save(db, "table:" + source.ref, {**item, "count": count})
        return _Publication(key, dest, name, render_key, current, part)

    def _publish(self, db: sqlite3.Connection, publications: list[_Publication]) -> None:
        for pending in publications:
            self._check()
            dest = self.policy.writable_path(
                self.workspace, pending.name, "modify" if pending.old else "create"
            )
            current = self._delivery_identity(dest) if dest.exists() else None
            require(current == pending.old, "output_changed")
        for item in publications:
            stage = item.temporary
            if stage is None:
                continue
            self._check()
            dest = item.path
            stamp = {"identity": self._delivery_identity(stage), "render_key": item.render_key}
            prior = _get(db, item.key) or {"identity": None, "render_key": None}
            _save(db, item.key, {**prior, "pending": stamp})
            if item.old is None:
                os.link(stage, dest)
                stage.unlink()
            else:
                require(self._delivery_identity(dest) == item.old, "output_changed")
                os.replace(stage, dest)
            _save(db, item.key, stamp)

    def execute(self, plan: Json, business_key: str) -> Json:
        return self._call(lambda db: self._execute(db, plan, business_key))

    def _execute(self, db: sqlite3.Connection, plan: Json, business_key: str) -> Json:
        require(
            isinstance(plan, dict)
            and set(plan) == {"input", "steps"}
            and isinstance(plan["steps"], list)
            and 1 <= len(plan["steps"]) <= 64
            and len(canonical(plan).encode()) <= 65536
        )
        require(isinstance(business_key, str) and 1 <= len(business_key) <= 256, "business_key")
        plan = json.loads(canonical(plan))
        job = "run:" + business_key
        signature = _digest(plan)
        run = _get(db, job)
        if run is not None:
            require(run["signature"] == signature, "operation_conflict")
            for key, published in run.get("published", {}).items():
                require(_get(db, key) == published, "output_changed")
        else:
            run = {"run_id": "flow_" + uuid4().hex, "signature": signature}
            _save(db, job, run)
        current = self._resolve(db, plan["input"])
        parallel = self._parallel_rollups(db, current, plan["steps"])
        sources = {current.ref}
        named: dict[str, Table] = {}
        pending: list[_Publication] = []
        details: list[Json] = []
        reused = 0
        scalars: Json = {}
        try:
            for i, raw in enumerate(plan["steps"]):
                self._check()
                require(isinstance(raw, dict) and raw.get("op") in PARAMETERS)
                op = raw["op"]
                require(not set(raw) - PARAMETERS[op] - {"op", "id", "from"})
                name = raw.get("id", f"step_{i}")
                require(
                    isinstance(name, str)
                    and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,63}", name)
                    and name not in named
                    and not name.startswith(("data_", "rows_"))
                )
                spec = {k: v for k, v in raw.items() if k not in ("id", "from", "right")}
                if "from" in raw:
                    ref = raw["from"]
                    current = named.get(ref) or self._resolve(db, ref)
                right = None
                if "right" in raw:
                    ref = raw["right"]
                    right = named.get(ref) or self._resolve(db, ref)
                    sources.update(right.roots)
                sources.update(current.roots)
                if op == "export":
                    item = self._stage(db, current, spec)
                    pending.append(item)
                    if current.count is None:
                        current = self._resolve(db, current.ref)
                    require(not any(other.key == item.key for other in pending[:-1]))
                    cached = item.temporary is None
                else:
                    current, info, cached = self._compute(db, current, right, spec)
                    if i < parallel:
                        cached = False
                    if "value" in info:
                        scalars[current.ref] = info["value"]
                named[name] = current
                details.append({"id": name, "ref": current.ref, "cached": cached})
                reused += int(cached)
                if self.on_step:
                    self.on_step(details[-1].copy())
            result = self._page(current, 0, 10, preview=True)
            if not result["rows"] and result["truncated"]:
                result["oversize_row"] = True
            elif current.ref in scalars:
                result["value"] = scalars[current.ref]
            if pending:
                self._verified.clear()
            for root in sources:
                self._resolve(db, root)
            self._publish(db, pending)
            if pending:
                run["published"] = {item.key: _get(db, item.key) for item in pending}
                _save(db, job, run)
            return {
                **result,
                "run_id": run["run_id"],
                "result_ref": current.ref,
                "reused_steps": reused,
                "parallel_steps": parallel,
                "executed_steps": len(details) - reused,
                "excluded_rows": result["summary"]["excluded_rows"],
                "nodes": details,
                "exports": [p.name for p in pending],
            }
        finally:
            for item in pending:
                if item.temporary is not None:
                    item.temporary.unlink(missing_ok=True)
