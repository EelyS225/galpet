"""设置并读回自管语音服务的 Windows GPU 调度优先级。"""

from __future__ import annotations

import ctypes
import logging
import os
from contextlib import contextmanager


GPU_PRIORITIES = {"normal": 2, "above_normal": 3, "high": 4}
log = logging.getLogger(__name__)


@contextmanager
def _priority_access(pid: int):
    if os.name != "nt":
        raise OSError("GPU 调度优先级仅支持 Windows WDDM")
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    gdi = ctypes.WinDLL("gdi32")
    get_priority = gdi.D3DKMTGetProcessSchedulingPriorityClass
    get_priority.argtypes = [wintypes.HANDLE, ctypes.POINTER(ctypes.c_int)]
    get_priority.restype = ctypes.c_long
    set_priority = gdi.D3DKMTSetProcessSchedulingPriorityClass
    set_priority.argtypes = [wintypes.HANDLE, ctypes.c_int]
    set_priority.restype = ctypes.c_long

    # 只请求查询和设置此进程信息的权限。
    handle = kernel.OpenProcess(0x0400 | 0x0200, False, int(pid))
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        yield handle, get_priority, set_priority
    finally:
        kernel.CloseHandle(handle)


def _read_priority(handle, get_priority) -> int:
    actual = ctypes.c_int()
    status = get_priority(handle, ctypes.byref(actual))
    if status != 0:
        raise OSError(f"查询 GPU 优先级失败：NTSTATUS 0x{status & 0xffffffff:08x}")
    return actual.value


def _write_priority(handle, get_priority, set_priority, target: int) -> int:
    status = set_priority(handle, target)
    if status != 0:
        raise OSError(f"设置 GPU 优先级失败：NTSTATUS 0x{status & 0xffffffff:08x}")
    actual = _read_priority(handle, get_priority)
    if actual != target:
        raise OSError(f"GPU 优先级未生效：请求 {target}，实际 {actual}")
    return actual


def set_gpu_priority(pid: int, priority: str) -> int:
    """设置并读回 WDDM 优先级。"""
    if priority not in GPU_PRIORITIES:
        raise ValueError("GPU 调度优先级只支持 normal / above_normal / high")
    with _priority_access(pid) as (handle, get_priority, set_priority):
        return _write_priority(handle, get_priority, set_priority, GPU_PRIORITIES[priority])


@contextmanager
def boost_gpu_priority(pid: int, priority: str):
    """成功时返回实际档位，退出时通过同一个进程句柄恢复原值。"""
    target = GPU_PRIORITIES[priority]
    with _priority_access(pid) as (handle, get_priority, set_priority):
        original = _read_priority(handle, get_priority)
        if original >= target:
            yield original
            return
        try:
            yield _write_priority(handle, get_priority, set_priority, target)
        finally:
            try:
                _write_priority(handle, get_priority, set_priority, original)
            except OSError as exc:
                log.debug("恢复 TTS GPU 优先级失败（pid=%d）：%s", pid, exc)
