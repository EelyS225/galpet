"""Windows 逐像素透明的置顶覆盖层。

Tk 的色键窗口（`-transparentcolor`）只能做二值透明：半透明柔光要么被
Alpha 抖动成白色颗粒，要么被合成为比桌面更深的色块。柔光想“真的半透明”，
只能绕开 Tk 的绘制，用 Win32 layered window（`UpdateLayeredWindow`）把
Pillow 的 RGBA 帧按逐像素 Alpha 直接贴到桌面上。

这个窗口是置顶、点击穿透（`WS_EX_TRANSPARENT`）且不抢焦点的，只负责
显示 Fairy 眼周围的光环；非 Windows 或调用失败时 `update()` 返回 False，
调用方自行降级。
"""

from __future__ import annotations

import ctypes
import logging
import sys

from PIL import Image, ImageChops

log = logging.getLogger(__name__)

_ULW_ALPHA = 0x00000002
_BI_RGB = 0
_AC_SRC_OVER = 0
_AC_SRC_ALPHA = 1
_SWP_NOMOVE = 0x0002
_SWP_NOSIZE = 0x0001
_SWP_NOACTIVATE = 0x0010
_HWND_TOPMOST = -1
_HWND_NOTOPMOST = -2
_SW_SHOWNOACTIVATE = 4
_WS_POPUP = 0x80000000
_WS_EX_TOPMOST = 0x00000008
_WS_EX_TRANSPARENT = 0x00000020
_WS_EX_LAYERED = 0x00080000
_WS_EX_TOOLWINDOW = 0x00000080
_WS_EX_NOACTIVATE = 0x08000000

if sys.platform == "win32":
    from ctypes import wintypes

    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    _WNDPROC = ctypes.WINFUNCTYPE(
        ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT,
        ctypes.c_size_t, ctypes.c_ssize_t,
    )

    class _WNDCLASSEXW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.UINT),
            ("style", wintypes.UINT),
            ("lpfnWndProc", _WNDPROC),
            ("cbClsExtra", ctypes.c_int),
            ("cbWndExtra", ctypes.c_int),
            ("hInstance", wintypes.HINSTANCE),
            ("hIcon", wintypes.HICON),
            ("hCursor", wintypes.HANDLE),
            ("hbrBackground", wintypes.HBRUSH),
            ("lpszMenuName", wintypes.LPCWSTR),
            ("lpszClassName", wintypes.LPCWSTR),
            ("hIconSm", wintypes.HICON),
        ]

    class _BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [
            ("biSize", wintypes.DWORD),
            ("biWidth", ctypes.c_int),
            ("biHeight", ctypes.c_int),
            ("biPlanes", wintypes.WORD),
            ("biBitCount", wintypes.WORD),
            ("biCompression", wintypes.DWORD),
            ("biSizeImage", wintypes.DWORD),
            ("biXPelsPerMeter", ctypes.c_int),
            ("biYPelsPerMeter", ctypes.c_int),
            ("biClrUsed", wintypes.DWORD),
            ("biClrImportant", wintypes.DWORD),
        ]

    class _BITMAPINFO(ctypes.Structure):
        _fields_ = [
            ("bmiHeader", _BITMAPINFOHEADER),
            ("bmiColors", wintypes.DWORD * 3),
        ]

    class _BLENDFUNCTION(ctypes.Structure):
        _fields_ = [
            ("BlendOp", ctypes.c_ubyte),
            ("BlendFlags", ctypes.c_ubyte),
            ("SourceConstantAlpha", ctypes.c_ubyte),
            ("AlphaFormat", ctypes.c_ubyte),
        ]

    _user32.DefWindowProcW.argtypes = [
        wintypes.HWND, wintypes.UINT, ctypes.c_size_t, ctypes.c_ssize_t,
    ]
    _user32.DefWindowProcW.restype = ctypes.c_ssize_t
    _user32.RegisterClassExW.argtypes = [ctypes.POINTER(_WNDCLASSEXW)]
    _user32.RegisterClassExW.restype = wintypes.WORD
    _user32.CreateWindowExW.argtypes = [
        wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, ctypes.c_void_p,
    ]
    _user32.CreateWindowExW.restype = wintypes.HWND
    _user32.DestroyWindow.argtypes = [wintypes.HWND]
    _user32.DestroyWindow.restype = wintypes.BOOL
    _user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    _user32.ShowWindow.restype = wintypes.BOOL
    _user32.SetWindowPos.argtypes = [
        wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
        ctypes.c_int, ctypes.c_int, wintypes.UINT,
    ]
    _user32.SetWindowPos.restype = wintypes.BOOL
    _user32.GetDC.argtypes = [wintypes.HWND]
    _user32.GetDC.restype = wintypes.HDC
    _user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
    _user32.ReleaseDC.restype = ctypes.c_int
    _user32.UpdateLayeredWindow.argtypes = [
        wintypes.HWND, wintypes.HDC, ctypes.POINTER(wintypes.POINT),
        ctypes.POINTER(wintypes.SIZE), wintypes.HDC,
        ctypes.POINTER(wintypes.POINT), wintypes.DWORD,
        ctypes.POINTER(_BLENDFUNCTION), wintypes.DWORD,
    ]
    _user32.UpdateLayeredWindow.restype = wintypes.BOOL

    _gdi32.CreateDIBSection.argtypes = [
        wintypes.HDC, ctypes.POINTER(_BITMAPINFO), wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p), wintypes.HANDLE, wintypes.DWORD,
    ]
    _gdi32.CreateDIBSection.restype = wintypes.HANDLE
    _gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
    _gdi32.CreateCompatibleDC.restype = wintypes.HDC
    _gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HANDLE]
    _gdi32.SelectObject.restype = wintypes.HANDLE
    _gdi32.DeleteObject.argtypes = [wintypes.HANDLE]
    _gdi32.DeleteObject.restype = wintypes.BOOL
    _gdi32.DeleteDC.argtypes = [wintypes.HDC]
    _gdi32.DeleteDC.restype = wintypes.BOOL
    _gdi32.GdiFlush.argtypes = []
    _gdi32.GdiFlush.restype = wintypes.BOOL

    _kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    _kernel32.GetModuleHandleW.restype = wintypes.HINSTANCE
else:  # pragma: no cover - 仅 Windows 有该能力
    _user32 = None


def _premultiplied_bgra(image: Image.Image) -> tuple[bytes, int, int]:
    """RGBA → Windows layered window 需要的预乘 BGRA。"""
    rgba = image.convert("RGBA")
    width, height = rgba.size
    alpha = rgba.getchannel("A")
    red, green, blue = rgba.convert("RGB").split()
    premultiplied = Image.merge(
        "RGBA",
        (
            ImageChops.multiply(red, alpha),
            ImageChops.multiply(green, alpha),
            ImageChops.multiply(blue, alpha),
            alpha,
        ),
    )
    return premultiplied.tobytes("raw", "BGRA"), width, height


class LayeredOverlay:
    """一个置顶、点击穿透、逐像素透明的覆盖窗口。"""

    def __init__(self, class_name: str = "GalpetLayeredOverlay") -> None:
        # 每个实例用独立窗口类，避免复用到已释放的旧 WndProc 回调。
        self._class_name = f"{class_name}_{id(self):x}"
        self._hwnd: int | None = None
        self._wndproc = None
        self._broken = _user32 is None

    @property
    def available(self) -> bool:
        return not self._broken

    def update(
        self, image: Image.Image, x: int, y: int, *, raise_topmost: bool = True,
    ) -> bool:
        """把 RGBA 图像贴到屏幕坐标 (x, y)；失败时关闭本层并返回 False。"""
        if self._broken:
            return False
        try:
            if self._hwnd is None:
                self._create()
            self._paint(image, x, y, raise_topmost)
            return True
        except Exception as exc:  # noqa: BLE001 - 任何 Win32 异常都降级
            log.warning("逐像素透明覆盖层不可用，改用色键渲染：%s", exc)
            self.close()
            self._broken = True
            return False

    def set_topmost(self, topmost: bool) -> None:
        """让覆盖层在置顶窗口之上（True）或退回普通层（False）。"""
        if self._hwnd is None:
            return
        _user32.SetWindowPos(
            self._hwnd, _HWND_TOPMOST if topmost else _HWND_NOTOPMOST,
            0, 0, 0, 0, _SWP_NOMOVE | _SWP_NOSIZE | _SWP_NOACTIVATE,
        )

    def close(self) -> None:
        if self._hwnd is not None:
            try:
                _user32.DestroyWindow(self._hwnd)
            except Exception:  # noqa: BLE001
                pass
            self._hwnd = None

    # ------------------------------------------------------------- internals
    def _create(self) -> None:
        self._wndproc = _WNDPROC(self._window_proc)
        instance = _kernel32.GetModuleHandleW(None)
        window_class = _WNDCLASSEXW()
        window_class.cbSize = ctypes.sizeof(_WNDCLASSEXW)
        window_class.lpfnWndProc = self._wndproc
        window_class.hInstance = instance
        window_class.lpszClassName = self._class_name
        if not _user32.RegisterClassExW(ctypes.byref(window_class)):
            # 同类窗口类重复注册（多个桌宠实例）不算错误。
            error = ctypes.get_last_error()
            if error != 1410:
                raise ctypes.WinError(error)
        ex_style = (
            _WS_EX_LAYERED | _WS_EX_TRANSPARENT | _WS_EX_TOPMOST
            | _WS_EX_TOOLWINDOW | _WS_EX_NOACTIVATE
        )
        handle = _user32.CreateWindowExW(
            ex_style, self._class_name, "", _WS_POPUP,
            0, 0, 1, 1, None, None, instance, None,
        )
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())
        self._hwnd = handle

    def _window_proc(self, hwnd, message, wparam, lparam):
        return _user32.DefWindowProcW(hwnd, message, wparam, lparam)

    def _paint(
        self, image: Image.Image, x: int, y: int, raise_topmost: bool,
    ) -> None:
        data, width, height = _premultiplied_bgra(image)
        if width <= 0 or height <= 0:
            return

        info = _BITMAPINFO()
        header = info.bmiHeader
        header.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        header.biWidth = width
        header.biHeight = -height  # 负值表示自上而下
        header.biPlanes = 1
        header.biBitCount = 32
        header.biCompression = _BI_RGB

        bits = ctypes.c_void_p()
        screen = _user32.GetDC(None)
        dib = None
        memory = None
        previous = None
        try:
            dib = _gdi32.CreateDIBSection(
                screen, ctypes.byref(info), _BI_RGB, ctypes.byref(bits), None, 0,
            )
            if not dib:
                raise ctypes.WinError(ctypes.get_last_error())
            memory = _gdi32.CreateCompatibleDC(screen)
            if not memory:
                raise ctypes.WinError(ctypes.get_last_error())
            previous = _gdi32.SelectObject(memory, dib) or None
            buffer = ctypes.create_string_buffer(data, len(data))
            ctypes.memmove(bits, buffer, len(data))
            _gdi32.GdiFlush()

            size = wintypes.SIZE(width, height)
            source = wintypes.POINT(0, 0)
            destination = wintypes.POINT(int(x), int(y))
            # AC_SRC_OVER + AC_SRC_ALPHA：源像素已预乘 Alpha。
            blend = _BLENDFUNCTION(_AC_SRC_OVER, 0, 255, _AC_SRC_ALPHA)
            if not _user32.UpdateLayeredWindow(
                self._hwnd, screen, ctypes.byref(destination),
                ctypes.byref(size), memory, ctypes.byref(source),
                0, ctypes.byref(blend), _ULW_ALPHA,
            ):
                raise ctypes.WinError(ctypes.get_last_error())
            # 气泡也是 topmost；光环要压在它上面，越过对话框显示。
            if raise_topmost:
                self.set_topmost(True)
            _user32.ShowWindow(self._hwnd, _SW_SHOWNOACTIVATE)
        finally:
            if memory:
                if previous:
                    _gdi32.SelectObject(memory, previous)
                _gdi32.DeleteDC(memory)
            if dib:
                _gdi32.DeleteObject(dib)
            _user32.ReleaseDC(None, screen)


__all__ = ["LayeredOverlay"]
