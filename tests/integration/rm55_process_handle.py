"""Exact Windows child process identity and kill, adapted from RM-152's accepted gate."""

from __future__ import annotations

import ctypes
import json
import subprocess
from typing import Any


def process_record(pid: int) -> dict[str, Any] | None:
    script = (
        "Get-CimInstance Win32_Process -Filter 'ProcessId = "
        + str(pid)
        + "' | Select-Object ProcessId,ParentProcessId,CommandLine,ExecutablePath,CreationDate "
        "| ConvertTo-Json -Compress"
    )
    result = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if result.returncode or not result.stdout.strip():
        return None
    row = json.loads(result.stdout)
    assert isinstance(row, dict) and int(row["ProcessId"]) == pid
    return row


def command_args(command: str) -> list[str]:
    count = ctypes.c_int()
    shell = ctypes.WinDLL("shell32", use_last_error=True)
    shell.CommandLineToArgvW.argtypes = (ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_int))
    shell.CommandLineToArgvW.restype = ctypes.POINTER(ctypes.c_wchar_p)
    pointer = shell.CommandLineToArgvW(command, ctypes.byref(count))
    if not pointer:
        raise OSError(ctypes.get_last_error(), "cannot inspect owned child argv")
    try:
        return [pointer[i] for i in range(count.value)]
    finally:
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.LocalFree.argtypes = (ctypes.c_void_p,)
        kernel.LocalFree.restype = ctypes.c_void_p
        assert not kernel.LocalFree(ctypes.cast(pointer, ctypes.c_void_p))


def runtime_handle(pid: int, *, terminate: bool = True) -> int:
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = (ctypes.c_uint, ctypes.c_int, ctypes.c_uint)
    kernel.OpenProcess.restype = ctypes.c_void_p
    access = 0x00100000 | 0x1000 | (0x0001 if terminate else 0)
    handle = kernel.OpenProcess(access, 0, pid)
    if not handle:
        raise OSError(ctypes.get_last_error(), "cannot open exact owned runtime PID")
    return int(handle)


def creation_ticks(handle: int) -> int:
    class FileTime(ctypes.Structure):
        _fields_ = [("low", ctypes.c_uint32), ("high", ctypes.c_uint32)]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetProcessTimes.argtypes = (
        ctypes.c_void_p,
        ctypes.POINTER(FileTime),
        ctypes.POINTER(FileTime),
        ctypes.POINTER(FileTime),
        ctypes.POINTER(FileTime),
    )
    kernel.GetProcessTimes.restype = ctypes.c_int
    created, exited, kernel_time, user_time = FileTime(), FileTime(), FileTime(), FileTime()
    assert kernel.GetProcessTimes(
        handle,
        ctypes.byref(created),
        ctypes.byref(exited),
        ctypes.byref(kernel_time),
        ctypes.byref(user_time),
    )
    return (created.high << 32) | created.low


def close_handle(handle: int) -> None:
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CloseHandle.argtypes = (ctypes.c_void_p,)
    kernel.CloseHandle.restype = ctypes.c_int
    assert kernel.CloseHandle(handle)


def wait_runtime_exit(handle: int, expected_code: int | None = None) -> int:
    """Observe an already owned runtime's exit through its retained query handle."""
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.WaitForSingleObject.argtypes = (ctypes.c_void_p, ctypes.c_uint)
    kernel.GetExitCodeProcess.argtypes = (ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint))
    assert kernel.WaitForSingleObject(handle, 10000) == 0
    code = ctypes.c_uint()
    assert kernel.GetExitCodeProcess(handle, ctypes.byref(code))
    if expected_code is not None:
        assert code.value == expected_code
    return int(code.value)


def runtime_exited(handle: int) -> bool:
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.WaitForSingleObject.argtypes = (ctypes.c_void_p, ctypes.c_uint)
    result = kernel.WaitForSingleObject(handle, 0)
    if result not in {0, 258}:
        raise OSError(ctypes.get_last_error(), "cannot query owned runtime state")
    return result == 0


def terminate_retained_on_error(handle: int, process: subprocess.Popen[bytes]) -> int:
    """Settle a verified retained handle if the normal kill helper itself fails."""
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.TerminateProcess.argtypes = (ctypes.c_void_p, ctypes.c_uint)
    terminated = kernel.TerminateProcess(handle, 0xE157)
    code = wait_runtime_exit(handle)
    if terminated:
        assert code == 0xE157
    process.wait(timeout=10)
    return code


def kill_runtime(
    pid: int, parent_pid: int, process: subprocess.Popen[bytes], handle: int
) -> dict[str, int]:
    assert (pid == process.pid or parent_pid == process.pid) and pid > 0
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.TerminateProcess.argtypes = (ctypes.c_void_p, ctypes.c_uint)
    kernel.WaitForSingleObject.argtypes = (ctypes.c_void_p, ctypes.c_uint)
    kernel.GetExitCodeProcess.argtypes = (ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint))
    assert kernel.TerminateProcess(handle, 0xE155)
    assert kernel.WaitForSingleObject(handle, 10000) == 0
    code = ctypes.c_uint()
    assert kernel.GetExitCodeProcess(handle, ctypes.byref(code))
    assert code.value == 0xE155
    process.wait(timeout=10)
    return {
        "runtime_pid": pid,
        "launcher_pid": process.pid,
        "runtime_exit": int(code.value),
        "launcher_exit": int(process.returncode),
    }
