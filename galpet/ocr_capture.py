"""采集所选游戏前台窗口的对话，并写入其独立数据库。"""

from __future__ import annotations

import argparse
import ctypes
import hashlib
import os
import re
import logging
import uuid
from types import SimpleNamespace
import sys
import time
from ctypes import wintypes
from pathlib import Path

from galpet.ocr import Dialogue, DialogueFilter, DialogueLayout, Region, clean_speaker
from galpet.ocr_control import OCRControl
from galpet.config import load_config
from galpet.core.events import GameEvent
from galpet.core.logging_policy import process_alive
from galpet.memory.store import Store

USER32 = ctypes.WinDLL("user32", use_last_error=True)
KERNEL32 = ctypes.WinDLL("kernel32", use_last_error=True)
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000


class RECT(ctypes.Structure):
    _fields_ = [
        ("left", wintypes.LONG),
        ("top", wintypes.LONG),
        ("right", wintypes.LONG),
        ("bottom", wintypes.LONG),
    ]

    @property
    def width(self) -> int:
        return self.right - self.left

    @property
    def height(self) -> int:
        return self.bottom - self.top


ENUM_PROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
USER32.EnumWindows.argtypes = [ENUM_PROC, wintypes.LPARAM]
USER32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(RECT)]
USER32.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(RECT)]
USER32.ClientToScreen.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
USER32.GetWindowThreadProcessId.argtypes = [
    wintypes.HWND, ctypes.POINTER(wintypes.DWORD)
]
USER32.GetForegroundWindow.restype = wintypes.HWND
USER32.IsWindowVisible.argtypes = [wintypes.HWND]
USER32.IsWindowVisible.restype = wintypes.BOOL
KERNEL32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
KERNEL32.OpenProcess.restype = wintypes.HANDLE
KERNEL32.QueryFullProcessImageNameW.argtypes = [
    wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)
]
KERNEL32.CloseHandle.argtypes = [wintypes.HANDLE]


def enable_dpi_awareness() -> None:
    try:
        if USER32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
            return
    except Exception:
        pass
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
        return
    except Exception:
        pass
    try:
        USER32.SetProcessDPIAware()
    except Exception:
        pass


def process_exe(pid: int) -> str:
    handle = KERNEL32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ""
    try:
        size = wintypes.DWORD(32768)
        buffer = ctypes.create_unicode_buffer(size.value)
        if not KERNEL32.QueryFullProcessImageNameW(
            handle, 0, buffer, ctypes.byref(size)
        ):
            return ""
        return Path(buffer.value).name
    finally:
        KERNEL32.CloseHandle(handle)


def find_window(exe_name: str) -> tuple[int, int, RECT] | None:
    """返回 (pid, hwnd, rect)；选该进程最大的可见顶层窗口。"""
    found: list[tuple[int, int, RECT]] = []

    @ENUM_PROC
    def callback(hwnd, _lparam):
        if not USER32.IsWindowVisible(hwnd):
            return True
        pid = wintypes.DWORD()
        USER32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if process_exe(pid.value).casefold() != exe_name.casefold():
            return True
        rect = RECT()
        if not USER32.GetWindowRect(hwnd, ctypes.byref(rect)):
            return True
        if rect.width < 320 or rect.height < 240:
            return True
        found.append((pid.value, int(hwnd), rect))
        return True

    USER32.EnumWindows(callback, 0)
    if not found:
        return None
    return max(found, key=lambda item: item[2].width * item[2].height)


def foreground_pid() -> int:
    hwnd = USER32.GetForegroundWindow()
    pid = wintypes.DWORD()
    USER32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return pid.value


def client_rect(hwnd: int) -> RECT | None:
    rect = RECT()
    origin = wintypes.POINT(0, 0)
    if not USER32.GetClientRect(hwnd, ctypes.byref(rect)) or not USER32.ClientToScreen(hwnd, ctypes.byref(origin)):
        return None
    return RECT(origin.x, origin.y, origin.x + rect.width, origin.y + rect.height)


def build_engine(args) -> object:
    from rapidocr import RapidOCR

    params = {
        "Global.log_level": "warning",
        "Global.use_cls": False,
        "Global.text_score": args.min_score,
        # 对话裁剪是扁长图；按短边放大到 736 会把小姓名区放大数倍，严重拖慢翻页采集。
        "Det.limit_type": "max",
        "Det.limit_side_len": 960,
        "EngineConfig.onnxruntime.intra_op_num_threads": 2,
        "EngineConfig.onnxruntime.inter_op_num_threads": 1,
    }
    if args.model_dir:
        params["Global.model_root_dir"] = args.model_dir
    engine = RapidOCR(params=params)
    # 空画面是正常扫描结果，不应每帧写一条 WARNING。
    logger = logging.getLogger("RapidOCR")
    if not any(getattr(f, "ocr_empty_filter", False) for f in logger.filters):
        class EmptyDetectionFilter(logging.Filter):
            ocr_empty_filter = True
            def filter(self, record):
                return "The text detection result is empty" not in record.getMessage()
        logger.addFilter(EmptyDetectionFilter())
    return engine


def clean_text(text: str) -> str:
    # 识别器可能在汉字之间插入空格；只去掉两个 CJK 字符之间的。
    text = re.sub(r"(?<=[㐀-鿿぀-ヿ])\s+(?=[㐀-鿿぀-ヿ])", "", text)
    text = re.sub(r"[ \t]+", " ", text)
    return text.strip()


def ocr_rows(engine, image, min_score: float):
    result = engine(image)
    if result.txts is None or result.boxes is None:
        return []
    scores = result.scores if result.scores is not None else [1.0] * len(result.txts)
    width, height = image.size
    rows = sorted(zip(result.boxes, result.txts, scores),
                  key=lambda row: (float(row[0][:, 1].mean()), float(row[0][:, 0].min())))
    groups = []
    for box, text, score in rows:
        y = float(box[:, 1].mean())
        box_height = float(box[:, 1].max() - box[:, 1].min())
        if groups and abs(y - groups[-1][0]) <= min(box_height, groups[-1][1]) / 2:
            groups[-1][2].append((box, text, score))
        else:
            groups.append((y, box_height, [(box, text, score)]))

    positioned = []
    for _, _, group in groups:
        for box, text, score in sorted(group, key=lambda row: float(row[0][:, 0].min())):
            if score is not None and score < min_score:
                return []
            cleaned = clean_text(str(text))
            if not cleaned or cleaned in {"»", "»»", "›", ">", ">>", "→"}:
                continue
            if float(box[:, 0].mean()) > width * 0.92 and len(cleaned) <= 3:
                continue
            positioned.append((cleaned, (
                float(box[:, 0].min()) / width, float(box[:, 1].min()) / height,
                float(box[:, 0].max()) / width, float(box[:, 1].max()) / height,
            )))
    return positioned


def _dialogue_groups(rows):
    """按原有规则归并行，并拒绝缺少位置或碰到裁剪边缘的文字。"""
    groups = []
    for text, bounds in rows:
        if not clean_speaker(text):
            continue
        if bounds is None:
            return []
        left, top, right, bottom = bounds
        if left <= .005 or top <= .005 or right >= .995 or bottom >= .995:
            # 姓名或任意正文框碰到裁剪边缘时，视为可能截断，整条丢弃。
            return []
        previous = groups[-1][1] if groups else None
        if previous and abs((top + bottom - previous[1] - previous[3]) / 2) <= min(
                bottom - top, previous[3] - previous[1]) / 2:
            groups[-1][0] = clean_text(groups[-1][0] + " " + text)
            groups[-1][1] = (min(left, previous[0]), min(top, previous[1]),
                              max(right, previous[2]), max(bottom, previous[3]))
        else:
            groups.append([text, bounds])
    return groups


def split_selected_dialogue(rows, layout) -> Dialogue | None:
    """框选的两种字幕都按行位置拆分；姓名和正文间必须有可见纵向间隔。"""
    groups = _dialogue_groups(rows)
    if not groups:
        return None
    name, bounds = groups[0]
    speaker = clean_speaker(name)
    if len(groups) > 1 and bounds and groups[1][1] and layout.valid_speaker(speaker):
        left, top, right, bottom = bounds
        body_top = groups[1][1][1]
        # 短姓名在选区中央、上下两行有间隔；贴边/宽行不能作为姓名。
        if (left > .02 and right < .98 and right - left < .65
                and abs((left + right) / 2 - .5) < .25
                # OCR 检测框带外扩边距，视觉间隔可能只剩姓名框高度的几个百分点。
                and body_top - bottom >= (bottom - top) * .03):
            text = "\n".join(row[0] for row in groups[1:])
            if any(row[1][1] <= bottom for row in groups[1:]):
                return None
            return Dialogue(speaker, text) if valid_body(text) else None
    return None


def _has_ocr_dot_pairs(rows, name_bounds):
    # 保留原始 OCR 装饰；clean_speaker 和行归并会丢掉单独的圆点框。
    left, top, right, bottom = name_bounds
    height = bottom - top
    parts = []
    for text, bounds in rows:
        if bounds is None:
            continue
        x1, y1, x2, y2 = bounds
        if (abs((y1 + y2 - top - bottom) / 2) <= height * .35
                and x1 >= left - (right - left) and x2 <= right + (right - left)):
            parts.append((x1, text))
    line = "".join(text for _, text in sorted(parts))
    # 恰好两点，不能用单侧点、单点或省略号作为放宽依据。
    return bool(re.fullmatch(
        r"\s*[.·•・]\s*[.·•・]\s*[^.·•・\s](?:.*?[^.·•・\s])?\s*[.·•・]\s*[.·•・]\s*", line))


def _has_image_dot_pairs(image, bounds):
    """OCR 漏掉装饰时，只检查姓名框左右紧邻的四个对称亮色小圆点。"""
    import cv2
    import numpy as np

    left, top, right, bottom = bounds
    height = bottom - top
    if height < 8:
        return False

    def bright_mask(box):
        with image.crop(box) as crop, crop.convert("RGB") as rgb:
            pixels = np.asarray(rgb, dtype=np.int16)
        return ((pixels.min(axis=2) >= 175)
                & (pixels.max(axis=2) - pixels.min(axis=2) <= 65)).astype("uint8")

    # 检测框可能把四个点一起圈入，但识别文本只剩一个点或省略号。
    # 先用较大的字形连通块定位姓名实际左右边缘，再在字形外找圆点。
    name_box = (max(0, int(left)), max(0, int(top)),
                min(image.width, int(right) + 1), min(image.height, int(bottom) + 1))
    _, _, stats, _ = cv2.connectedComponentsWithStats(bright_mask(name_box), 8)
    glyphs = [s for s in stats[1:] if s[3] >= .45 * height or s[2] >= .45 * height]
    if not glyphs:
        return False
    ink_left = name_box[0] + min(s[0] for s in glyphs)
    ink_right = name_box[0] + max(s[0] + s[2] for s in glyphs)
    if abs((ink_left + ink_right - left - right) / 2) > .4 * height:
        return False
    left, right = ink_left, ink_right
    pairs = []
    for x1, x2 in ((left - 2.2 * height, left + .15 * height),
                   (right - .15 * height, right + 2.2 * height)):
        box = (max(0, int(x1)), max(0, int(top)),
               min(image.width, int(x2) + 1), min(image.height, int(bottom) + 1))
        # 点是灰白色，排除背景高饱和度 UI 和黄色正文。
        mask = bright_mask(box)
        count, _, stats, centers = cv2.connectedComponentsWithStats(mask, 8)
        dots = []
        for index in range(1, count):
            x, y, width, dot_height, area = stats[index]
            if (.08 * height <= width <= .4 * height
                    and .08 * height <= dot_height <= .4 * height
                    and .5 <= width / dot_height <= 2
                    and area >= .45 * width * dot_height
                    and x > 0 and y > 0
                    and x + width < mask.shape[1] and y + dot_height < mask.shape[0]):
                cx, cy = centers[index]
                dots.append((cx + box[0], cy + box[1], area))
        if len(dots) != 2:
            return False
        dots.sort()
        if not (.18 * height <= dots[1][0] - dots[0][0] <= .9 * height
                and abs(dots[1][1] - dots[0][1]) <= .15 * height):
            return False
        pairs.append(dots)
    dots = pairs[0] + pairs[1]
    return (max(d[1] for d in dots) - min(d[1] for d in dots) <= .2 * height
            and max(d[2] for d in dots) <= 2.5 * min(d[2] for d in dots)
            and abs((left - pairs[0][1][0]) - (pairs[1][0][0] - right)) <= .45 * height)


def _read_zzz_dotted_name(engine, image, layout, region, min_score):
    """仅为底部四个对称圆点之间漏检或误读的小姓名补做一次识别。"""
    import cv2
    import numpy as np

    probe = Region(.40, .77, .60, .825)
    left, top, right, bottom = probe.pixels(image.width, image.height)
    with image.crop((left, top, right, bottom)) as crop, crop.convert("RGB") as rgb:
        pixels = np.asarray(rgb, dtype=np.int16)
    mask = ((pixels.min(axis=2) >= 175)
            & (pixels.max(axis=2) - pixels.min(axis=2) <= 65)).astype("uint8")
    _, _, stats, _ = cv2.connectedComponentsWithStats(mask, 8)
    enclosed = [s for s in stats[1:] if s[0] > 0 and s[1] > 0
                and s[0] + s[2] < mask.shape[1] and s[1] + s[3] < mask.shape[0]]
    dots = sorted((s for s in enclosed
                   if .003 * image.height <= s[2] <= .008 * image.height
                   and .003 * image.height <= s[3] <= .008 * image.height
                   and .5 <= s[2] / s[3] <= 2 and s[4] >= .6 * s[2] * s[3]),
                  key=lambda s: s[0])
    if len(dots) != 4:
        return None
    glyphs = [s for s in enclosed
              if dots[1][0] + dots[1][2] < s[0] and s[0] + s[2] < dots[2][0]
              and s[3] > 1.5 * max(d[3] for d in dots)]
    if not glyphs:
        return None
    x1, y1 = left + min(s[0] for s in glyphs), top + min(s[1] for s in glyphs)
    x2 = left + max(s[0] + s[2] for s in glyphs)
    y2 = top + max(s[1] + s[3] for s in glyphs)
    if not _has_image_dot_pairs(image, (x1, y1, x2, y2)):
        return None
    pad_x = round(1.3 * sum(d[2] for d in dots) / 4)
    pad_y = round(2.1 * sum(d[3] for d in dots) / 4)
    # 已通过真实圆点和字形定位，只识别其中一行，避免再漏掉小姓名。
    with image.crop((max(left, x1 - pad_x), max(top, y1 - pad_y),
                     min(right, x2 + pad_x), min(bottom, y2 + pad_y))) as crop:
        use_det = engine.use_det
        try:
            result = engine(crop, use_det=False)
        finally:
            engine.update_params(use_det=use_det)
    if result.txts is None or len(result.txts) != 1 or result.scores is None:
        return None
    speaker = clean_speaker(str(result.txts[0]))
    if result.scores[0] < min_score or not layout.valid_speaker(speaker):
        return None
    crop_left, crop_top, crop_right, crop_bottom = region.pixels(image.width, image.height)
    return speaker, ((x1 - crop_left) / (crop_right - crop_left),
                     (y1 - crop_top) / (crop_bottom - crop_top),
                     (x2 - crop_left) / (crop_right - crop_left),
                     (y2 - crop_top) / (crop_bottom - crop_top))


def split_zzz_dotted_dialogue(rows, layout, image, region) -> Dialogue | None:
    """默认 ZZZ 的双点姓名字幕回退；不影响通用/框选规则。"""
    groups = _dialogue_groups(rows)
    if len(groups) < 2:
        return None
    name, bounds = groups[0]
    speaker = clean_speaker(name)
    if not layout.valid_speaker(speaker):
        return None
    crop_left, crop_top, crop_right, crop_bottom = region.pixels(image.width, image.height)

    def absolute(box):
        return (crop_left + box[0] * (crop_right - crop_left),
                crop_top + box[1] * (crop_bottom - crop_top),
                crop_left + box[2] * (crop_right - crop_left),
                crop_top + box[3] * (crop_bottom - crop_top))

    left, top, right, bottom = absolute(bounds)
    # 仅覆盖底部居中的短姓名，允许截图样式略低于原来的 80% 边界。
    if not (.77 < (top + bottom) / 2 / image.height < .825
            and abs((left + right) / 2 / image.width - .5) < .06
            and (right - left) / image.width < .24):
        return None
    body_bounds = [absolute(row[1]) for row in groups[1:]]
    height = bottom - top
    first = body_bounds[0]
    # 只容忍检测框的少量外扩重叠，不能把同一行或大面积重叠当作姓名/正文。
    overlap = .2 * min(height, first[3] - first[1])
    if not (-overlap <= first[1] - bottom <= 1.5 * height):
        return None
    for x1, y1, x2, y2 in body_bounds:
        if not (y1 >= bottom - overlap and (y1 + y2) / 2 > bottom
                and layout.text.left < x1 / image.width < x2 / image.width < layout.text.right
                and layout.text.top < (y1 + y2) / 2 / image.height < layout.text.bottom):
            return None
    text = "\n".join(row[0] for row in groups[1:])
    if not valid_body(text):
        return None
    if not (_has_ocr_dot_pairs(rows, bounds)
            or _has_image_dot_pairs(image, (left, top, right, bottom))):
        return None
    return Dialogue(speaker, text)


def valid_body(text: str) -> bool:
    value = clean_text(text)
    if len(value) < 2 or not any(c.isalpha() for c in value):
        return False
    return not any(line.strip() in {"相机", "暂离", "前往", "领取", "已完成", "剩余时间", "BINGO!!"}
                   for line in text.splitlines())


def recognize_dialogue(engine, image, args, should_continue=lambda: True) -> Dialogue | None:
    """同一帧必须有完整姓名、纵向间隔、完整正文；否则整条丢弃。"""
    from PIL import ImageStat

    layout = args.layout

    def read(region):
        with image.crop(region.pixels(image.width, image.height)) as crop:
            if crop.width < 2 or crop.height < 2:
                return []
            with crop.convert("L") as gray:
                if ImageStat.Stat(gray).stddev[0] < 8:
                    return []
            return ocr_rows(engine, crop, args.min_score)

    selection = getattr(args, "capture_region", None)
    name_regions = [r for r in (layout.speaker, layout.subtitle_speaker) if r is not None]
    crop_top = min(r.top for r in name_regions)
    if args.profile == "zzz":
        # ZZZ 对话框姓名的「」及 OCR 外扩框可能贴住原来的裁剪上沿。
        # 只给默认取图留白，姓名位置校验和手动框选的截断检查仍按原范围执行。
        crop_top = max(0, crop_top - .005)
    region = selection or Region(min(r.left for r in [*name_regions, layout.text]),
        crop_top, max(r.right for r in [*name_regions, layout.text]), layout.text.bottom)
    rows = read(region)
    if not should_continue():
        return None
    if args.profile == "zzz" and selection is None:
        groups = _dialogue_groups(rows)
        if groups and not layout.valid_speaker(groups[0][0]):
            # 仅检查原有底部字幕带中的双点姓名，不放宽特殊符号校验。
            name = _read_zzz_dotted_name(engine, image, layout, region, args.min_score)
            if not should_continue():
                return None
            if name is not None:
                _, (x1, y1, x2, y2) = name
                # 同位置的粗识别结果可把圆点、角引号读错，用定点复读替换。
                rows = [name, *((text, box) for text, box in rows
                    if not (box[2] - box[0] < .65 and min(x2, box[2]) > max(x1, box[0])
                            and min(y2, box[3]) > max(y1, box[1])))]

    def dotted_fallback():
        if args.profile == "zzz" and selection is None:
            return split_zzz_dotted_dialogue(rows, layout, image, region)
        return None

    dialogue = split_selected_dialogue(rows, layout)
    if dialogue is None or selection:
        return dialogue if dialogue is not None or selection else dotted_fallback()
    # 默认模板额外限制姓名和正文的绝对位置；手动框选则以玩家的范围为准。
    meaningful = [(t, b) for t, b in rows if clean_speaker(t)]
    for index, (_text, bounds) in enumerate(meaningful):
        x = region.left + (bounds[0] + bounds[2]) / 2 * (region.right - region.left)
        y = region.top + (bounds[1] + bounds[3]) / 2 * (region.bottom - region.top)
        if index == 0:
            if not any(r.left < x < r.right and r.top < y < r.bottom for r in name_regions):
                return dotted_fallback()
        else:
            first = meaningful[0][1]
            same_name_row = abs((bounds[1] + bounds[3] - first[1] - first[3]) / 2) <= min(
                bounds[3] - bounds[1], first[3] - first[1]) / 2
            if not same_name_row and not (layout.text.left < x < layout.text.right and layout.text.top < y < layout.text.bottom):
                return dotted_fallback()
    return dialogue


def capture(rect: RECT):
    from PIL import ImageGrab

    return ImageGrab.grab(
        bbox=(rect.left, rect.top, rect.right, rect.bottom), all_screens=True,
    )


def watch(config, *, owner_pid: int = 0) -> int:
    import msvcrt

    directory = config.data_dir / "ocr"
    directory.mkdir(parents=True, exist_ok=True)
    identity = str(config.db_path.resolve()).casefold()
    lock_path = directory / ("capture-" + hashlib.sha256(identity.encode()).hexdigest()[:20] + ".lock")
    # 心跳只用于状态显示；文件锁提供跨桌宠进程的排他性，崩溃后由系统释放。
    with lock_path.open("a+b") as lease:
        if lease.tell() == 0:
            lease.write(b"0")
            lease.flush()
        lease.seek(0)
        try:
            msvcrt.locking(lease.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            print("[OCR] 此输出已由另一采集器处理，退出重复实例", file=sys.stderr)
            return 0
        try:
            with Store(config.db_path) as store:
                return _watch(config, store, owner_pid=owner_pid)
        finally:
            lease.seek(0)
            msvcrt.locking(lease.fileno(), msvcrt.LK_UNLCK, 1)


def _watch(config, store: Store, *, owner_pid: int = 0) -> int:
    enable_dpi_awareness()
    control = OCRControl(config.data_dir)
    game = config.game
    args = SimpleNamespace(
        profile=game.ocr_profile,
        layout=DialogueLayout.load(game.ocr_profile),
        model_dir=str(config.data_dir / "models" / "rapidocr"),
        min_score=0.75, interval=0.2,
    )
    gate = DialogueFilter()
    engine = None
    session = f"{game.id}-ocr-{uuid.uuid4().hex}"
    page = 0
    store.ensure_game(game.id, game.title, "ocr")
    branch = store.ensure_branch(game.id, "main")
    seq = max(int(time.time() * 1000), store.cursor(game.id, branch)[1])
    max_rows = max(config.memory.raw_event_limit * 2, config.memory.max_recent_lines)
    max_chars = config.memory.raw_text_char_limit * 2
    store.cap_ocr_history(game.id, branch, max_rows, max_chars)
    previous_revision = None
    previous_state = None
    last_heartbeat = 0.0

    def report(state):
        nonlocal previous_state, last_heartbeat
        control.report(game.id, state)
        last_heartbeat = time.monotonic()
        if state != previous_state and state not in {"recorded", "no_dialogue", "stable_or_duplicate"}:
            print(f"[OCR] {state}", file=sys.stderr)
            previous_state = state

    def wait():
        nonlocal last_heartbeat
        # Poll the switch frequently even when the capture interval is long.
        until = time.monotonic() + args.interval
        while time.monotonic() < until:
            if control.read() != switch:
                break
            if time.monotonic() - last_heartbeat >= 3:
                control.report(game.id, previous_state or "scanning")
                last_heartbeat = time.monotonic()
            time.sleep(min(.2, max(0, until - time.monotonic())))

    try:
        while True:
            if owner_pid and not process_alive(owner_pid):
                # Windows venv 启动器可能继续存活；以桌宠 PID 判断会话是否结束。
                return 0
            switch = control.read()
            if switch["revision"] != previous_revision:
                gate.reset()
                region = switch.get("regions", {}).get(game.id)
                args.capture_region = Region(*region) if region else None
                previous_revision = switch["revision"]
            if not switch["enabled"]:
                gate.reset()
                report("paused")
                wait()
                continue
            target = find_window(game.process)
            if target is None or foreground_pid() != target[0]:
                gate.reset()
                report("waiting_window" if target is None else "waiting_foreground")
                wait()
                continue
            rect = client_rect(target[1])
            if rect is None or rect.width < 320 or rect.height < 240:
                gate.reset()
                wait()
                continue
            if engine is None:
                report("loading")
                engine = build_engine(args)
                # A pause during model loading must prevent the first capture too.
                if control.read() != switch:
                    continue
            control.report(game.id, "scanning")
            if control.read() != switch or foreground_pid() != target[0]:
                gate.reset()
                continue
            image = capture(rect)
            try:
                dialogue = recognize_dialogue(
                    engine, image, args,
                    lambda: (not owner_pid or process_alive(owner_pid))
                    and control.read() == switch and foreground_pid() == target[0],
                )
            finally:
                image.close()
            # Ignore results from an in-flight inference after pause/focus loss.
            if (owner_pid and not process_alive(owner_pid)):
                return 0
            if control.read() != switch or foreground_pid() != target[0]:
                gate.reset()
                continue
            accepted = gate.observe(dialogue)
            if accepted is not None:
                page += 1
                seq = max(seq + 1, int(time.time() * 1000))
                with store.transaction():
                    store.add_event(GameEvent(
                        game_id=game.id, session_id=session, source=f"{game.id}_ocr",
                        kind="line", seq=seq, speaker=accepted.speaker, text=accepted.text,
                        scene_label=f"{game.id}_ocr", page_no=page, waiting_input=True,
                    ))
                gate.commit(accepted)
                if page % 32 == 0:
                    store.cap_ocr_history(game.id, branch, max_rows, max_chars)
                report("recorded")
            else:
                report("no_dialogue" if dialogue is None else "stable_or_duplicate")
            wait()
    except KeyboardInterrupt:
        return 0
    finally:
        control.report(game.id, "stopped")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--game", required=True)
    parser.add_argument("--owner-pid", type=int, default=0,
                        help="桌宠主进程 PID；该进程结束后自动退出采集")
    args = parser.parse_args()
    try:
        config = load_config(args.config)
        return watch(config.for_session(args.game, config.character), owner_pid=args.owner_pid)
    except (ImportError, OSError, RuntimeError, ValueError, KeyError) as exc:
        print(f"[OCR] {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
