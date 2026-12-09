"""Fairy 动态机械眼。

从 fairy-dsh 的 `fairy-visual` SVG/CSS 动画状态机移植到 Pillow：
蓝色外盘、旋转的四角睫毛、由内向外的眼球呼吸、扫描线、横向故障切片、
偶尔向外扩散的淡透明光环、扩散脉冲，以及 thinking / comforting 的眼睑裁剪。

桌宠仍通过 `emotion` 接口驱动它；这里只负责把 emotion 映射成
normal / thinking / comforting 三种视觉状态并逐帧渲染。
"""

from __future__ import annotations

import math
import random
import time
from dataclasses import dataclass

from PIL import Image, ImageChops, ImageDraw, ImageEnhance

# 逻辑画布。主眼 SVG 的 160×160 视口放在 (40, 40)，留出 halo / 脉冲的余量。
LOGICAL = 240.0
CENTER = 120.0
ORIGIN = 40.0

# 与 mascot-geometry.js 保持一致。
OUTER_DISC_RADIUS = 68.0
OUTER_STROKE_WIDTH = 1.2
OUTER_HALO_RADIUS = 79.0
SCLERA_RADIUS = 48.0
SCLERA_CONTACT_STROKE_WIDTH = 0.8
SCLERA_HALO_RADIUS = 56.0
PUPIL_RADIUS = 16.0
HIGHLIGHT_CENTER = (98.0, 100.5)
HIGHLIGHT_RADIUS = 11.0
HIGHLIGHT_HALO_RADIUS = 18.0
OUTER_VISIBLE_EDGE = OUTER_DISC_RADIUS + OUTER_STROKE_WIDTH / 2
EYE_GROUP_SCALE = 0.90

# 偶尔向外扩散的淡透明光环。纹理半径留出扩散余量，放大后仍贴住画布边缘。
HALO_RING_RADIUS = 100.0
HALO_RING_EXPAND = (0.94, 1.20)
HALO_RING_DURATION = 1.8

MASCOT_STATE_MAP = {
    "neutral": "normal",
    "smug": "normal",
    "surprised": "normal",
    "thinking": "thinking",
    "sad": "comforting",
    "angry": "comforting",
    "pout": "comforting",
}
VALID_STATES = {"normal", "thinking", "comforting"}


def emotion_to_state(emotion: str | None) -> str:
    """把输出协议里的 emotion 映射成动态眼状态。"""
    return MASCOT_STATE_MAP.get(str(emotion or "").strip().lower(), "normal")


def _hex_rgb(value: str) -> tuple[int, int, int]:
    value = value.lstrip("#")
    return int(value[0:2], 16), int(value[2:4], 16), int(value[4:6], 16)


def _ease_eye_phase(value: float) -> float:
    """复刻 mascot-runtime.js 的 cubic-bezier(.72, 0, .28, 1) 求值。"""
    x = max(0.0, min(1.0, value))
    low, high = 0.0, 1.0
    t = 0.5
    for _ in range(12):
        t = (low + high) / 2
        x_value = 3 * (1 - t) * (1 - t) * t * 0.72 + 3 * (1 - t) * t * t * 0.28 + t * t * t
        if x_value < x:
            low = t
        else:
            high = t
    t = (low + high) / 2
    return 3 * (1 - t) * t * t + t * t * t


def read_eye_progress(phase: float) -> float:
    cycle = ((phase % 1.0) + 1.0) % 1.0
    # 二分求值在端点会有 1e-8 级残差；直接固定端点，保证周期边界干净。
    if cycle == 0.0:
        return 0.0
    if cycle == 0.5:
        return 1.0
    return _ease_eye_phase(cycle * 2 if cycle <= 0.5 else 2 - cycle * 2)


@dataclass(frozen=True)
class _GlitchFrame:
    mode: str
    pulse: int
    strength: float


class FairyEyeRenderer:
    """线程内渲染器；每次 frame() 返回 render_px × render_px 的 RGBA 图。"""

    def __init__(
        self,
        *,
        render_px: int = 360,
        seed: int | None = None,
    ) -> None:
        self.size = max(160, int(render_px))
        self.scale = self.size / LOGICAL
        self._rng = random.Random(seed)
        self._epoch = time.monotonic()
        self._state = "normal"
        self._transition_until = -1.0
        self._glitch_mode = "threads"
        self._glitch_start = -1.0
        self._glitch_until = -1.0
        self._glitch_id = 0
        self._next_glitch = self._rng.uniform(2.3, 4.6)
        self._flicker_start = -1.0
        self._flicker_until = -1.0
        self._flicker_opacity = 1.0
        self._next_flicker = self._rng.uniform(1.75, 3.6)
        self._ring_start = -1.0
        self._ring_until = -1.0
        self._next_ring = self._rng.uniform(2.6, 4.8)

        self._disc_mask = self._ellipse_mask(OUTER_DISC_RADIUS - 1)
        self._outer_disc = self._build_outer_disc()
        self._outer_halo = self._build_radial_static(
            (CENTER, CENTER), OUTER_HALO_RADIUS, _hex_rgb("#f4fbff"),
            [
                (0.00, 0.0), (0.80, 0.0), (0.84, 0.12),
                (OUTER_VISIBLE_EDGE / OUTER_HALO_RADIUS, 0.34),
                (0.90, 0.22), (0.95, 0.08), (0.99, 0.025), (1.00, 0.0),
            ],
        )
        self._sclera_halo = self._build_radial_static(
            (CENTER, CENTER), SCLERA_HALO_RADIUS, (255, 255, 255),
            [
                (0.00, 0.0), (0.82, 0.0),
                ((SCLERA_RADIUS + SCLERA_CONTACT_STROKE_WIDTH / 2) / SCLERA_HALO_RADIUS, 0.22),
                (0.875, 0.28), (0.89, 0.19), (0.91, 0.11), (0.94, 0.07),
                (0.96, 0.035), (1.00, 0.0),
            ],
            compact=True,
        )
        highlight_pos = (ORIGIN + HIGHLIGHT_CENTER[0], ORIGIN + HIGHLIGHT_CENTER[1])
        self._highlight_halo = self._build_radial_static(
            highlight_pos, HIGHLIGHT_HALO_RADIUS, _hex_rgb("#f5f8fd"),
            [
                (0.00, 0.0), (0.53, 0.0), (0.56, 0.16),
                (HIGHLIGHT_RADIUS / HIGHLIGHT_HALO_RADIUS, 0.43),
                (0.72, 0.19), (0.77, 0.12), (0.83, 0.055),
                (0.89, 0.02), (0.96, 0.004), (1.00, 0.0),
            ],
            compact=True,
        )
        self._scanlines = self._build_scanlines()
        self._lash_base = self._build_lash_base()
        self._ring_texture = self._build_ring_texture()

    # ------------------------------------------------------------------ clock
    def _clock(self, now: float | None) -> float:
        return time.monotonic() - self._epoch if now is None else float(now)

    def reset(self) -> None:
        self._epoch = time.monotonic()
        self._transition_until = -1.0
        self._glitch_start = -1.0
        self._glitch_until = -1.0
        self._next_glitch = self._rng.uniform(2.3, 4.6)
        self._flicker_start = -1.0
        self._flicker_until = -1.0
        self._next_flicker = self._rng.uniform(1.75, 3.6)
        self._ring_start = -1.0
        self._ring_until = -1.0
        self._next_ring = self._rng.uniform(2.6, 4.8)

    def set_state(self, state: str, now: float | None = None) -> None:
        normalized = state if state in VALID_STATES else "normal"
        moment = self._clock(now)
        if normalized != self._state:
            self._state = normalized
            self._transition_until = moment + 0.50

    # --------------------------------------------------------------- caches
    def _ellipse_mask(self, radius: float) -> Image.Image:
        mask = Image.new("L", (self.size, self.size), 0)
        draw = ImageDraw.Draw(mask)
        radius_px = radius * self.scale
        draw.ellipse(
            [CENTER * self.scale - radius_px, CENTER * self.scale - radius_px,
             CENTER * self.scale + radius_px, CENTER * self.scale + radius_px],
            fill=255,
        )
        return mask

    def _radial_image(
        self, center: tuple[float, float], radius: float,
        stops: list[tuple[float, tuple[int, int, int], float]],
    ) -> Image.Image:
        """按 offset 插值 RGB + alpha 的径向渐变；只生成一次。"""
        # 透明区域保留渐变颜色，缩放/插值时不会把黑色混进发光边缘。
        image = Image.new("RGBA", (self.size, self.size), stops[0][1] + (0,))
        pixels = image.load()
        cx, cy = center[0] * self.scale, center[1] * self.scale
        radius_px = radius * self.scale
        left = max(0, int(math.floor(cx - radius_px)))
        right = min(self.size, int(math.ceil(cx + radius_px)) + 1)
        top = max(0, int(math.floor(cy - radius_px)))
        bottom = min(self.size, int(math.ceil(cy + radius_px)) + 1)
        for y in range(top, bottom):
            dy = y - cy
            for x in range(left, right):
                distance = math.hypot(x - cx, dy) / radius_px
                if distance > 1.0:
                    continue
                for index in range(1, len(stops)):
                    if distance <= stops[index][0]:
                        start, end = stops[index - 1], stops[index]
                        span = max(1e-6, end[0] - start[0])
                        blend = (distance - start[0]) / span
                        color = tuple(
                            round(start[1][channel] + (end[1][channel] - start[1][channel]) * blend)
                            for channel in range(3)
                        )
                        alpha = round((start[2] + (end[2] - start[2]) * blend) * 255)
                        pixels[x, y] = color + (max(0, min(255, alpha)),)
                        break
        return image

    def _build_outer_disc(self) -> Image.Image:
        disc = self._radial_image(
            (CENTER, CENTER), OUTER_DISC_RADIUS,
            [
                (0.00, _hex_rgb("#4053f0"), 1.0),
                (0.54, _hex_rgb("#3045dc"), 1.0),
                (1.00, _hex_rgb("#3d50c8"), 1.0),
            ],
        )
        draw = ImageDraw.Draw(disc)
        radius_px = OUTER_DISC_RADIUS * self.scale
        draw.ellipse(
            [CENTER * self.scale - radius_px, CENTER * self.scale - radius_px,
             CENTER * self.scale + radius_px, CENTER * self.scale + radius_px],
            outline=(242, 251, 255, 255),
            width=max(1, round(OUTER_STROKE_WIDTH * self.scale)),
        )
        return disc

    def _build_radial_static(
        self, center: tuple[float, float], radius: float,
        color: tuple[int, int, int], alpha_stops: list[tuple[float, float]],
        *, compact: bool = False,
    ) -> Image.Image:
        image = self._radial_image(
            center, radius,
            [(offset, color, alpha) for offset, alpha in alpha_stops],
        )
        if not compact:
            return image
        # 缩放到动态半径时只需要渐变本身，不能带着整张画布的空白区域一起缩放。
        radius_px = radius * self.scale
        cx, cy = center[0] * self.scale, center[1] * self.scale
        box = (
            max(0, int(math.floor(cx - radius_px))),
            max(0, int(math.floor(cy - radius_px))),
            min(self.size, int(math.ceil(cx + radius_px))),
            min(self.size, int(math.ceil(cy + radius_px))),
        )
        return image.crop(box)

    def _build_scanlines(self) -> Image.Image:
        lines = Image.new("RGBA", (self.size, self.size), (0, 0, 0, 0))
        draw = ImageDraw.Draw(lines)
        step = max(2, round(4 * self.scale))
        height = max(1, round(self.scale))
        left = (ORIGIN + 12) * self.scale
        right = (ORIGIN + 148) * self.scale
        for y in range(10, 156, 4):
            draw.rectangle(
                [left, (ORIGIN + y) * self.scale,
                 right, (ORIGIN + y) * self.scale + height],
                fill=(201, 248, 255, 6),
            )
        lines.putalpha(ImageChops.multiply(lines.getchannel("A"), self._disc_mask))
        return lines

    def _build_lash_base(self) -> Image.Image:
        lash = Image.new("RGBA", (self.size, self.size), (0, 0, 0, 0))
        draw = ImageDraw.Draw(lash)
        color = (43, 51, 136, 255)
        center = CENTER * self.scale
        circle_radius = 51.75 * self.scale
        draw.ellipse(
            [center - circle_radius, center - circle_radius,
             center + circle_radius, center + circle_radius],
            fill=color,
        )
        side = 86 * self.scale
        draw.rounded_rectangle(
            [(ORIGIN + 37) * self.scale, (ORIGIN + 37) * self.scale,
             (ORIGIN + 37) * self.scale + side, (ORIGIN + 37) * self.scale + side],
            radius=max(1, round(2 * self.scale)),
            fill=color,
        )
        lash.putalpha(ImageChops.multiply(lash.getchannel("A"), self._disc_mask))
        # 旋转中心就是画布中心，后续直接 rotate 整层即可。
        return lash

    def _build_ring_texture(self) -> Image.Image:
        """柔边光环纹理；按帧放大并整体调透明度，形成向外扩散的淡透明光环。"""
        return self._build_radial_static(
            (CENTER, CENTER), HALO_RING_RADIUS, _hex_rgb("#ffffff"),
            [
                (0.00, 0.0), (0.40, 0.0), (0.56, 0.05), (0.68, 0.18),
                (0.78, 0.34), (0.86, 0.44), (0.91, 0.30), (0.95, 0.14),
                (0.98, 0.04), (1.00, 0.0),
            ],
            compact=True,
        )

    # -------------------------------------------------------------- effects
    def _advance_effects(self, now: float) -> None:
        if now >= self._next_glitch:
            self._glitch_mode = "blocks" if self._glitch_mode == "threads" else "threads"
            self._glitch_start = now
            self._glitch_until = now + (0.32 if self._glitch_mode == "threads" else 0.44)
            self._glitch_id += 1
            self._next_glitch = self._glitch_until + self._rng.uniform(2.3, 4.6)
        if now >= self._next_flicker:
            self._flicker_start = now
            self._flicker_until = now + self._rng.uniform(0.155, 0.255)
            self._flicker_opacity = self._rng.uniform(0.55, 1.0)
            self._next_flicker = self._flicker_until + self._rng.uniform(1.75, 3.6)
        if now >= self._next_ring:
            self._ring_start = now
            self._ring_until = now + HALO_RING_DURATION
            self._next_ring = self._ring_until + self._rng.uniform(2.6, 4.8)

    def _glitch_frame(self, now: float) -> _GlitchFrame | None:
        if now < self._transition_until:
            pulse = int(now * 30)
            return _GlitchFrame("blocks" if pulse % 2 == 0 else "threads", pulse, 1.55)
        if self._glitch_start <= now < self._glitch_until:
            return _GlitchFrame(
                self._glitch_mode,
                int((now - self._glitch_start) / 0.04),
                1.0,
            )
        return None

    def _flicker_opacity_at(self, now: float) -> float:
        if not (self._flicker_start <= now < self._flicker_until):
            return 0.0
        progress = (now - self._flicker_start) / max(1e-6, self._flicker_until - self._flicker_start)
        keys = [(0.0, 0.0), (0.22, 0.04), (0.48, 0.012), (0.72, 0.03), (1.0, 0.0)]
        for index in range(1, len(keys)):
            if progress <= keys[index][0]:
                start, end = keys[index - 1], keys[index]
                blend = (progress - start[0]) / max(1e-6, end[0] - start[0])
                return (start[1] + (end[1] - start[1]) * blend) * self._flicker_opacity
        return 0.0

    # --------------------------------------------------------------- drawing
    def _circle(self, draw: ImageDraw.ImageDraw, radius: float,
                fill=None, outline=None, width: int = 1) -> None:
        center = CENTER * self.scale
        radius_px = radius * self.scale
        draw.ellipse(
            [center - radius_px, center - radius_px,
             center + radius_px, center + radius_px],
            fill=fill, outline=outline, width=width,
        )

    def _paint_scaled(
        self, target: Image.Image, source: Image.Image,
        center: tuple[float, float], nominal_radius: float, factor: float,
    ) -> None:
        radius_px = nominal_radius * self.scale * factor
        if radius_px <= 0:
            return
        side = max(2, round(radius_px * 2))
        scaled = source.resize((side, side), Image.Resampling.LANCZOS)
        cx, cy = center[0] * self.scale, center[1] * self.scale
        target.alpha_composite(scaled, (round(cx - side / 2), round(cy - side / 2)))

    def _pulse_layer(self, now: float) -> Image.Image | None:
        cycle = now % 4.0
        phase = cycle / 4.0
        if phase < 0.36:
            scale = 0.98 + (2.78 - 0.98) * (phase / 0.36)
        else:
            scale = 2.78
        keys = [(0.0, 0.0), (0.05, 0.72), (0.12, 0.52), (0.20, 0.19), (0.27, 0.0), (1.0, 0.0)]
        alpha = 0.0
        for index in range(1, len(keys)):
            if phase <= keys[index][0]:
                start, end = keys[index - 1], keys[index]
                blend = (phase - start[0]) / max(1e-6, end[0] - start[0])
                alpha = start[1] + (end[1] - start[1]) * blend
                break
        if alpha <= 0:
            return None
        # 环线本身要是白色，否则 alpha 合成出来是一圈暗环。
        layer = Image.new("RGBA", (self.size, self.size), _hex_rgb("#f2fbff") + (0,))
        mask = Image.new("L", (self.size, self.size), 0)
        draw = ImageDraw.Draw(mask)
        radius_px = 52 * self.scale * scale
        center = CENTER * self.scale
        for stroke, opacity in ((20, 0.05), (16, 0.06), (12, 0.08), (8, 0.10), (4.5, 0.09)):
            draw.ellipse(
                [center - radius_px, center - radius_px,
                 center + radius_px, center + radius_px],
                outline=round(alpha * 0.92 * opacity * 255),
                width=max(1, round(stroke * self.scale * scale)),
            )
        layer.putalpha(mask)
        return layer

    def _ring_layer(self, now: float) -> Image.Image | None:
        """偶尔触发：一圈柔光从外盘边缘向外扩散并淡出。"""
        if not (self._ring_start <= now < self._ring_until):
            return None
        progress = (now - self._ring_start) / max(1e-6, self._ring_until - self._ring_start)
        expand_start, expand_end = HALO_RING_EXPAND
        factor = expand_start + (expand_end - expand_start) * progress
        keys = [(0.0, 0.0), (0.22, 0.95), (0.55, 0.62), (0.82, 0.22), (1.0, 0.0)]
        alpha = 0.0
        for index in range(1, len(keys)):
            if progress <= keys[index][0]:
                start, end = keys[index - 1], keys[index]
                blend = (progress - start[0]) / max(1e-6, end[0] - start[0])
                alpha = start[1] + (end[1] - start[1]) * blend
                break
        if alpha <= 0:
            return None
        side = max(2, round(HALO_RING_RADIUS * self.scale * factor * 2))
        ring = self._ring_texture.resize((side, side), Image.Resampling.LANCZOS)
        ring.putalpha(ring.getchannel("A").point(lambda value: round(value * alpha)))
        layer = Image.new("RGBA", (self.size, self.size), (0, 0, 0, 0))
        center = CENTER * self.scale
        layer.alpha_composite(ring, (round(center - side / 2), round(center - side / 2)))
        return layer

    def _eye_layer(self, now: float) -> Image.Image:
        phase = (now / 1.44) % 1.0
        layer = Image.new("RGBA", (self.size, self.size), (0, 0, 0, 0))

        sclera_scale = 0.985 + (0.91 - 0.985) * read_eye_progress(phase + 0.0 / 1.44)
        layer_three_scale = 1.0 + (0.90 - 1.0) * read_eye_progress(phase + 0.045 / 1.44)
        layer_two_scale = 1.0 + (0.87 - 1.0) * read_eye_progress(phase + 0.090 / 1.44)
        layer_one_scale = 1.0 + (0.85 - 1.0) * read_eye_progress(phase + 0.180 / 1.44)

        draw = ImageDraw.Draw(layer)
        # 眼白 + 静态 halo + 接触边。
        self._circle(draw, SCLERA_RADIUS * EYE_GROUP_SCALE * sclera_scale, fill=(238, 240, 245, 255))
        self._paint_scaled(
            layer, self._sclera_halo, (CENTER, CENTER),
            SCLERA_HALO_RADIUS * EYE_GROUP_SCALE, sclera_scale,
        )
        self._circle(
            draw, SCLERA_RADIUS * EYE_GROUP_SCALE * sclera_scale,
            outline=(255, 255, 255, 41),
            width=max(1, round(SCLERA_CONTACT_STROKE_WIDTH * EYE_GROUP_SCALE * sclera_scale * self.scale)),
        )

        # 由内向外四层眼球。
        self._circle(draw, 33 * EYE_GROUP_SCALE * layer_three_scale, fill=(157, 174, 224, 255))
        self._circle(draw, 24.15 * EYE_GROUP_SCALE * layer_two_scale, fill=(238, 240, 245, 255))
        self._circle(draw, 23.5 * EYE_GROUP_SCALE * layer_two_scale, fill=(49, 123, 207, 255))
        self._circle(
            draw, 16.6 * EYE_GROUP_SCALE * layer_one_scale,
            outline=(245, 248, 253, 255),
            width=max(1, round(0.1 * EYE_GROUP_SCALE * layer_one_scale * self.scale)),
        )
        self._circle(draw, PUPIL_RADIUS * EYE_GROUP_SCALE * layer_one_scale, fill=(59, 61, 138, 255))

        # 高光跟随 layer-two 缩放。
        highlight = (
            CENTER + (HIGHLIGHT_CENTER[0] - 80.0) * EYE_GROUP_SCALE * layer_two_scale,
            CENTER + (HIGHLIGHT_CENTER[1] - 80.0) * EYE_GROUP_SCALE * layer_two_scale,
        )
        self._paint_scaled(
            layer, self._highlight_halo, highlight,
            HIGHLIGHT_HALO_RADIUS * EYE_GROUP_SCALE, layer_two_scale,
        )
        glow_radius = HIGHLIGHT_RADIUS * EYE_GROUP_SCALE * layer_two_scale
        draw.ellipse(
            [highlight[0] * self.scale - glow_radius * self.scale,
             highlight[1] * self.scale - glow_radius * self.scale,
             highlight[0] * self.scale + glow_radius * self.scale,
             highlight[1] * self.scale + glow_radius * self.scale],
            fill=(245, 248, 253, 255),
        )
        return layer

    def _clip_eye(self, eye: Image.Image, now: float, state: str) -> Image.Image:
        phase = (now / 1.44) % 1.0
        progress = read_eye_progress(phase)
        mask = Image.new("L", (self.size, self.size), 0)
        draw = ImageDraw.Draw(mask)

        if state == "thinking":
            control_y = 90.0
            translate = 14.5 + progress
            scale_y = 0.55 + 0.45 * progress
        else:
            control_y = 30.0
            translate = -4.0 + 8.0 * progress
            scale_y = 1.0

        points: list[tuple[float, float]] = []
        for index in range(17):
            t = index / 16.0
            x_main = (1 - t) * (1 - t) * 20 + 2 * (1 - t) * t * 80 + t * t * 140
            y_main = (1 - t) * (1 - t) * 60 + 2 * (1 - t) * t * control_y + t * t * 60
            y_main = 60 + (y_main - 60) * scale_y + translate
            points.append(((ORIGIN + x_main) * self.scale, (ORIGIN + y_main) * self.scale))
        points.extend([
            ((ORIGIN + 140) * self.scale, (ORIGIN + 160) * self.scale),
            ((ORIGIN + 20) * self.scale, (ORIGIN + 160) * self.scale),
        ])
        draw.polygon(points, fill=255)
        # 固定的下缘矩形，避免曲线缩放裁掉下眼睑。
        draw.rectangle(
            [0, (ORIGIN + 108) * self.scale, self.size, (ORIGIN + 160) * self.scale],
            fill=255,
        )
        eye.putalpha(ImageChops.multiply(eye.getchannel("A"), mask))
        return eye

    def _signal_layer(self, now: float) -> Image.Image:
        signal = Image.new("RGBA", (self.size, self.size), (0, 0, 0, 0))
        signal.alpha_composite(self._outer_disc)

        angle = -(now / 15.0) * 360.0
        lash = self._lash_base.rotate(angle, resample=Image.Resampling.BICUBIC)
        signal.alpha_composite(lash)

        eye = self._eye_layer(now)
        if self._state in {"thinking", "comforting"}:
            eye = self._clip_eye(eye, now, self._state)
        signal.alpha_composite(eye)

        flicker = self._flicker_opacity_at(now)
        if flicker > 0:
            overlay = Image.new("RGBA", (self.size, self.size), (0, 0, 0, 0))
            draw = ImageDraw.Draw(overlay)
            self._circle(draw, OUTER_VISIBLE_EDGE, fill=(255, 255, 255, round(flicker * 255)))
            signal.alpha_composite(overlay)

        signal.alpha_composite(self._scanlines)
        return signal

    # ---------------------------------------------------------------- glitch
    @staticmethod
    def _enhance(image: Image.Image, brightness: float, contrast: float) -> Image.Image:
        red, green, blue, alpha = image.split()
        rgb = Image.merge("RGB", (red, green, blue))
        rgb = ImageEnhance.Brightness(rgb).enhance(brightness)
        rgb = ImageEnhance.Contrast(rgb).enhance(contrast)
        red, green, blue = rgb.split()
        return Image.merge("RGBA", (red, green, blue, alpha))

    def _thread_shift(self, image: Image.Image, strength: float, pulse: int) -> Image.Image:
        output = Image.new("RGBA", image.size, (0, 0, 0, 0))
        step = max(2, int(round(2 * self.scale)))
        rng = random.Random(self._glitch_id * 1000 + pulse)
        phase_a = rng.uniform(0, math.tau)
        phase_b = rng.uniform(0, math.tau)
        for y in range(0, self.size, step):
            logical_y = y / self.scale - ORIGIN
            wave = (math.sin(logical_y * 0.09 + phase_a) + 0.55 * math.sin(logical_y * 0.16 + phase_b) + 1.55) / 3.1
            offset = (wave - 0.5) * strength + rng.uniform(-0.2, 0.2)
            dx = int(round(offset * self.scale))
            strip = image.crop((0, y, self.size, min(self.size, y + step)))
            output.paste(strip, (dx, y), strip)
        return output

    def _block_shift(self, image: Image.Image, strength: float, pulse: int) -> Image.Image:
        output = Image.new("RGBA", image.size, (0, 0, 0, 0))
        rng = random.Random(self._glitch_id * 1000 + pulse)
        weights = [rng.uniform(0.9, 1.1) for _ in range(5)]
        total = sum(weights)
        y = 12.0
        polarity = 1 if rng.random() < 0.5 else -1
        for index in range(5):
            height = 148.0 - y if index == 4 else 136.0 * weights[index] / total
            direction = polarity if index % 2 == 0 else -polarity
            offset = direction * (strength + rng.uniform(-0.35, 0.35))
            top = int(round((ORIGIN + y) * self.scale))
            bottom = int(round((ORIGIN + y + height) * self.scale))
            strip = image.crop((0, top, self.size, bottom))
            output.paste(strip, (int(round(offset * self.scale)), top), strip)
            y += height
        return output

    def _apply_glitch(self, image: Image.Image, frame: _GlitchFrame) -> Image.Image:
        transition = frame.strength > 1.0
        if frame.mode == "blocks":
            shifted = self._block_shift(
                image,
                frame.strength * (5.5 if transition else 2.6),
                frame.pulse,
            )
        else:
            shifted = self._thread_shift(
                image,
                frame.strength * (9.0 if transition else 6.0),
                frame.pulse,
            )
        return self._enhance(
            shifted,
            1.06 if transition else 1.02,
            1.08 if transition else 1.02,
        )

    # ----------------------------------------------------------------- frame
    def _aura_canvas(self, moment: float) -> Image.Image:
        """光环层：外盘柔光、扩散脉冲和偶发光环；不含眼球本体。"""
        canvas = Image.new("RGBA", (self.size, self.size), (0, 0, 0, 0))
        pulse = self._pulse_layer(moment)
        if pulse is not None:
            canvas.alpha_composite(pulse)
        ring = self._ring_layer(moment)
        if ring is not None:
            canvas.alpha_composite(ring)
        canvas.alpha_composite(self._outer_halo)
        return canvas

    def aura_frame(self, now: float | None = None) -> Image.Image:
        """只返回光环层，供逐像素透明窗口单独绘制。"""
        moment = self._clock(now)
        self._advance_effects(moment)
        return self._aura_canvas(moment)

    def frame(
        self,
        now: float | None = None,
        state: str | None = None,
        size: int | None = None,
        *,
        aura: bool = True,
    ) -> Image.Image:
        moment = self._clock(now)
        if state is not None:
            self.set_state(state, moment)
        self._advance_effects(moment)

        if aura:
            canvas = self._aura_canvas(moment)
        else:
            canvas = Image.new("RGBA", (self.size, self.size), (0, 0, 0, 0))

        signal = self._signal_layer(moment)
        glitch = self._glitch_frame(moment)
        if glitch is not None:
            signal = self._apply_glitch(signal, glitch)
        canvas.alpha_composite(signal)

        if size and size != self.size:
            side = max(96, int(size))
            canvas = canvas.resize((side, side), Image.Resampling.LANCZOS)
        return canvas


__all__ = [
    "FairyEyeRenderer",
    "MASCOT_STATE_MAP",
    "emotion_to_state",
    "read_eye_progress",
]
