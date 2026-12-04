"""适度提高自管语音服务的 Windows GPU 调度优先级，不改变推理参数。"""

from __future__ import annotations

import ctypes
import os


def set_gpu_priority(pid: int, priority: str) -> int:
    """设置并读回 WDDM 优先级；2=normal，3=above_normal。"""
    if priority not in {"normal", "above_normal"}:
        raise ValueError("voice.gpu_priority 只支持 normal / above_normal")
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

    # 只请求查询与设置进程信息的权限；不提权，不使用实时/高优先级。
    handle = kernel.OpenProcess(0x0400 | 0x0200, False, int(pid))
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    target = 3 if priority == "above_normal" else 2
    try:
        status = set_priority(handle, target)
        if status != 0:
            raise OSError(f"设置 GPU 优先级失败：NTSTATUS 0x{status & 0xffffffff:08x}")
        actual = ctypes.c_int()
        status = get_priority(handle, ctypes.byref(actual))
        if status != 0:
            raise OSError(f"查询 GPU 优先级失败：NTSTATUS 0x{status & 0xffffffff:08x}")
        if actual.value != target:
            raise OSError(f"GPU 优先级未生效：请求 {target}，实际 {actual.value}")
        return actual.value
    finally:
        kernel.CloseHandle(handle)
