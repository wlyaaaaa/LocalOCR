"""Host physical memory, including the Windows host when running inside WSL."""

import atexit
import os
import platform
import select
import subprocess
import sys
import threading
import time

import psutil

# ComputerInfo reads GlobalMemoryStatusEx in-process (same totals as WMI's
# TotalVisibleMemorySize/FreePhysicalMemory). WMI queries took 0.5-1.6 s each
# on a fully busy host; the direct call stays sub-millisecond. Output is KiB.
_HOST_MEMORY_PROBE_COMMAND = [
    "powershell.exe", "-NoLogo", "-NoProfile", "-NonInteractive", "-Command",
    "$ErrorActionPreference='Stop'; Add-Type -AssemblyName Microsoft.VisualBasic; "
    "while ($null -ne [Console]::ReadLine()) { "
    "$m=New-Object Microsoft.VisualBasic.Devices.ComputerInfo; "
    "[Console]::Out.WriteLine(('{0} {1}' -f ($m.TotalPhysicalMemory -shr 10), "
    "($m.AvailablePhysicalMemory -shr 10))); [Console]::Out.Flush() }",
]
# A warm query answers in milliseconds. Starting the probe means launching
# powershell.exe through WSL interop, which on a busy host can take far longer;
# it gets its own budget so a slow cold start is not reported as unreadable
# memory.
_QUERY_TIMEOUT_SEC = 8
_START_TIMEOUT_SEC = 60
_probe_lock = threading.Lock()
_probe_process = None


def _close_probe() -> None:
    global _probe_process
    process, _probe_process = _probe_process, None
    if process is not None:
        try:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=1)
        finally:
            for stream in (process.stdin, process.stdout):
                if stream is not None:
                    stream.close()


def close_host_memory_probe() -> None:
    with _probe_lock:
        _close_probe()


atexit.register(close_host_memory_probe)


def _probe_host_memory(timeout: float) -> tuple[int, int]:
    """Read host memory within the caller's remaining budget ``timeout``."""
    global _probe_process
    begin = time.monotonic()
    if not _probe_lock.acquire(timeout=min(timeout, _START_TIMEOUT_SEC)):
        raise TimeoutError("Host memory probe is busy")
    try:
        if _probe_process is not None and _probe_process.poll() is not None:
            _close_probe()
        cold = _probe_process is None
        deadline = min(
            begin + timeout,
            time.monotonic() + (_START_TIMEOUT_SEC if cold else _QUERY_TIMEOUT_SEC),
        )
        if cold:
            _probe_process = subprocess.Popen(
                _HOST_MEMORY_PROBE_COMMAND, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, bufsize=0,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
            )
        process = _probe_process
        process.stdin.write(b"\n")
        process.stdin.flush()
        line = b""
        while b"\n" not in line:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([process.stdout], [], [], remaining)[0]:
                raise TimeoutError("Host memory probe timed out")
            chunk = os.read(process.stdout.fileno(), 4096)
            if not chunk:
                raise EOFError("Host memory probe exited")
            line += chunk
            if len(line) > 128:
                raise ValueError("Invalid host physical memory counters")
        total, available = (int(field) * 1024 for field in line.split())
        if total <= 0 or not 0 <= available <= total:
            raise ValueError("Invalid host physical memory counters")
        return total, available
    except BaseException:
        _close_probe()
        raise
    finally:
        _probe_lock.release()


def host_memory_bytes(*, timeout: float = _START_TIMEOUT_SEC) -> tuple[int, int]:
    is_wsl = sys.platform.startswith("linux") and (
        os.environ.get("WSL_INTEROP") or "microsoft" in platform.release().lower()
    )
    if is_wsl:
        total, available = _probe_host_memory(max(0.01, timeout))
    else:
        memory = psutil.virtual_memory()
        total, available = int(memory.total), int(memory.available)
    if total <= 0 or not 0 <= available <= total:
        raise ValueError("Invalid host physical memory counters")
    return total, available
