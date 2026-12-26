"""Windows Job Object resource and lifecycle enforcement for local subprocesses.

Provides OS-level process-tree cleanup (KILL_ON_JOB_CLOSE), committed memory
ceilings, active process count limits, aggregate user-mode CPU time limits, and
best-effort UI isolation where permitted by nested Windows Job Objects.

Note: Windows Job Objects enforce resource and lifecycle limits; they do not by
themselves isolate filesystem, registry, or network access.
"""

from __future__ import annotations

import ctypes
import math
import os
import subprocess
import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from atr.errors import ATRError

JOB_OBJECT_LIMIT_JOB_TIME = 0x00000004
JOB_OBJECT_LIMIT_ACTIVE_PROCESS = 0x00000008
JOB_OBJECT_LIMIT_PROCESS_MEMORY = 0x00000100
JOB_OBJECT_LIMIT_JOB_MEMORY = 0x00000200
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000

JOB_OBJECT_BASIC_UI_RESTRICTIONS = 4
JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9

JOB_OBJECT_UILIMIT_ALL = (
    0x00000001  # HANDLES
    | 0x00000002  # READCLIPBOARD
    | 0x00000004  # WRITECLIPBOARD
    | 0x00000008  # SYSTEMPARAMETERS
    | 0x00000010  # DISPLAYSETTINGS
    | 0x00000020  # GLOBALATOMS
    | 0x00000040  # DESKTOP
    | 0x00000080  # EXITWINDOWS
)

_TICKS_PER_SECOND = 10_000_000  # 100-nanosecond intervals


@dataclass(frozen=True)
class JobLimits:
    memory_bytes: int = 256 * 1024 * 1024
    job_memory_bytes: int = 256 * 1024 * 1024
    active_process_limit: int = 1
    cpu_time_seconds: float | None = 10.0
    restrict_ui: bool = True

    def __post_init__(self) -> None:
        if self.memory_bytes <= 0:
            raise ATRError("native_job", "memory_bytes must be positive")
        if self.job_memory_bytes <= 0:
            raise ATRError("native_job", "job_memory_bytes must be positive")
        if self.active_process_limit < 0:
            raise ATRError("native_job", "active_process_limit must be nonnegative")
        if self.cpu_time_seconds is not None and (
            not math.isfinite(self.cpu_time_seconds) or self.cpu_time_seconds <= 0
        ):
            raise ATRError("native_job", "cpu_time_seconds must be positive and finite")


def recommended_active_process_limit(executable: str | None = None) -> int:
    """Return 2 for Windows venv redirector stubs and 1 for direct base executables."""
    if os.name != "nt":
        return 1
    base_exe = getattr(sys, "_base_executable", sys.executable)
    if executable is None:
        exe_norm = os.path.normcase(os.path.abspath(sys.executable))
        base_norm = os.path.normcase(os.path.abspath(base_exe))
        return 2 if exe_norm != base_norm else 1
    exe_norm = os.path.normcase(os.path.abspath(executable))
    cur_norm = os.path.normcase(os.path.abspath(sys.executable))
    base_norm = os.path.normcase(os.path.abspath(base_exe))
    if exe_norm == cur_norm and cur_norm != base_norm:
        return 2
    path = Path(executable)
    if (path.parent / "pyvenv.cfg").is_file() or (path.parent.parent / "pyvenv.cfg").is_file():
        return 2
    return 1


def _build_kernel32() -> tuple[Any, type[ctypes.Structure], type[ctypes.Structure]]:
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.restype = wintypes.HANDLE
    kernel.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
    kernel.AssignProcessToJobObject.restype = wintypes.BOOL
    kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel.TerminateJobObject.restype = wintypes.BOOL
    kernel.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel.SetInformationJobObject.restype = wintypes.BOOL
    kernel.SetInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        wintypes.LPVOID,
        wintypes.DWORD,
    ]
    kernel.QueryInformationJobObject.restype = wintypes.BOOL
    kernel.QueryInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        wintypes.LPVOID,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel.CloseHandle.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]

    class BasicLimits(ctypes.Structure):
        _fields_ = [
            ("process_time", ctypes.c_longlong),
            ("job_time", ctypes.c_longlong),
            ("flags", wintypes.DWORD),
            ("min_working_set", ctypes.c_size_t),
            ("max_working_set", ctypes.c_size_t),
            ("active_processes", wintypes.DWORD),
            ("affinity", ctypes.c_size_t),
            ("priority", wintypes.DWORD),
            ("scheduling", wintypes.DWORD),
        ]

    class ExtendedLimits(ctypes.Structure):
        _fields_ = [
            ("basic", BasicLimits),
            ("io", ctypes.c_ulonglong * 6),
            ("process_memory", ctypes.c_size_t),
            ("job_memory", ctypes.c_size_t),
            ("peak_process_memory", ctypes.c_size_t),
            ("peak_job_memory", ctypes.c_size_t),
        ]

    class BasicUIRestrictions(ctypes.Structure):
        _fields_ = [("ui_restrictions_class", wintypes.DWORD)]

    return kernel, ExtendedLimits, BasicUIRestrictions


class WindowsJob:
    """Managed Windows Job Object enforcing memory, CPU, process, and UI limits."""

    def __init__(self, limits: JobLimits | None = None) -> None:
        if os.name != "nt":
            raise ATRError("native_job", "Windows Job Objects are only supported on Windows")
        self.limits = (
            limits
            if limits is not None
            else JobLimits(active_process_limit=recommended_active_process_limit())
        )
        self._lock = threading.Lock()
        self._closed = False
        self._ui_restricted = False
        self._ui_error: int | None = None
        self._assigned_pids: list[int] = []

        kernel, extended_cls, ui_cls = _build_kernel32()
        self._kernel = kernel
        self._extended_cls = extended_cls
        self._ui_cls = ui_cls

        handle = kernel.CreateJobObjectW(None, None)
        if not handle:
            err = ctypes.get_last_error()
            raise ATRError("native_job", f"CreateJobObjectW failed (winerror={err})")
        self._handle: Any = handle

        flags = (
            JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            | JOB_OBJECT_LIMIT_PROCESS_MEMORY
            | JOB_OBJECT_LIMIT_JOB_MEMORY
        )
        info = extended_cls()
        info.process_memory = self.limits.memory_bytes
        info.job_memory = self.limits.job_memory_bytes
        if self.limits.active_process_limit >= 1:
            flags |= JOB_OBJECT_LIMIT_ACTIVE_PROCESS
            info.basic.active_processes = self.limits.active_process_limit
        if self.limits.cpu_time_seconds is not None:
            flags |= JOB_OBJECT_LIMIT_JOB_TIME
            info.basic.job_time = max(1, int(self.limits.cpu_time_seconds * _TICKS_PER_SECOND))
        info.basic.flags = flags
        self._flags = flags

        if not kernel.SetInformationJobObject(
            self._handle,
            JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
            ctypes.byref(info),
            ctypes.sizeof(info),
        ):
            err = ctypes.get_last_error()
            self.close()
            raise ATRError(
                "native_job",
                f"failed to apply mandatory Windows Job limits (winerror={err})",
            )

        if self.limits.restrict_ui:
            ui = ui_cls()
            ui.ui_restrictions_class = JOB_OBJECT_UILIMIT_ALL
            if kernel.SetInformationJobObject(
                self._handle,
                JOB_OBJECT_BASIC_UI_RESTRICTIONS,
                ctypes.byref(ui),
                ctypes.sizeof(ui),
            ):
                self._ui_restricted = True
            else:
                # Nested Windows Jobs may deny UI restriction changes; record honestly.
                self._ui_restricted = False
                self._ui_error = ctypes.get_last_error()

    def assign(self, process: subprocess.Popen[bytes]) -> None:
        with self._lock:
            if self._closed or not self._handle:
                raise ATRError("native_job", "cannot assign process to a closed Windows Job")
            process_handle = getattr(process, "_handle", None)
            if process_handle is None:
                raise ATRError("native_job", "subprocess does not expose a Windows handle")
            if not self._kernel.AssignProcessToJobObject(self._handle, int(process_handle)):
                err = ctypes.get_last_error()
                raise ATRError(
                    "native_job",
                    f"AssignProcessToJobObject failed for pid {process.pid} (winerror={err})",
                )
            self._assigned_pids.append(process.pid)

    def terminate(self, exit_code: int = 1) -> None:
        with self._lock:
            if self._closed or not self._handle:
                return
            self._kernel.TerminateJobObject(self._handle, int(exit_code))

    def close(self) -> None:
        with self._lock:
            if self._closed or not self._handle:
                return
            self._closed = True
            handle = self._handle
            self._handle = None
            self._kernel.CloseHandle(handle)

    def effective_limits(self) -> dict[str, Any]:
        with self._lock:
            result: dict[str, Any] = {
                "platform": sys.platform,
                "kill_on_job_close": bool(self._flags & JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE),
                "memory_bytes": self.limits.memory_bytes,
                "job_memory_bytes": self.limits.job_memory_bytes,
                "active_process_limit": self.limits.active_process_limit,
                "cpu_time_seconds": self.limits.cpu_time_seconds,
                "ui_requested": self.limits.restrict_ui,
                "ui_restricted": self._ui_restricted,
                "ui_error": self._ui_error,
                "flags": self._flags,
                "assigned_pids": list(self._assigned_pids),
                "closed": self._closed,
                "os_verified": False,
            }
            if not self._closed and self._handle:
                from ctypes import wintypes

                queried = self._extended_cls()
                returned = wintypes.DWORD(0)
                if self._kernel.QueryInformationJobObject(
                    self._handle,
                    JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                    ctypes.byref(queried),
                    ctypes.sizeof(queried),
                    ctypes.byref(returned),
                ):
                    q_flags = int(queried.basic.flags)
                    result["os_verified"] = True
                    result["flags"] = q_flags
                    result["kill_on_job_close"] = bool(
                        q_flags & JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
                    )
                    if q_flags & JOB_OBJECT_LIMIT_PROCESS_MEMORY:
                        result["memory_bytes"] = int(queried.process_memory)
                    if q_flags & JOB_OBJECT_LIMIT_JOB_MEMORY:
                        result["job_memory_bytes"] = int(queried.job_memory)
                    if q_flags & JOB_OBJECT_LIMIT_ACTIVE_PROCESS:
                        result["active_process_limit"] = int(queried.basic.active_processes)
                    if q_flags & JOB_OBJECT_LIMIT_JOB_TIME:
                        result["cpu_time_seconds"] = (
                            int(queried.basic.job_time) / _TICKS_PER_SECOND
                        )
            return result

    def __enter__(self) -> WindowsJob:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


def attach_windows_job(
    process: subprocess.Popen[bytes],
    limits: JobLimits | None = None,
) -> WindowsJob | None:
    """Create and attach a hardened Windows Job Object to ``process``.

    Returns ``None`` on non-Windows platforms. On Windows, fails closed by
    killing the subprocess and closing pipes before raising ``ATRError``.
    """
    if os.name != "nt":
        return None
    job: WindowsJob | None = None
    try:
        job = WindowsJob(limits)
        job.assign(process)
        return job
    except BaseException:
        if job is not None:
            job.close()
        try:
            process.kill()
        except OSError:
            pass
        try:
            process.wait(timeout=5)
        except (OSError, subprocess.SubprocessError):
            pass
        for pipe in (process.stdin, process.stdout, process.stderr):
            if pipe is not None:
                try:
                    pipe.close()
                except OSError:
                    pass
        raise
