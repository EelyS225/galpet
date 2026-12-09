"""精简桌宠 UI：透明人物、半透明气泡内输入、自绘工具菜单。"""

from __future__ import annotations

import json
import logging
import math
import queue
import threading
import time
import tkinter as tk
from collections.abc import Callable
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageTk

from galpet.interaction.speech import SpeechSink, Utterance
from galpet.ui.fairy_eye import FairyEyeRenderer, emotion_to_state
from galpet.ui.layered_overlay import LayeredOverlay

log = logging.getLogger(__name__)

# 色键只用于窗口外的空白。色键窗口不能显示真正的半透明像素，所以动态眼
# 的半透明 glow 会先在色键色上平滑合成，而不是把 Alpha 抖成 0/255——
# 抖动会让柔光看起来是一圈白色颗粒。
COLOR_KEY = "#010203"
COLOR_KEY_RGB = (1, 2, 3)
# 合成结果与色键的差距小于该阈值时直接镂空，避免留下可见的方块底色。
COLOR_KEY_TOLERANCE = 2
# 气泡底边压进人物窗口的像素数：越大越靠近眼睛，光环也越容易越过气泡。
BUBBLE_OVERLAP = 56
BUBBLE_BG = "#1b2734"
BUBBLE_HOVER = "#172330"
BUBBLE_EDIT = "#14202d"
BUBBLE_BORDER = "#718394"
BUBBLE_HOVER_BORDER = "#899bab"
BUBBLE_FOCUS = "#a2b6c7"
TEXT = "#f1f5f8"
MUTED = "#c1cdd7"
ERROR = "#ffb8bc"
MENU_BG = "#101821"
MENU_HOVER = "#1d3040"
MENU_BORDER = "#3a5266"
ACCENT = "#85caff"

VIEW_ALPHA = 0.68
HOVER_ALPHA = 0.84
EDIT_ALPHA = 0.92
EDIT_IDLE_ALPHA = 0.76
PRESS_ALPHA = 0.96
SURFACE_TRANSITION_MS = 180
MIN_SCALE = 0.40
MAX_SCALE = 1.20
SCALE_STEP = 0.05

# 话痨度：1 低 / 2 中 / 3 高 / 4 超高。
CHATTINESS_LABELS = {1: "低", 2: "中", 3: "高", 4: "超高"}


class PetSpeechSink(SpeechSink):
    """把逐句输出投递到 UI；没有音频时按句长保持显示。"""

    def __init__(self, ui_queue: queue.Queue, game_id: str) -> None:
        self.ui_queue = ui_queue
        self.game_id = game_id
        self._interrupt = threading.Event()
        self._posted: list[Utterance] = []
        self._lock = threading.Lock()

    def display(self, utterance: Utterance) -> bool:
        with self._lock:
            if self._interrupt.is_set():
                return False
            self._posted.append(utterance)
            self.ui_queue.put(("utterance", self.game_id, utterance))
        return True

    def hold(self, utterance: Utterance) -> bool:
        duration = min(2.4, max(0.9, len(utterance.say) * 0.065))
        self._interrupt.wait(duration)
        if not utterance.ui_displayed:
            utterance.ui_cancelled = True
        return utterance.ui_displayed

    def speak(self, utterance: Utterance) -> bool:
        return self.display(utterance) and self.hold(utterance)

    def interrupt(self) -> None:
        with self._lock:
            self._interrupt.set()
            for utterance in self._posted:
                utterance.ui_cancelled = True
        self.ui_queue.put(("interrupt", self.game_id, None))


class PolishedPetWindow:
    def __init__(
        self,
        *,
        asset_root: Path,
        ui_queue: queue.Queue,
        on_ask: Callable[[str], None],
        state_path: Path,
        game_title: str,
        on_switch_game: Callable[[], None],
        on_switch_character: Callable[[], None],
        alternate_character: str,
        on_close: Callable[[], None],
        on_open_debug: Callable[[], None] | None = None,
        on_stop: Callable[[], None] | None = None,
        on_play_intro: Callable[[], None] | None = None,
        on_end_recording: Callable[[], None] | None = None,
        on_toggle_ocr: Callable[[], None] | None = None,
        on_restart_ocr: Callable[[], None] | None = None,
        on_select_ocr_region: Callable[[], None] | None = None,
        on_reset_ocr_region: Callable[[], None] | None = None,
        get_ocr_status: Callable[[], str] | None = None,
        on_chattiness: Callable[[int], None] | None = None,
        on_voice_volume: Callable[[float], None] | None = None,
        scale: float = 0.65,
        always_on_top: bool = True,
        chattiness: int = 2,
        voice_volume: float = 1.0,
        mascot: str = "fairy_eye",
        character_name: str = "Fairy",
    ) -> None:
        self.asset_root = asset_root
        self.character_name = str(character_name or "Fairy").strip() or "Fairy"
        self.state_path = state_path
        saved = self._load_state()
        self.scale = self._limit_scale(saved.get("scale", scale))
        self.always_on_top = bool(saved.get("always_on_top", always_on_top))
        self.chattiness = self._limit_chattiness(saved.get("chattiness", chattiness))
        self.voice_volume = self._limit_voice_volume(saved.get("voice_volume", voice_volume))
        self.ui_queue = ui_queue
        self.on_ask = on_ask
        self.game_title = game_title
        self.on_switch_game = on_switch_game
        self.on_switch_character = on_switch_character
        self.alternate_character = alternate_character
        self.on_close = on_close
        self.on_open_debug = on_open_debug
        self.on_stop = on_stop
        self.on_play_intro = on_play_intro
        self.on_end_recording = on_end_recording
        self.on_toggle_ocr = on_toggle_ocr
        self.on_restart_ocr = on_restart_ocr
        self.on_select_ocr_region = on_select_ocr_region
        self.on_reset_ocr_region = on_reset_ocr_region
        self.get_ocr_status = get_ocr_status
        self.on_chattiness = on_chattiness
        self.on_voice_volume = on_voice_volume
        self._drag_offset: tuple[int, int] | None = None
        self._editing = False
        self._closing = False
        self._bubble_hovered = False
        self._bubble_pressed = False
        self._layer_job: str | None = None
        self._surface_job: str | None = None
        self._hover_job: str | None = None
        self._surface_alpha = VIEW_ALPHA
        self._surface_bg = BUBBLE_BG
        self._surface_border = BUBBLE_BORDER
        self._display_text = ""
        self._current_emotion = "neutral"
        self._menu: tk.Toplevel | None = None
        self._fairy: FairyEyeRenderer | None = None
        self._fairy_photo: ImageTk.PhotoImage | None = None
        self._fairy_job: str | None = None
        self._fairy_target = 0
        self.mascot_mode = "images" if str(mascot).lower() == "images" else "fairy_eye"
        if self.mascot_mode == "fairy_eye":
            try:
                self._fairy = FairyEyeRenderer(render_px=360)
            except Exception as exc:  # Pillow 可用，但渲染器自身出错时退回立绘。
                log.warning("Fairy 动态眼初始化失败，改用静态立绘：%s", exc)
                self.mascot_mode = "images"
        # 光环走逐像素透明的置顶覆盖层；不可用时退回色键帧里烘焙的光环。
        self._aura = LayeredOverlay() if self._fairy is not None else None
        self._source_images = self._load_sources() if self.mascot_mode == "images" else {}
        self._images: dict[str, ImageTk.PhotoImage] = {}

        self.root = tk.Tk()
        self.root.overrideredirect(True)
        self.root.configure(bg=COLOR_KEY)
        self._set_transparent(self.root)
        self.root.attributes("-topmost", self.always_on_top)

        self.canvas = tk.Canvas(
            self.root, bg=COLOR_KEY, bd=0, highlightthickness=0, cursor="fleur",
        )
        self.canvas.pack()
        self.character_id = self.canvas.create_image(0, 0, anchor="nw")
        self.canvas.bind("<ButtonPress-1>", self._drag_press)
        self.canvas.bind("<B1-Motion>", self._drag_move)
        self.canvas.bind("<ButtonRelease-1>", self._drag_release)
        self.canvas.bind("<Button-3>", self._show_menu)
        self.canvas.bind("<Control-MouseWheel>", self._scale_wheel)

        self._build_bubble()
        self._rescale(keep_anchor=False)
        self._set_bubble("")
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        self.root.after(50, self._place_bottom_right)
        self.root.after(80, self._poll)

    # ---------------------------------------------------------------- windows
    def _build_bubble(self) -> None:
        self.bubble = tk.Toplevel(self.root)
        self.bubble.overrideredirect(True)
        self.bubble.configure(bg=COLOR_KEY)
        self._set_transparent(self.bubble)
        self.bubble.attributes("-topmost", self.always_on_top)
        self._set_alpha(self.bubble, VIEW_ALPHA)

        self.bubble_canvas = tk.Canvas(
            self.bubble, bg=COLOR_KEY, bd=0, highlightthickness=0,
        )
        self.bubble_canvas.pack(fill="both", expand=True)
        self.bubble_shape = self.bubble_canvas.create_polygon(
            0, 0, 1, 0, 1, 1, 0, 1,
            fill=BUBBLE_BG, outline=BUBBLE_BORDER, width=1,
        )
        self.text = tk.Text(
            self.bubble_canvas, wrap="word", undo=False,
            bg=BUBBLE_BG, fg=TEXT, insertbackground=TEXT,
            selectbackground="#586e83", selectforeground=TEXT,
            relief="flat", bd=0, highlightthickness=0,
            font=("Microsoft YaHei UI", 10), padx=0, pady=0,
            cursor="hand2", state="disabled",
        )
        self.text_window = self.bubble_canvas.create_window(
            18, 14, anchor="nw", window=self.text,
        )
        self.text.bind("<Button-1>", self._begin_input)
        self.text.bind("<Return>", self._submit)
        self.text.bind("<Escape>", self._cancel_input)
        self.text.bind("<Button-3>", self._show_menu)
        self.text.bind("<Control-MouseWheel>", self._scale_wheel)
        self.bubble_canvas.bind("<Button-1>", self._begin_input)
        self.bubble_canvas.bind("<Button-3>", self._show_menu)
        self.bubble_canvas.bind("<Control-MouseWheel>", self._scale_wheel)
        self.bubble.bind("<ButtonRelease-1>", self._release_bubble, add="+")
        self.bubble.bind("<FocusIn>", self._queue_character_front, add="+")
        self.bubble.bind("<Map>", self._queue_character_front, add="+")
        # 文本控件和画布共享一个悬停区域，跨子控件移动不闪烁。
        for widget in (self.bubble, self.bubble_canvas, self.text):
            widget.bind("<Enter>", self._queue_hover_check, add="+")
            widget.bind("<Leave>", self._queue_hover_check, add="+")

    def _queue_character_front(self, _event: tk.Event | None = None) -> None:
        if not self._closing and self._layer_job is None:
            self._layer_job = self.root.after_idle(self._keep_character_front)

    def _keep_character_front(self) -> None:
        self._layer_job = None
        if not self._closing:
            # 只调整两个窗口的叠放，不把输入焦点从文本框抢走。
            self.root.lift(self.bubble)
            if self._menu is not None:
                self._menu.lift(self.root)

    def _release_bubble(self, _event: tk.Event | None = None) -> None:
        self._bubble_pressed = False
        self._check_bubble_hover()
        self._animate_bubble_surface()

    def _queue_hover_check(self, _event: tk.Event | None = None) -> None:
        if self._closing:
            return
        if self._hover_job is not None:
            self.root.after_cancel(self._hover_job)
        self._hover_job = self.root.after(25, self._check_bubble_hover)

    def _check_bubble_hover(self) -> None:
        self._hover_job = None
        if self._closing:
            return
        x, y = self.bubble.winfo_pointerxy()
        hovered = (self.bubble.winfo_rootx() <= x < self.bubble.winfo_rootx() + self.bubble.winfo_width()
                   and self.bubble.winfo_rooty() <= y < self.bubble.winfo_rooty() + self.bubble.winfo_height())
        if hovered != self._bubble_hovered:
            self._bubble_hovered = hovered
            if not hovered:
                self._bubble_pressed = False
            self._animate_bubble_surface()

    def _animate_bubble_surface(self) -> None:
        if self._closing:
            return
        if self._surface_job is not None:
            self.root.after_cancel(self._surface_job)
            self._surface_job = None
        if self._bubble_pressed:
            target = (PRESS_ALPHA, BUBBLE_EDIT, BUBBLE_FOCUS)
        elif self._editing:
            target = ((EDIT_ALPHA, BUBBLE_EDIT, BUBBLE_FOCUS) if self._bubble_hovered
                      else (EDIT_IDLE_ALPHA, BUBBLE_BG, BUBBLE_BORDER))
        elif self._bubble_hovered:
            target = (HOVER_ALPHA, BUBBLE_HOVER, BUBBLE_HOVER_BORDER)
        else:
            target = (VIEW_ALPHA, BUBBLE_BG, BUBBLE_BORDER)
        start = (self._surface_alpha, self._surface_bg, self._surface_border)
        if start == target:
            return
        started = time.monotonic()

        def blend(a: str, b: str, amount: float) -> str:
            return "#" + "".join(f"{round(int(a[i:i+2], 16) * (1 - amount) + int(b[i:i+2], 16) * amount):02x}"
                                 for i in (1, 3, 5))

        def step() -> None:
            self._surface_job = None
            if self._closing:
                return
            progress = min(1.0, (time.monotonic() - started) * 1000 / SURFACE_TRANSITION_MS)
            eased = progress * progress * (3 - 2 * progress)
            self._surface_alpha = start[0] + (target[0] - start[0]) * eased
            self._surface_bg = blend(start[1], target[1], eased)
            self._surface_border = blend(start[2], target[2], eased)
            self._set_alpha(self.bubble, self._surface_alpha)
            self.text.configure(bg=self._surface_bg)
            self.bubble_canvas.itemconfigure(self.bubble_shape, fill=self._surface_bg,
                                              outline=self._surface_border, width=1)
            if progress < 1:
                self._surface_job = self.root.after(16, step)

        step()

    @staticmethod
    def _set_transparent(window: tk.Misc) -> None:
        try:
            window.wm_attributes("-transparentcolor", COLOR_KEY)
        except tk.TclError:
            pass

    @staticmethod
    def _set_alpha(window: tk.Misc, value: float) -> None:
        try:
            window.wm_attributes("-alpha", value)
        except tk.TclError:
            pass

    # ------------------------------------------------------------------ images
    def _load_sources(self) -> dict[str, Image.Image]:
        sources: dict[str, Image.Image] = {}
        emotions = ("neutral", "thinking", "smug", "pout", "surprised", "sad", "angry")
        for emotion in emotions:
            files = sorted((self.asset_root / emotion).glob("frame_*.png"))
            if not files:
                continue
            try:
                with Image.open(files[0]) as source:
                    rgba = source.convert("RGBA")
                    bounds = rgba.getchannel("A").getbbox()
                    sources[emotion] = rgba.crop(bounds) if bounds else rgba
            except OSError as exc:
                log.warning("无法加载立绘 %s：%s", files[0], exc)
        return sources

    def _render_images(self) -> tuple[int, int]:
        target_h = max(208, int(520 * self.scale))
        if self._fairy is not None:
            self._fairy_target = target_h
            return target_h, target_h
        rendered: dict[str, ImageTk.PhotoImage] = {}
        max_w = 260
        for emotion, source in self._source_images.items():
            ratio = target_h / max(1, source.height)
            size = (max(1, round(source.width * ratio)), target_h)
            rgba = source.resize(size, Image.Resampling.LANCZOS)
            # 色键窗口无法保留半透明抗锯齿：将 Alpha 二值化，避免洋红/紫色边缘。
            alpha = rgba.getchannel("A").point(lambda value: 255 if value >= 48 else 0)
            rgba.putalpha(alpha)
            rendered[emotion] = ImageTk.PhotoImage(rgba)
            max_w = max(max_w, size[0])
        self._images = rendered
        return max_w, target_h

    def _paint_emotion(self, emotion: str) -> None:
        if self._fairy is not None:
            # 情绪接口不变：emotion 在这里映射成动态眼的 normal/thinking/comforting。
            self._current_emotion = emotion or "neutral"
            self._fairy.set_state(emotion_to_state(emotion))
            self._render_fairy_once()
            self._schedule_fairy_tick()
            return
        image = self._images.get(emotion) or self._images.get("neutral")
        if image is None:
            return
        self._current_emotion = emotion if emotion in self._images else "neutral"
        x = (self.character_width - image.width()) // 2
        self.canvas.coords(self.character_id, x, 0)
        self.canvas.itemconfigure(self.character_id, image=image)

    # -------------------------------------------------------------- fairy eye
    @staticmethod
    def _flatten_to_color_key(image: Image.Image) -> Image.Image:
        """在色键底色上平滑合成半透明区域，供色键窗口直接显示。

        色键窗口不会显示真正的半透明像素；把 Alpha 抖成 0/255 会把
        glow 变成一圈白色颗粒。这里先把图像合成到色键色上，得到连续的
        渐变色，再把几乎等于色键色的像素挖空。
        """
        backdrop = Image.new("RGBA", image.size, COLOR_KEY_RGB + (255,))
        flat = Image.alpha_composite(backdrop, image).convert("RGB")
        difference = ImageChops.difference(
            flat, Image.new("RGB", flat.size, COLOR_KEY_RGB),
        ).convert("L")
        near_key = difference.point(
            lambda value: 255 if value <= COLOR_KEY_TOLERANCE else 0,
        )
        flat.paste(COLOR_KEY_RGB, mask=near_key)
        return flat

    def _render_fairy_once(self) -> None:
        if self._fairy is None or self._closing:
            return
        side = int(self._fairy_target or self.character_height or 208)
        overlay = self._aura if self._aura is not None and self._aura.available else None
        try:
            image = self._fairy.frame(size=side, aura=overlay is None)
            aura = self._fairy.aura_frame() if overlay is not None else None
        except Exception as exc:
            log.warning("Fairy 动态眼渲染失败，改用静态立绘：%s", exc)
            self._disable_fairy()
            return
        self._fairy_photo = ImageTk.PhotoImage(self._flatten_to_color_key(image))
        x = (self.character_width - image.width) // 2
        self.canvas.coords(self.character_id, x, 0)
        self.canvas.itemconfigure(self.character_id, image=self._fairy_photo)

        if overlay is not None and aura is not None and self.root.winfo_ismapped():
            aura = aura.resize((side, side), Image.Resampling.LANCZOS)
            aura_x = self.root.winfo_rootx() + (self.character_width - side) // 2
            aura_y = self.root.winfo_rooty()
            aura = self._dim_aura_over_bubble(aura, aura_x, aura_y)
            # 失败会自动关闭覆盖层，下一帧光环回到色键帧里。
            # 右键菜单打开时不要把覆盖层再抬到菜单上面。
            topmost = self._menu is None and self.always_on_top
            if overlay.update(aura, aura_x, aura_y, raise_topmost=topmost) and not topmost:
                overlay.set_topmost(False)

    def _dim_aura_over_bubble(
        self, aura: Image.Image, aura_x: int, aura_y: int,
    ) -> Image.Image:
        """气泡区域内的光环压到很低的不透明度：透出光，但不压住文字。"""
        bubble_x = self.bubble.winfo_rootx() - aura_x
        bubble_y = self.bubble.winfo_rooty() - aura_y
        mask = Image.new("L", aura.size, 255)
        ImageDraw.Draw(mask).rounded_rectangle(
            [bubble_x, bubble_y,
             bubble_x + self.bubble_width, bubble_y + self.bubble_height],
            radius=28, fill=110,
        )
        aura.putalpha(ImageChops.multiply(aura.getchannel("A"), mask))
        return aura

    def _schedule_fairy_tick(self) -> None:
        if self._fairy_job is not None or self._closing or self._fairy is None:
            return
        self._fairy_job = self.root.after(33, self._fairy_tick)

    def _fairy_tick(self) -> None:
        self._fairy_job = None
        if self._closing or self._fairy is None:
            return
        if self.root.winfo_ismapped():
            self._render_fairy_once()
        self._schedule_fairy_tick()

    def _disable_fairy(self) -> None:
        """运行时出错时退回静态立绘，不影响气泡与菜单。"""
        if self._fairy_job is not None:
            self.root.after_cancel(self._fairy_job)
            self._fairy_job = None
        if self._aura is not None:
            self._aura.close()
            self._aura = None
        self._fairy = None
        self.mascot_mode = "images"
        self._source_images = self._load_sources()
        self._rescale(keep_anchor=True)

    # ------------------------------------------------------------------- scale
    @staticmethod
    def _limit_scale(value: object) -> float:
        try:
            number = float(value)
        except (TypeError, ValueError):
            number = 0.65
        return round(min(MAX_SCALE, max(MIN_SCALE, number)), 2)

    @staticmethod
    def _limit_chattiness(value: object) -> int:
        try:
            number = int(value)
        except (TypeError, ValueError):
            number = 2
        # 0 是 config.toml 的“完全关闭”，菜单不提供但启动时保留。
        return max(0, min(4, number))

    def _rescale(self, *, keep_anchor: bool = True) -> None:
        if keep_anchor:
            self.root.update_idletasks()
            old_center = self.root.winfo_x() + self.root.winfo_width() // 2
            old_bottom = self.root.winfo_y() + self.root.winfo_height()
        image_w, image_h = self._render_images()
        self.character_width = image_w + 16
        self.character_height = image_h
        self.canvas.configure(width=self.character_width, height=self.character_height)
        self._paint_emotion(self._current_emotion)
        self._resize_bubble()
        if keep_anchor:
            x = old_center - self.character_width // 2
            y = old_bottom - self.character_height
            self.root.geometry(f"{self.character_width}x{self.character_height}+{x}+{y}")
            self._sync_bubble()
        self._save_state()

    def _resize_bubble(self) -> None:
        self.bubble_width = max(292, min(420, round(330 + (self.scale - 0.65) * 135)))
        self.bubble_height = max(88, min(124, round(98 + (self.scale - 0.65) * 30)))
        self.bubble_canvas.configure(width=self.bubble_width, height=self.bubble_height)
        self.bubble_canvas.coords(
            self.bubble_shape,
            *self._rounded_points(1, 1, self.bubble_width - 1, self.bubble_height - 1, 28),
        )
        self.bubble_canvas.itemconfigure(self.bubble_shape, smooth=True, splinesteps=48)
        self.bubble_canvas.itemconfigure(
            self.text_window, width=self.bubble_width - 36, height=self.bubble_height - 28,
        )
        self.bubble.geometry(f"{self.bubble_width}x{self.bubble_height}")

    @staticmethod
    def _rounded_points(x1: int, y1: int, x2: int, y2: int, radius: int) -> list[int]:
        return [
            x1 + radius, y1, x2 - radius, y1, x2, y1,
            x2, y1 + radius, x2, y2 - radius, x2, y2,
            x2 - radius, y2, x1 + radius, y2, x1, y2,
            x1, y2 - radius, x1, y1 + radius, x1, y1,
        ]

    def _change_scale(self, delta: float) -> None:
        new_scale = self._limit_scale(self.scale + delta)
        if new_scale != self.scale:
            self.scale = new_scale
            self._rescale()
            self._dismiss_menu()

    def _scale_wheel(self, event: tk.Event) -> str:
        self._change_scale(SCALE_STEP if event.delta > 0 else -SCALE_STEP)
        return "break"

    # --------------------------------------------------------------- placement
    def _place_bottom_right(self) -> None:
        self.root.update_idletasks()
        screen_w = self.root.winfo_screenwidth()
        screen_h = self.root.winfo_screenheight()
        x = screen_w - self.character_width - 24
        y = screen_h - self.character_height - 48
        self.root.geometry(
            f"{self.character_width}x{self.character_height}+{x}+{y}"
        )
        self._sync_bubble()

    def _sync_bubble(self) -> None:
        self.root.update_idletasks()
        x = self.root.winfo_x() + (self.character_width - self.bubble_width) // 2
        y = self.root.winfo_y() - self.bubble_height + BUBBLE_OVERLAP
        self.bubble.geometry(f"{self.bubble_width}x{self.bubble_height}+{x}+{y}")
        self._queue_character_front()

    def _drag_press(self, event: tk.Event) -> None:
        self._dismiss_menu()
        self._drag_offset = (
            event.x_root - self.root.winfo_x(), event.y_root - self.root.winfo_y(),
        )

    def _drag_move(self, event: tk.Event) -> None:
        if self._drag_offset is None:
            return
        x = event.x_root - self._drag_offset[0]
        y = event.y_root - self._drag_offset[1]
        self.root.geometry(f"+{x}+{y}")
        self._sync_bubble()

    def _drag_release(self, _event: tk.Event) -> None:
        self._drag_offset = None

    # ------------------------------------------------------------- bubble input
    def _begin_input(self, _event: tk.Event | None = None) -> str | None:
        self._bubble_pressed = _event is not None
        self._bubble_hovered = True
        self._queue_character_front()
        if self._editing:
            self._animate_bubble_surface()
            # 已在输入时保留 Text 默认光标定位、拖选行为。
            return None
        self._dismiss_menu()
        self._editing = True
        self.text.configure(
            state="normal", fg=TEXT, cursor="xterm", insertbackground=TEXT,
        )
        self.text.delete("1.0", "end")
        self._animate_bubble_surface()
        self.text.focus_force()
        self._queue_character_front()
        return "break"

    def _submit(self, event: tk.Event) -> str | None:
        if event.state & 0x0001:  # Shift+Enter 换行
            return None
        text = self.text.get("1.0", "end").strip()
        if not text:
            return "break"
        self._editing = False
        self._restore_bubble_style()
        self._set_bubble("思考中……", MUTED)
        self.on_ask(text)
        return "break"

    def _cancel_input(self, _event: tk.Event | None = None) -> str:
        if self._editing:
            self._editing = False
            self._restore_bubble_style()
            self._set_bubble(self._display_text)
        return "break"

    def _restore_bubble_style(self) -> None:
        self._bubble_pressed = False
        self.text.configure(cursor="hand2")
        self._animate_bubble_surface()

    def _set_bubble(self, text: str, color: str = TEXT) -> None:
        self._display_text = text
        if self._editing:
            return
        self.text.configure(state="normal", fg=color, bg=self._surface_bg)
        self.text.delete("1.0", "end")
        if text:
            self.text.insert("1.0", text)
        self.text.configure(state="disabled", cursor="hand2")

    # ------------------------------------------------------------ custom menu
    def _show_menu(self, event: tk.Event) -> str:
        self._dismiss_menu()
        menu = tk.Toplevel(self.root)
        self._menu = menu
        menu.overrideredirect(True)
        menu.configure(bg=MENU_BORDER)
        menu.attributes("-topmost", True)
        self._set_alpha(menu, 0.98)
        panel = tk.Frame(menu, bg=MENU_BG, padx=7, pady=7)
        panel.pack(padx=1, pady=1, fill="both", expand=True)

        tk.Label(
            panel, text=f"{self.character_name} · 桌宠工具", bg=MENU_BG, fg=ACCENT,
            anchor="w", font=("Microsoft YaHei UI", 10, "bold"),
            padx=10, pady=7,
        ).pack(fill="x")
        self._menu_separator(panel)
        self._menu_item(panel, "✎  在气泡里输入", self._begin_input)
        self._menu_item(panel, "■  打断当前回复", self._stop)
        if self.on_play_intro:
            self._menu_item(panel, "▶  播放预录介绍（约40秒）", self.on_play_intro)
        if self.on_end_recording:
            self._menu_item(panel, "结束录制模式", self.on_end_recording)
        self._menu_item(panel, f"选择游戏 · {self.game_title}", self.on_switch_game)
        self._menu_item(panel, f"切换角色 · {self.alternate_character}", self.on_switch_character)
        if self.on_open_debug:
            self._menu_item(panel, "打开调试台", self.on_open_debug)
        self._menu_separator(panel)
        ocr_text = self.get_ocr_status() if self.get_ocr_status else "OCR：未配置"
        self._menu_item(panel, f"◉  {ocr_text}", self._toggle_ocr)
        self._menu_item(panel, "↻  重启 OCR 采集器", self._restart_ocr)
        if self.on_select_ocr_region:
            self._menu_item(panel, "▣  手动框选识别区域", self.on_select_ocr_region)
        if self.on_reset_ocr_region:
            self._menu_item(panel, "↺  恢复默认识别区域", self.on_reset_ocr_region)
        self._menu_separator(panel)
        self._menu_scale_row(panel)
        self._menu_chattiness_row(panel)
        self._menu_voice_volume_row(panel)
        top_label = "✓  始终置顶" if self.always_on_top else "　 始终置顶"
        self._menu_item(panel, top_label, self._toggle_topmost)
        self._menu_separator(panel)
        self._menu_item(panel, "×  退出桌宠", self.close, danger=True)

        menu.update_idletasks()
        width, height = 246, menu.winfo_reqheight()
        screen_w, screen_h = menu.winfo_screenwidth(), menu.winfo_screenheight()
        x = min(event.x_root, screen_w - width - 8)
        y = min(event.y_root, screen_h - height - 8)
        menu.geometry(f"{width}x{height}+{max(8, x)}+{max(8, y)}")
        if self._aura is not None:
            # 菜单和气泡都是 topmost；先把光环退到普通层，避免盖住菜单文字。
            self._aura.set_topmost(False)
        menu.focus_force()
        menu.bind("<FocusOut>", lambda _e: menu.after(120, self._dismiss_unfocused_menu))
        menu.bind("<Escape>", lambda _e: self._dismiss_menu())
        return "break"

    def _menu_item(
        self, parent: tk.Misc, text: str, command: Callable,
        *, danger: bool = False,
    ) -> None:
        normal = "#ffafb5" if danger else TEXT
        label = tk.Label(
            parent, text=text, bg=MENU_BG, fg=normal, anchor="w",
            padx=11, pady=7, font=("Microsoft YaHei UI", 9), cursor="hand2",
        )
        label.pack(fill="x", pady=1)
        label.bind("<Enter>", lambda _e: label.configure(bg=MENU_HOVER))
        label.bind("<Leave>", lambda _e: label.configure(bg=MENU_BG))
        label.bind("<Button-1>", lambda _e: self._run_menu_action(command))

    def _menu_scale_row(self, parent: tk.Misc) -> None:
        row = tk.Frame(parent, bg=MENU_BG)
        row.pack(fill="x", pady=2)
        tk.Label(
            row, text="窗口大小", bg=MENU_BG, fg=MUTED,
            font=("Microsoft YaHei UI", 9), padx=11,
        ).pack(side="left")
        self._scale_button(row, "－", -SCALE_STEP)
        tk.Label(
            row, text=f"{round(self.scale * 100)}%", width=5,
            bg=MENU_BG, fg=ACCENT, font=("Microsoft YaHei UI", 9, "bold"),
        ).pack(side="right")
        self._scale_button(row, "＋", SCALE_STEP)

    def _scale_button(self, parent: tk.Misc, text: str, delta: float) -> None:
        label = tk.Label(
            parent, text=text, bg="#192632", fg=TEXT, width=3, pady=4,
            font=("Microsoft YaHei UI", 10, "bold"), cursor="hand2",
        )
        label.pack(side="right", padx=2)
        label.bind("<Enter>", lambda _e: label.configure(bg="#284156"))
        label.bind("<Leave>", lambda _e: label.configure(bg="#192632"))
        label.bind("<Button-1>", lambda _e: self._change_scale(delta))

    def _menu_chattiness_row(self, parent: tk.Misc) -> None:
        row = tk.Frame(parent, bg=MENU_BG)
        row.pack(fill="x", pady=2)
        tk.Label(
            row, text="话痨程度", bg=MENU_BG, fg=MUTED,
            font=("Microsoft YaHei UI", 9), padx=11,
        ).pack(side="left")
        for level in (4, 3, 2, 1):
            selected = level == self.chattiness
            label = tk.Label(
                row, text=CHATTINESS_LABELS[level],
                bg=ACCENT if selected else "#192632",
                fg="#07121b" if selected else TEXT,
                width=4 if level == 4 else 2, pady=4,
                font=("Microsoft YaHei UI", 9, "bold"), cursor="hand2",
            )
            label.pack(side="right", padx=1)
            if not selected:
                label.bind("<Enter>", lambda _e, w=label: w.configure(bg="#284156"))
                label.bind("<Leave>", lambda _e, w=label: w.configure(bg="#192632"))
            label.bind("<Button-1>", lambda _e, value=level: self._set_chattiness(value))

    @staticmethod
    def _limit_voice_volume(value: object) -> float:
        try:
            volume = float(value)
            return min(2.0, max(0.0, volume)) if math.isfinite(volume) else 1.0
        except (TypeError, ValueError):
            return 1.0

    def _set_voice_volume(self, volume: float) -> None:
        volume = self._limit_voice_volume(volume)
        if volume == self.voice_volume:
            return
        self.voice_volume = volume
        if self.on_voice_volume:
            self.on_voice_volume(volume)
        self._save_state()

    def _menu_voice_volume_row(self, parent: tk.Misc) -> None:
        row = tk.Frame(parent, bg=MENU_BG)
        row.pack(fill="x", padx=11, pady=4)
        heading = tk.Frame(row, bg=MENU_BG)
        heading.pack(fill="x")
        tk.Label(heading, text="语音音量", bg=MENU_BG, fg=MUTED,
                 font=("Microsoft YaHei UI", 9)).pack(side="left")
        value_label = tk.Label(heading, bg=MENU_BG, fg=ACCENT,
                               font=("Microsoft YaHei UI", 9, "bold"))
        value_label.pack(side="right")

        def changed(value):
            percent = round(float(value))
            value_label.configure(text="静音" if percent == 0 else f"{percent}%")
            self._set_voice_volume(percent / 100)

        slider = tk.Scale(row, from_=0, to=200, resolution=5, orient="horizontal",
                          showvalue=False, bg=MENU_BG, fg=TEXT, troughcolor="#192632",
                          activebackground=ACCENT, highlightthickness=0, bd=0,
                          sliderlength=16, takefocus=True)
        slider.set(round(self.voice_volume * 100))
        value_label.configure(text="静音" if self.voice_volume == 0 else f"{round(self.voice_volume * 100)}%")
        slider.configure(command=changed)
        slider.pack(fill="x", pady=3)
        buttons = tk.Frame(row, bg=MENU_BG)
        buttons.pack(fill="x")
        for label, percent in (("静音", 0), ("恢复 100%", 100)):
            tk.Button(buttons, text=label, command=lambda p=percent: slider.set(p),
                      bg="#192632", fg=TEXT, activebackground=MENU_HOVER,
                      activeforeground=TEXT, bd=0, padx=8, pady=2,
                      font=("Microsoft YaHei UI", 8)).pack(side="left", padx=(0, 6))

    def _dismiss_unfocused_menu(self) -> None:
        menu = self._menu
        if menu is not None:
            focused = menu.focus_get()
            if focused is None or focused.winfo_toplevel() != menu:
                self._dismiss_menu()

    def _set_chattiness(self, level: int) -> None:
        level = self._limit_chattiness(level)
        if level == self.chattiness:
            self._dismiss_menu()
            return
        self.chattiness = level
        self._save_state()
        self._dismiss_menu()
        if self.on_chattiness:
            self.on_chattiness(level)

    @staticmethod
    def _menu_separator(parent: tk.Misc) -> None:
        tk.Frame(parent, bg="#263746", height=1).pack(fill="x", padx=8, pady=4)

    def _run_menu_action(self, command: Callable) -> None:
        self._dismiss_menu()
        command()

    def _dismiss_menu(self) -> None:
        menu, self._menu = self._menu, None
        if menu is not None:
            try:
                menu.destroy()
            except tk.TclError:
                pass

    def _toggle_ocr(self) -> None:
        if self.on_toggle_ocr:
            self.on_toggle_ocr()

    def _restart_ocr(self) -> None:
        if self.on_restart_ocr:
            self.on_restart_ocr()

    def _toggle_topmost(self) -> None:
        self.always_on_top = not self.always_on_top
        self.root.attributes("-topmost", self.always_on_top)
        self.bubble.attributes("-topmost", self.always_on_top)
        if self._aura is not None:
            # 光环跟随置顶状态；菜单打开时仍让它留在菜单下面。
            self._aura.set_topmost(self.always_on_top and self._menu is None)
        self._queue_character_front()
        self._save_state()

    # ------------------------------------------------------------------- state
    def _load_state(self) -> dict:
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    def _save_state(self) -> None:
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            self.state_path.write_text(
                json.dumps(
                    {
                        "scale": self.scale,
                        "always_on_top": self.always_on_top,
                        "chattiness": self.chattiness,
                        "voice_volume": self.voice_volume,
                    },
                    ensure_ascii=False, indent=2,
                ),
                encoding="utf-8",
            )
        except OSError as exc:
            log.debug("UI 状态保存失败：%s", exc)

    # --------------------------------------------------------------- messages
    def _poll(self) -> None:
        try:
            while True:
                kind, _game_id, payload = self.ui_queue.get_nowait()
                if kind == "utterance" and not payload.ui_cancelled:
                    self._show_utterance(payload)
                elif kind == "interrupt":
                    self._set_bubble("已打断，重新生成……", MUTED)
                elif kind == "idle":
                    self.set_idle()
        except queue.Empty:
            pass
        if not self._closing:
            self.root.after(80, self._poll)

    def _show_utterance(self, utterance: Utterance) -> None:
        utterance.ui_displayed = True
        self._paint_emotion(utterance.emotion or "neutral")
        self._set_bubble(utterance.say)

    def set_thinking(self) -> None:
        self._paint_emotion("thinking")
        self._set_bubble("思考中……", MUTED)

    def set_idle(self) -> None:
        self._paint_emotion("neutral")

    def show_notice(self, message: str) -> None:
        self._set_bubble(message, MUTED)

    def show_error(self, message: str) -> None:
        self._set_bubble(f"出错了：{message}", ERROR)

    def _stop(self) -> None:
        if self.on_stop:
            self.on_stop()
        self.set_idle()
        self._set_bubble("已打断。", MUTED)

    def close(self) -> None:
        if self._closing:
            return
        self._closing = True
        for job in (self._surface_job, self._hover_job, self._layer_job, self._fairy_job):
            if job is not None:
                self.root.after_cancel(job)
        self._fairy_job = None
        if self._aura is not None:
            self._aura.close()
            self._aura = None
        self._dismiss_menu()
        self._save_state()
        try:
            self.on_close()
        finally:
            try:
                self.bubble.destroy()
            except tk.TclError:
                pass
            self.root.destroy()

    def run(self) -> None:
        self.root.mainloop()


PetWindow = PolishedPetWindow

__all__ = ["CHATTINESS_LABELS", "PetSpeechSink", "PetWindow", "PolishedPetWindow"]
