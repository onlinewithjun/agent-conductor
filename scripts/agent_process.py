"""Deadline-bound subprocesses shared by workers and parent-side verification."""
import asyncio
from contextlib import suppress
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
from threading import Event
import time


class Cancelled(RuntimeError):
    pass


@dataclass
class ProcessResult:
    returncode: int
    stdout: str
    stderr: str
    timed_out: bool = False


def stop_process(process):
    if os.name == "nt":
        system_root = Path(os.environ.get("SystemRoot", r"C:\Windows"))
        try:
            subprocess.run(
                [str(system_root / "System32/taskkill.exe"), "/PID", str(process.pid), "/T", "/F"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=5,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass
        if process.poll() is None:
            process.kill()
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    process.wait()


def run_process(command, root, timeout, *, prompt=None, env=None, cancel: Event | None = None,
                on_tick=None, capture_limit=None):
    if cancel is not None and cancel.is_set():
        raise Cancelled("request cancelled")
    deadline = time.monotonic() + timeout
    # File-backed streams avoid hanging on inherited pipe handles during timeout cleanup.
    with tempfile.TemporaryDirectory(prefix="agent-process-", ignore_cleanup_errors=True) as directory:
        output = Path(directory) / "stdout"
        errors = Path(directory) / "stderr"
        with tempfile.TemporaryFile() as input_file, output.open("wb") as stdout, errors.open("wb") as stderr:
            if prompt is not None:
                input_file.write(prompt.encode("utf-8"))
                input_file.seek(0)
            with subprocess.Popen(
                command, cwd=root, stdin=input_file, stdout=stdout, stderr=stderr,
                env=env, start_new_session=os.name != "nt",
            ) as process, output.open("rb") as reader:
                timed_out = False
                try:
                    while process.poll() is None:
                        if cancel is not None and cancel.is_set():
                            raise Cancelled("request cancelled")
                        seconds_left = deadline - time.monotonic()
                        if seconds_left <= 0:
                            timed_out = True
                            stop_process(process)
                            break
                        try:
                            process.wait(timeout=min(0.3, seconds_left))
                        except subprocess.TimeoutExpired:
                            if on_tick:
                                on_tick(reader)
                except BaseException:
                    if process.poll() is None:
                        stop_process(process)
                    raise
        return ProcessResult(
            process.returncode, read_capture(output, capture_limit), read_capture(errors, capture_limit), timed_out,
        )


def read_capture(path, limit):
    with path.open("rb") as stream:
        if limit is not None:
            size = stream.seek(0, os.SEEK_END)
            stream.seek(max(0, size - limit))
        return stream.read().decode("utf-8-sig", errors="replace")


if os.name == "nt":
    class _IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_uint64),
            ("WriteOperationCount", ctypes.c_uint64),
            ("OtherOperationCount", ctypes.c_uint64),
            ("ReadTransferCount", ctypes.c_uint64),
            ("WriteTransferCount", ctypes.c_uint64),
            ("OtherTransferCount", ctypes.c_uint64),
        ]

    class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
            ("IoInfo", _IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    _kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    _kernel32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    _kernel32.SetInformationJobObject.restype = wintypes.BOOL
    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    _kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
    _kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _kernel32.TerminateJobObject.restype = wintypes.BOOL
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL

    _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
    _JOB_OBJECT_EXTENDED_LIMIT_INFO = 9
    _PROCESS_SET_QUOTA = 0x0100
    _PROCESS_TERMINATE = 0x0001


def attach_windows_job(pid: int) -> int | None:
    """Attach a Windows Job Object with KILL_ON_JOB_CLOSE to pid, or None if unavailable."""
    if os.name != "nt" or not pid:
        return None
    job = None
    proc_handle = None
    try:
        job = _kernel32.CreateJobObjectW(None, None)
        if not job:
            return None
        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not _kernel32.SetInformationJobObject(
            job, _JOB_OBJECT_EXTENDED_LIMIT_INFO, ctypes.byref(info), ctypes.sizeof(info)
        ):
            _kernel32.CloseHandle(job)
            return None
        proc_handle = _kernel32.OpenProcess(_PROCESS_SET_QUOTA | _PROCESS_TERMINATE, False, int(pid))
        if not proc_handle:
            _kernel32.CloseHandle(job)
            return None
        if not _kernel32.AssignProcessToJobObject(job, proc_handle):
            _kernel32.CloseHandle(job)
            return None
        return int(job)
    except Exception:
        if job:
            with suppress(Exception):
                _kernel32.CloseHandle(job)
        return None
    finally:
        if proc_handle:
            with suppress(Exception):
                _kernel32.CloseHandle(proc_handle)


def terminate_windows_job(job_handle: int | None) -> None:
    """Terminate all processes in a Windows Job Object and close its handle."""
    if os.name != "nt" or not job_handle:
        return
    try:
        _kernel32.TerminateJobObject(wintypes.HANDLE(job_handle), 1)
    except Exception:
        pass
    finally:
        with suppress(Exception):
            _kernel32.CloseHandle(wintypes.HANDLE(job_handle))


async def terminate_async_process_tree(proc, job_handle: int | None = None) -> None:
    """Terminate an asyncio subprocess and all descendants reliably on Windows/POSIX."""
    if proc is None:
        terminate_windows_job(job_handle)
        return
    if os.name == "nt":
        pid = getattr(proc, "pid", None)
        if job_handle:
            await asyncio.to_thread(terminate_windows_job, job_handle)
        if getattr(proc, "returncode", None) is None or not job_handle:
            if pid:
                system_root = Path(os.environ.get("SystemRoot", r"C:\Windows"))
                with suppress(OSError, subprocess.SubprocessError):
                    await asyncio.to_thread(
                        subprocess.run,
                        [str(system_root / "System32/taskkill.exe"), "/PID", str(pid), "/T", "/F"],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=5,
                    )
        if getattr(proc, "returncode", None) is None:
            with suppress(ProcessLookupError, OSError):
                proc.kill()
        with suppress(asyncio.TimeoutError, ProcessLookupError, OSError):
            await asyncio.wait_for(proc.wait(), timeout=2.5)
    else:
        if getattr(proc, "returncode", None) is None:
            with suppress(ProcessLookupError, OSError):
                os.killpg(proc.pid, signal.SIGKILL)
        with suppress(asyncio.TimeoutError, ProcessLookupError, OSError):
            await asyncio.wait_for(proc.wait(), timeout=2.5)


