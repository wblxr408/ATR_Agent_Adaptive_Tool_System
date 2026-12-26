"""Bounded, single-flight workers for exact operator-owned pure Python builtins."""

from __future__ import annotations

import hashlib
import os
import queue
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future
from contextlib import suppress
from functools import lru_cache
from pathlib import Path
from typing import Any
from uuid import uuid4

from atr.errors import ATRError
from atr.models import Program, canonical
from atr.runtime.sandbox import SandboxOutcome, SandboxSpec
from atr.runtime.worker_protocol import ProtocolError, read_frame, write_frame

try:
    from atr.runtime.windows_job import JobLimits, attach_windows_job
except ImportError as exc:
    if exc.name != "atr.runtime.windows_job":
        raise
    _legacy = True
else:
    _legacy = False

PURE_BUILTINS = frozenset({"native.csv", "native.json", "native.text",
                           "native.table", "native.diff", "native.pipeline"})
type Key = tuple[str, str]


@lru_cache(maxsize=4)
def _catalog(factory: Callable[[], list[tuple[Program, Any, Any]]]) -> dict[str, str]:
    # Only immutable shipped definitions, never sandbox approval decisions.
    return {p.manifest.id: canonical(p) for p, _, _ in factory()}


def interpreter() -> str:
    # Avoid the Windows venv launcher and its second PID. The public fingerprint
    # still identifies the host environment that approved the bundle.
    if os.name == "nt":
        return str(Path(getattr(sys, "_base_executable", sys.executable)).resolve())
    return sys.executable


def files_digest(files: dict[str, bytes]) -> str:
    digest = hashlib.sha256()
    for name, content in sorted(files.items()):
        for part in (name.encode(), content):
            digest.update(len(part).to_bytes(8, "big"))
            digest.update(part)
    return digest.hexdigest()


def terminate_process(process: subprocess.Popen[bytes], job: Any) -> None:
    if isinstance(job, tuple):
        kernel, handle = job
        kernel.TerminateJobObject(handle, 1)
        kernel.CloseHandle(handle)
    elif job is not None:
        try:
            job.terminate()
        finally:
            job.close()
    elif os.name == "nt":
        process.kill()
    else:
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)  # type: ignore[attr-defined]
    process.wait()


def _outcome(frame: dict[str, Any], limit: int) -> SandboxOutcome:
    if set(frame) != {"id", "v", "stdout", "stderr", "exit_code", "error"}:
        raise ProtocolError()
    error, code = frame["error"], frame["exit_code"]
    if (type(code) is not int or error not in (None, "native_exit", "output_limit")
            or code != int(error is not None)):
        raise ProtocolError()
    chunks = []
    for field in ("stdout", "stderr"):
        value = frame[field]
        if not isinstance(value, str) or len(value) > 2 * limit:
            raise ProtocolError()
        try:
            chunk = bytes.fromhex(value)
        except ValueError as exc:
            raise ProtocolError() from exc
        if len(chunk) * 2 != len(value):
            raise ProtocolError()
        chunks.append(chunk)
        limit -= len(chunk)
    return SandboxOutcome("failed" if error else "succeeded", code, chunks[0], chunks[1],
                          truncated=error == "output_limit", error_code=error)


class _Worker:
    def __init__(self, key: Key, source: str, memory: int) -> None:
        self.key, self.memory = key, memory
        self.calls = 0
        self.idle_since: float | None = None
        self.requests: queue.Queue[tuple[bytes, int, Future[SandboxOutcome]] | None] = queue.Queue()
        bootstrap = Path(__file__).resolve().with_name("worker_bootstrap.py")
        self.process = subprocess.Popen(
            [interpreter(), "-I", "-S", "-X", "utf8", "-u", "-B", str(bootstrap),
             str(bootstrap.parents[2])],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            cwd=bootstrap.parent, env={k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR") if k in os.environ},
            start_new_session=os.name != "nt",
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        self.job: Any = None
        try:
            if _legacy:
                from atr.runtime.native import _job
                self.job = _job(self.process)
            else:
                self.job = attach_windows_job(self.process, JobLimits(
                    memory_bytes=memory,
                    job_memory_bytes=memory,
                    active_process_limit=1,
                    cpu_time_seconds=None,
                ))
            self.thread = threading.Thread(target=self._pump, args=(source,),
                                           name="atr-worker-io", daemon=True)
            self.thread.start()
        except BaseException:
            terminate_process(self.process, self.job)
            self._close_pipes()
            raise

    def _pump(self, source: str) -> None:
        writer, reader = self.process.stdin, self.process.stdout
        assert writer and reader
        while (item := self.requests.get()) is not None:
            data, limit, done = item
            try:
                if source:
                    init_id = uuid4().hex
                    write_frame(writer, {"v": 1, "op": "init", "id": init_id, "source": source})
                    ready = read_frame(reader, init_id, max_bytes=512)
                    if ready.get("ready") is not True or len(ready) != 3:
                        raise ProtocolError()
                    source = ""
                request_id = uuid4().hex
                write_frame(writer, {"v": 1, "id": request_id, "op": "execute",
                                     "stdin": data.decode(), "limit": limit})
                frame = read_frame(reader, request_id, max_bytes=2 * limit + 512)
                done.set_result(_outcome(frame, limit))
                del data, frame, done, item
            except ProtocolError as exc:
                done.set_result(SandboxOutcome("failed", error_code=exc.code))
                return
            except (OSError, ValueError, RecursionError):
                done.set_result(SandboxOutcome("failed", error_code="native_exit"))
                return

    def _close_pipes(self) -> None:
        for pipe in (self.process.stdin, self.process.stdout):
            if pipe:
                with suppress(OSError):
                    pipe.close()

    def stop(self) -> None:
        self.requests.put(None)
        terminate_process(self.process, self.job)
        self.thread.join()
        self._close_pipes()


class WarmWorkerPool:
    def __init__(self, max_workers: int = 4, max_calls_per_worker: int = 128,
                 idle_timeout_seconds: float = 60.0) -> None:
        if min(max_workers, max_calls_per_worker, idle_timeout_seconds) <= 0:
            raise ValueError("worker bounds must be positive")
        self.max_workers = max_workers
        self.max_calls_per_worker = max_calls_per_worker
        self.idle_timeout_seconds = idle_timeout_seconds
        self._condition = threading.Condition()
        self._workers: list[_Worker] = []
        self._spawning = 0
        self._stopping = 0
        self._approved: dict[Key, str] = {}
        self._closed = threading.Event()
        self._reaper: threading.Thread | None = None

    def approve(self, program: Program, fingerprint: str) -> bool:
        m = program.manifest
        if (m.id not in PURE_BUILTINS or m.kind != "script" or m.side_effect != "pure"
                or m.dependencies or m.entrypoint != ["python", "/tool/main.py"]
                or set(program.sandbox_files()) != {"main.py"} or program.binary_files):
            return False
        from atr.native_tools import builtins

        definition = _catalog(builtins).get(m.id)
        if definition is None:
            try:
                from atr.native_operators import high_roi_builtins
            except ModuleNotFoundError as exc:
                if exc.name != "atr.native_operators":
                    raise
                return False
            definition = _catalog(high_roi_builtins).get(m.id)
        if definition != canonical(program):
            return False
        with self._condition:
            key = files_digest(program.sandbox_files()), fingerprint
            self._approved[key] = program.files["main.py"]
            return True

    def _stop_workers(self, workers: list[_Worker]) -> None:
        if not workers:
            return
        try:
            for worker in workers:
                worker.stop()
        finally:
            with self._condition:
                self._stopping -= len(workers)
                self._condition.notify_all()

    def _reap(self) -> None:
        while not self._closed.is_set():
            to_stop: list[_Worker] = []
            with self._condition:
                if not self._workers and self._spawning == 0:
                    self._reaper = None
                    return
                wait = self.idle_timeout_seconds
                for worker in self._workers.copy():
                    if worker.idle_since is None:
                        continue
                    remaining = worker.idle_since + self.idle_timeout_seconds - time.monotonic()
                    if remaining <= 0:
                        self._workers.remove(worker)
                        to_stop.append(worker)
                    else:
                        wait = min(wait, remaining)
                if to_stop:
                    self._stopping += len(to_stop)
                    self._condition.notify_all()
                elif self._workers or self._spawning > 0:
                    self._condition.wait(wait)
            self._stop_workers(to_stop)
        with self._condition:
            self._reaper = None

    def _acquire(self, key: Key, memory: int, deadline: float,
                 cancel: threading.Event) -> _Worker | None:
        while True:
            to_stop: list[_Worker] = []
            spawn_source: str | None = None
            selected: _Worker | None = None
            with self._condition:
                if key not in self._approved:
                    raise ATRError("native_not_approved", "worker requires an approved builtin")
                if self._closed.is_set() or cancel.is_set() or time.monotonic() >= deadline:
                    return None
                idle = []
                for worker in self._workers.copy():
                    if worker.idle_since is None:
                        continue
                    if (worker.process.poll() is not None
                            or time.monotonic() - worker.idle_since >= self.idle_timeout_seconds):
                        self._workers.remove(worker)
                        to_stop.append(worker)
                    elif worker.key == key and worker.memory == memory:
                        worker.idle_since = None
                        selected = worker
                        break
                    else:
                        idle.append(worker)
                if selected is not None:
                    if to_stop:
                        self._stopping += len(to_stop)
                        self._condition.notify_all()
                elif len(self._workers) + self._spawning >= self.max_workers:
                    if not idle:
                        if to_stop:
                            self._stopping += len(to_stop)
                            self._condition.notify_all()
                        else:
                            self._condition.wait(min(0.01, max(0, deadline - time.monotonic())))
                    else:
                        evicted = min(idle, key=lambda w: w.idle_since or 0)
                        self._workers.remove(evicted)
                        to_stop.append(evicted)
                        self._stopping += len(to_stop)
                        self._condition.notify_all()
                else:
                    if to_stop:
                        self._stopping += len(to_stop)
                        self._condition.notify_all()
                    self._spawning += 1
                    spawn_source = self._approved[key]
            self._stop_workers(to_stop)
            if selected is not None:
                return selected
            if spawn_source is not None:
                try:
                    worker = _Worker(key, spawn_source, memory)
                except BaseException:
                    with self._condition:
                        self._spawning -= 1
                        self._condition.notify_all()
                    raise
                discard = False
                with self._condition:
                    if self._closed.is_set() or cancel.is_set() or time.monotonic() >= deadline:
                        discard = True
                    else:
                        self._spawning -= 1
                        self._workers.append(worker)
                        if self._reaper is None:
                            self._reaper = threading.Thread(
                                target=self._reap, name="atr-worker-idle", daemon=True
                            )
                            self._reaper.start()
                        self._condition.notify_all()
                if discard:
                    try:
                        worker.stop()
                    finally:
                        with self._condition:
                            self._spawning -= 1
                            self._condition.notify_all()
                    return None
                return worker

    def run(self, spec: SandboxSpec, cancel: threading.Event, fingerprint: str) -> SandboxOutcome:
        deadline = time.monotonic() + spec.limits.timeout_seconds
        if (spec.argv != ["python", "/tool/main.py"] or spec.permissions.file_read
                or spec.permissions.network or spec.permissions.secrets
                or set(spec.permissions.file_write) - {"artifacts"}
                or (spec.environment and spec.environment != fingerprint)):
            raise ATRError("native_policy", "invalid worker execution profile")
        key = files_digest(spec.files), fingerprint
        worker = self._acquire(key, spec.limits.memory_mb << 20, deadline, cancel)
        reusable = False
        try:
            done: Future[SandboxOutcome] = Future()
            if worker and not self._closed.is_set() and not cancel.is_set() and time.monotonic() < deadline:
                worker.requests.put((spec.stdin, spec.limits.output_bytes, done))
            while worker and not self._closed.is_set() and not cancel.is_set():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                try:
                    result = done.result(timeout=min(0.01, remaining))
                except TimeoutError:
                    continue
                if self._closed.is_set() or cancel.is_set() or time.monotonic() >= deadline:
                    break
                worker.calls += 1
                reusable = result.status == "succeeded" and worker.calls < self.max_calls_per_worker
                return result
            if self._closed.is_set() or cancel.is_set():
                return SandboxOutcome("cancelled", error_code="cancelled")
            return SandboxOutcome("timed_out", error_code="timed_out")
        finally:
            if worker:
                stop_list: list[_Worker] = []
                with self._condition:
                    if reusable and not self._closed.is_set():
                        worker.idle_since = time.monotonic()
                        self._condition.notify_all()
                    else:
                        if worker in self._workers:
                            self._workers.remove(worker)
                        self._stopping += 1
                        self._condition.notify_all()
                        stop_list.append(worker)
                self._stop_workers(stop_list)

    def close(self) -> None:
        self._closed.set()
        reaper: threading.Thread | None = None
        while True:
            to_stop: list[_Worker] = []
            with self._condition:
                self._condition.notify_all()
                for worker in self._workers.copy():
                    if worker.idle_since is not None:
                        self._workers.remove(worker)
                        to_stop.append(worker)
                if to_stop:
                    self._stopping += len(to_stop)
                    self._condition.notify_all()
                elif not self._workers and self._spawning == 0 and self._stopping == 0:
                    reaper = self._reaper
                    break
                else:
                    self._condition.wait()
            self._stop_workers(to_stop)
        if reaper:
            reaper.join()
