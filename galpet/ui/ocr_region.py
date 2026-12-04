"""在游戏客户区截图上拖拽选择 OCR 范围；只在内存中保存预览。"""
from __future__ import annotations

import tkinter as tk

from PIL import ImageGrab, ImageTk

from galpet.ocr import Region


def selection_region(start, end, width: int, height: int) -> Region | None:
    left, right = sorted(max(0, min(width, p[0])) for p in (start, end))
    top, bottom = sorted(max(0, min(height, p[1])) for p in (start, end))
    if right - left < 40 or bottom - top < 20:
        return None
    return Region(left / width, top / height, right / width, bottom / height)


class OCRRegionSelector:
    def __init__(self, parent, process: str, on_finish):
        # 复用采集器的窗口定位，避免边框、标题栏和截图使用不同坐标系。
        from galpet.ocr_capture import USER32, client_rect, find_window
        import ctypes
        from ctypes import wintypes

        USER32.IsIconic.argtypes = [wintypes.HWND]
        USER32.GetParent.argtypes = [wintypes.HWND]
        USER32.GetParent.restype = wintypes.HWND
        USER32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int,
                                       ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT]

        target = find_window(process)
        rect = client_rect(target[1]) if target else None
        if rect is None or rect.width < 320 or rect.height < 240 or USER32.IsIconic(target[1]):
            raise ValueError("请先打开游戏并显示字幕，再框选识别区域")
        self.on_finish = on_finish
        self.width, self.height = rect.width, rect.height
        self.start = None
        self.closed = False
        with ImageGrab.grab(bbox=(rect.left, rect.top, rect.right, rect.bottom), all_screens=True) as image:
            self.preview = ImageTk.PhotoImage(image, master=parent)
        self.window = tk.Toplevel(parent)
        self.window.withdraw()
        self.window.overrideredirect(True)
        self.window.attributes("-topmost", True)
        self.window.geometry(f"{self.width}x{self.height}")
        self.canvas = tk.Canvas(self.window, highlightthickness=0, cursor="crosshair")
        self.canvas.pack(fill="both", expand=True)
        self.canvas.create_image(0, 0, image=self.preview, anchor="nw")
        self.canvas.create_rectangle(12, 12, min(self.width - 12, 920), 68, fill="#14202d", outline="")
        self.canvas.create_text(28, 40, anchor="w", fill="white", font=("Microsoft YaHei UI", 14),
            text="拖拽框住姓名和完整正文，松开保存；Esc / 右键取消")
        self.outline = self.canvas.create_rectangle(0, 0, 0, 0, outline="#85caff", width=3)
        self.canvas.bind("<ButtonPress-1>", self._press)
        self.canvas.bind("<B1-Motion>", self._drag)
        self.canvas.bind("<ButtonRelease-1>", self._release)
        self.window.bind("<Escape>", lambda _e: self.finish(None))
        self.window.bind("<Button-3>", lambda _e: self.finish(None))
        self.window.protocol("WM_DELETE_WINDOW", lambda: self.finish(None))
        self.window.update_idletasks()
        self.window.deiconify()
        # Win32 使用物理屏幕坐标，负坐标也表示左侧显示器而不是 Tk 的右边距。
        hwnd = USER32.GetParent(self.window.winfo_id()) or self.window.winfo_id()
        USER32.SetWindowPos(ctypes.c_void_p(hwnd), ctypes.c_void_p(-1),
                            rect.left, rect.top, self.width, self.height, 0x0040)
        self.window.lift()
        self.window.focus_force()
        self.window.grab_set()

    def _press(self, event):
        self.start = (event.x, event.y)
        self.canvas.coords(self.outline, event.x, event.y, event.x, event.y)

    def _drag(self, event):
        if self.start:
            self.canvas.coords(self.outline, *self.start,
                               max(0, min(self.width, event.x)), max(0, min(self.height, event.y)))

    def _release(self, event):
        if self.start:
            region = selection_region(self.start, (event.x, event.y), self.width, self.height)
            if region:
                self.finish(region)

    def finish(self, region):
        if self.closed:
            return
        self.closed = True
        self.window.grab_release()
        self.window.destroy()
        self.preview = None
        self.on_finish(region)
