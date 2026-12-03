"""
UI renderer — renders status/emoji/text/battery to the Whisplay HAT LCD.

Runs in a background thread at ~30 FPS, directly writing RGB565 to the LCD via SPI.
Adapted from whisplay-chatbot python/chatbot-ui.py (RenderThread).
"""

import os
import re
import time
import threading
import logging
import math
from io import BytesIO
from typing import TYPE_CHECKING

import numpy as np
from PIL import Image, ImageDraw, ImageFont, ImageOps

import config
from display.text_utils import (
    image_to_rgb565, wrap_text, draw_mixed_text, get_line_image, clear_line_cache,
    hex_to_rgb, luminance, TOOL_TAG_RE as _TOOL_TAG_RE,
)
from display.watercolor_backend import create_watercolor_renderer
from display.robot_backend import RustRobotRenderer
from display.watercolor_orb import ORB_VERTICAL_OFFSET

if TYPE_CHECKING:
    from hardware.whisplay_board import WhisplayBoard

log = logging.getLogger("display")

# Default font search paths
_ASSETS_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "assets")
_REQUIRED_FONT_PATH = os.path.join(_ASSETS_DIR, "NotoSansSC-Bold.ttf")
_WIFI_LEVEL_ICONS = {
    1: "wifi-weak.png",
    2: "wifi-medium.png",
    3: "wifi-strong.png",
}
_STATUS_ICON_HEIGHT = 15
_WATERCOLOR_STATUS_OVERLAY_HEIGHT = 40
_NETWORK_ICON_CENTER_SCALE = 1.4
_HEADER_TOP_Y = 8
_WIFI_EXTRA_UP_PX = 1
_TITLE_OFFSET_Y = -5
_EMOJI_OFFSET_Y = 10
_STATUS_ICON_GROUP_DOWN_PX = 5
_TOOL_TAG_BG = (8, 42, 112)
_TOOL_TAG_FG = (255, 255, 255)
_TOOL_TAG_COUNT_FG = (122, 205, 255)
_TOOL_TAG_MARGIN_Y = 2
_TERMINAL_FG = (80, 255, 120)
_TERMINAL_MARGIN_X = 8
_TERMINAL_MAX_LINES = 5


def _find_font(custom_path: str = "") -> str:
    if custom_path and os.path.exists(custom_path):
        return custom_path
    if os.path.exists(_REQUIRED_FONT_PATH):
        return _REQUIRED_FONT_PATH
    return ""


class DisplayState:
    """Thread-safe snapshot of what should be rendered."""

    def __init__(self):
        self.lock = threading.Lock()
        self.status: str = "Hello"
        self.emoji: str = "😄"
        self.text: str = ""
        self.battery_level: int = -1
        self.battery_color: tuple[int, int, int] = (128, 128, 128)
        self.wifi_signal_level: int = 0
        self.terminal_text: str = ""
        self.activity: str = "idle"
        self.scroll_top: float = 0.0
        self.scroll_speed: float = max(0.0, config.DISPLAY_SCROLL_SPEED)
        self._prev_text: str = ""

    def update(self, **kwargs):
        with self.lock:
            new_text = kwargs.get("text")
            if new_text is not None and new_text != self._prev_text:
                # Reset scroll when text changes (not appended)
                if not new_text.startswith(self._prev_text):
                    self.scroll_top = 0.0
                    clear_line_cache()
                self._prev_text = new_text
                self.text = new_text

            for key in (
                "status", "emoji", "battery_level", "battery_color",
                "wifi_signal_level", "scroll_speed", "terminal_text",
                "activity",
            ):
                if key in kwargs and kwargs[key] is not None:
                    setattr(self, key, kwargs[key])

    def snapshot(self):
        with self.lock:
            return {
                "status": self.status,
                "emoji": self.emoji,
                "text": self.text,
                "battery_level": self.battery_level,
                "battery_color": self.battery_color,
                "wifi_signal_level": self.wifi_signal_level,
                "terminal_text": self.terminal_text,
                "activity": self.activity,
                "scroll_top": self.scroll_top,
                "scroll_speed": self.scroll_speed,
            }


class UIRenderer(threading.Thread):
    """Background thread that continuously renders the UI to the LCD."""

    def __init__(self, board: "WhisplayBoard", font_path: str = "", fps: int | None = None):
        super().__init__(daemon=True)
        self.board = board
        self.ui_style = config.DISPLAY_UI_STYLE
        self.fps = fps or (config.WATERCOLOR_FPS if self.ui_style == "watercolor" else 30)
        if self.ui_style == "robot":
            self.fps = fps or config.ROBOT_FPS
        self.running = False
        self.state = DisplayState()
        self._audio_lock = threading.Lock()
        self._audio = {
            "user": self._empty_audio_features(),
            "assistant": self._empty_audio_features(),
        }
        self._watercolor_phase = 0.0
        self._watercolor_frame_at = time.monotonic()
        self._watercolor = None
        self._robot = None
        self._robot_rotate_requested = threading.Event()
        self._robot_started_at = self._watercolor_frame_at
        self._robot_idle_since = self._watercolor_frame_at
        self._watercolor_caption_source = ""
        self._watercolor_caption_page = 0
        self._watercolor_caption_started_at = self._watercolor_frame_at
        self._photo_lock = threading.Lock()
        self._photo_preview: dict | None = None
        self._photo_preview_until = 0.0

        resolved = _find_font(font_path)
        if not resolved:
            raise RuntimeError(
                f"Required font not found: {_REQUIRED_FONT_PATH}. "
                "Run install.sh to install NotoSansSC-Bold.ttf."
            )
        self._font_path = resolved
        self._text_font = None
        self._status_font = None
        self._emoji_font = None
        self._battery_font = None
        self._tool_tag_font = None
        self._terminal_font = None
        self._line_height = 0
        self._wifi_source_icon_cache: dict[str, Image.Image | None] = {}
        self._wifi_scaled_icon_cache: dict[tuple[str, int, float], Image.Image | None] = {}
        self._watercolor_status_overlay_cache: dict[
            tuple,
            tuple[int, int, int, int, np.ndarray, np.ndarray] | None,
        ] = {}

        if resolved:
            self._text_font = ImageFont.truetype(resolved, 20)
            self._status_font = ImageFont.truetype(resolved, 20)
            self._emoji_font = ImageFont.truetype(resolved, 40)
            self._battery_font = ImageFont.truetype(resolved, 13)
            self._tool_tag_font = ImageFont.truetype(resolved, 17)
            self._terminal_font = ImageFont.truetype(resolved, 8)
            asc, desc = self._text_font.getmetrics()
            self._line_height = asc + desc

        if self.ui_style == "watercolor":
            try:
                self._watercolor = create_watercolor_renderer(
                    threads=config.WATERCOLOR_THREADS,
                    width=self.board.LCD_WIDTH,
                    height=self.board.LCD_HEIGHT,
                    diameter=config.WATERCOLOR_DIAMETER,
                    render_scale=config.WATERCOLOR_RENDER_SCALE,
                    smooth_fbm=config.WATERCOLOR_SMOOTH_FBM,
                    temporal_3d=config.WATERCOLOR_TEMPORAL_3D,
                    audio_reactivity=config.WATERCOLOR_AUDIO_REACTIVITY,
                    speech_motion=config.WATERCOLOR_SPEECH_MOTION,
                    caption_font_path=resolved,
                    caption_font_size=config.WATERCOLOR_CAPTION_FONT_SIZE,
                    caption_offset_x=config.WATERCOLOR_CAPTION_OFFSET_X,
                )
            except Exception as exc:
                log.warning(
                    "watercolor renderer unavailable, falling back to classic UI: %s",
                    exc,
                )
                self.ui_style = "classic"
                self.fps = 30

        if self.ui_style == "robot":
            try:
                self._robot = RustRobotRenderer(
                    width=self.board.LCD_WIDTH,
                    height=self.board.LCD_HEIGHT,
                    diameter=config.WATERCOLOR_DIAMETER,
                    caption_font_path=resolved,
                    caption_font_size=config.WATERCOLOR_CAPTION_FONT_SIZE,
                    caption_offset_x=config.WATERCOLOR_CAPTION_OFFSET_X,
                )
            except Exception as exc:
                log.warning(
                    "robot renderer unavailable, falling back to classic UI: %s",
                    exc,
                )
                self.ui_style = "classic"
                self.fps = 30

        # Show startup screen
        self._render_logo()

    # ==================== Public API ====================
    def update(self, **kwargs):
        """Thread-safe update of display data."""
        self.state.update(**kwargs)

    def show_photo(self, image_path: str, duration: float | None = None):
        """Temporarily show a captured photo without blocking the render thread."""
        with Image.open(image_path) as source:
            image = source.convert("RGB")
        self._show_photo_image(image, duration=duration)

    def show_photo_bytes(
        self,
        jpeg: bytes,
        duration: float | None = None,
        caption: str = "",
    ):
        """Show an in-memory JPEG frame, used by the live camera viewfinder."""
        with Image.open(BytesIO(jpeg)) as source:
            source.load()
            image = source.convert("RGB")
        self._show_photo_image(image, duration=duration, caption=caption)

    def clear_photo(self):
        with self._photo_lock:
            self._photo_preview = None
            self._photo_preview_until = 0.0

    def _show_photo_image(
        self,
        image: Image.Image,
        duration: float | None = None,
        caption: str = "",
    ):
        width = self.board.LCD_WIDTH
        height = self.board.LCD_HEIGHT
        if self.ui_style == "robot":
            # Edge-to-edge crop: no matte or letterboxing in the small card.
            card_w = min(76, width)
            card_h = min(44, height)
            photo = ImageOps.fit(
                image, (card_w, card_h), Image.Resampling.LANCZOS
            )
            x0 = (width - card_w) // 2
            y0 = max(0, min(height - card_h, int(height * 0.14)))
            preview = {
                "kind": "robot", "x0": x0, "y0": y0,
                "x1": x0 + card_w, "y1": y0 + card_h,
                "rgb": np.asarray(photo, dtype=np.uint16),
                "alpha": np.full((card_h, card_w, 1), 255, dtype=np.uint16),
            }
        elif self.ui_style == "watercolor":
            diameter = min(config.WATERCOLOR_DIAMETER, width, height)
            photo = ImageOps.fit(
                image,
                (diameter, diameter),
                method=Image.Resampling.LANCZOS,
            )
            scale = 4
            mask_large = Image.new("L", (diameter * scale, diameter * scale), 0)
            ImageDraw.Draw(mask_large).ellipse(
                (0, 0, diameter * scale - 1, diameter * scale - 1), fill=255
            )
            mask = mask_large.resize(
                (diameter, diameter), Image.Resampling.LANCZOS
            )
            x0 = (width - diameter) // 2
            y0 = (height - diameter) // 2 + ORB_VERTICAL_OFFSET
            preview = {
                "kind": "watercolor",
                "x0": x0,
                "y0": y0,
                "x1": x0 + diameter,
                "y1": y0 + diameter,
                "rgb": np.asarray(photo, dtype=np.uint16),
                "alpha": np.asarray(mask, dtype=np.uint16)[..., None],
            }
        else:
            photo = ImageOps.fit(
                image,
                (width, height),
                method=Image.Resampling.LANCZOS,
            )
            if caption:
                draw = ImageDraw.Draw(photo)
                font = self._status_font or self._terminal_font
                bbox = draw.textbbox((0, 0), caption, font=font)
                text_w = bbox[2] - bbox[0]
                text_h = bbox[3] - bbox[1]
                x = max(4, (width - text_w) // 2)
                y = height - text_h - 10
                draw.rounded_rectangle(
                    (x - 5, y - 4, min(width - 3, x + text_w + 5), height - 3),
                    radius=4,
                    fill=(0, 0, 0),
                )
                draw.text((x, y), caption, font=font, fill=(255, 255, 255))
            preview = {
                "kind": "classic",
                "frame": image_to_rgb565(photo, width, height),
            }
        seconds = config.CAMERA_PREVIEW_SECONDS if duration is None else float(duration)
        with self._photo_lock:
            self._photo_preview = preview
            self._photo_preview_until = time.monotonic() + max(0.1, seconds)

    def _active_photo_preview(self) -> dict | None:
        with self._photo_lock:
            if self._photo_preview is None:
                return None
            if time.monotonic() >= self._photo_preview_until:
                self._photo_preview = None
                return None
            return self._photo_preview

    @staticmethod
    def _empty_audio_features() -> dict:
        return {
            "level": 0.0,
            "peak": 0.0,
            "bands": (0.0, 0.0, 0.0, 0.0),
            "cumulative": [0.0, 0.0, 0.0, 0.0],
            "updated_at": 0.0,
        }

    def update_audio(self, pcm: bytes, sample_rate: int, role: str):
        """Feed mono signed-16 PCM into the watercolor animation."""
        if self._watercolor is None or role not in self._audio or not pcm:
            return
        samples = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
        if samples.size < 16:
            return
        samples -= float(np.mean(samples))
        rms = float(np.sqrt(np.mean(samples * samples)))
        peak = float(np.max(np.abs(samples)))
        level = min(1.0, rms * 5.5)
        window = np.hanning(samples.size)
        # ChatGPT's advanced bloop analyses 240 linear FFT buckets, then
        # collapses them into three logarithmic 20 Hz..Nyquist bands. Median
        # energy prevents a single harmonic from moving every pigment layer.
        spectrum_amplitude = (
            np.abs(np.fft.rfft(samples * window))
            * (2.0 / max(1.0, float(np.sum(window))))
        )
        spectrum_db = 20.0 * np.log10(np.maximum(spectrum_amplitude, 1.0e-8))
        spectrum = np.sqrt(
            np.clip(1.0 + np.clip(spectrum_db, -100.0, -10.0) / 100.0, 0.0, 1.0)
        )
        frequencies = np.fft.rfftfreq(samples.size, 1.0 / max(1, sample_rate))
        nyquist = max(40.0, sample_rate * 0.5)
        edges = np.geomspace(20.0, nyquist, 4)
        raw_bands = []
        for index, (low, high) in enumerate(zip(edges[:-1], edges[1:])):
            values = spectrum[(frequencies >= low) & (frequencies < high)]
            magnitude = float(np.median(values)) if values.size else 0.0
            magnitude *= (10.0, 1.0, 1.0)[index]
            raw_bands.append(magnitude / (magnitude + 1.0))
        audible = spectrum[(frequencies >= 20.0) & (frequencies < nyquist)]
        overall = float(np.median(audible)) if audible.size else 0.0
        overall = overall / (overall + 1.0)
        raw_audio = (*raw_bands, overall)
        duration = samples.size / max(1, sample_rate)
        smoothing = 1.0 - math.exp(-duration / 2.0)
        now = time.monotonic()
        with self._audio_lock:
            target = self._audio[role]
            target["level"] = level
            target["peak"] = min(1.0, peak * 1.8)
            target["bands"] = tuple(
                previous + (value - previous) * smoothing
                for previous, value in zip(target["bands"], raw_audio)
            )
            # Continuous-time equivalent of ChatGPT's 60 Hz accumulator:
            # each band advances independently at about 20 * magnitude/sec.
            for index, value in enumerate(raw_audio):
                target["cumulative"][index] += value * duration * 20.0
            target["updated_at"] = now

    def run(self):
        self.running = True
        interval = 1.0 / self.fps
        while self.running:
            t0 = time.time()
            try:
                self._render_frame()
            except Exception as e:
                log.error("render error: %s", e)
            elapsed = time.time() - t0
            sleep_time = interval - elapsed
            if sleep_time > 0:
                time.sleep(sleep_time)

    def stop(self):
        self.running = False

    # ==================== Internal rendering ====================
    def _render_logo(self):
        logo_path = os.path.join(
            os.path.dirname(os.path.dirname(__file__)), "assets", "logo.png"
        )
        if os.path.exists(logo_path):
            img = Image.open(logo_path).convert("RGBA")
            img = img.resize((self.board.LCD_WIDTH, self.board.LCD_HEIGHT), Image.LANCZOS)
            data = image_to_rgb565(img, self.board.LCD_WIDTH, self.board.LCD_HEIGHT)
            self.board.set_backlight(100)
            self.board.draw_image(0, 0, self.board.LCD_WIDTH, self.board.LCD_HEIGHT, data)
            time.sleep(1)

    def _render_frame(self):
        photo_preview = self._active_photo_preview()
        if photo_preview and photo_preview["kind"] == "classic":
            self.board.draw_image(
                0,
                0,
                self.board.LCD_WIDTH,
                self.board.LCD_HEIGHT,
                photo_preview["frame"],
            )
            return
        snap = self.state.snapshot()
        if self._robot is not None:
            self._render_robot_frame(snap, photo_preview)
            return
        if self._watercolor is not None:
            self._render_watercolor_frame(snap, photo_preview)
            return
        W, H = self.board.LCD_WIDTH, self.board.LCD_HEIGHT
        header_h = 98  # status + emoji + margin

        # Header
        header = Image.new("RGBA", (W, header_h), (0, 0, 0, 255))
        hdr_draw = ImageDraw.Draw(header)
        self._draw_header(header, hdr_draw, snap, W)
        self.board.draw_image(0, 0, W, header_h, image_to_rgb565(header, W, header_h))

        # Text area
        text_h = H - header_h
        text_img = Image.new("RGBA", (W, text_h), (0, 0, 0, 255))
        self._draw_text_area(text_img, text_h, snap)
        self.board.draw_image(0, header_h, W, text_h, image_to_rgb565(text_img, W, text_h))

    def rotate_robot_view(self):
        if self._robot is not None:
            self._robot_rotate_requested.set()

    def _render_robot_frame(self, snap: dict, photo_preview: dict | None = None):
        if self._robot_rotate_requested.is_set():
            self._robot_rotate_requested.clear()
            self._robot.rotate_view()
        now = time.monotonic()
        activity = snap.get("activity", "idle")
        thinking = activity == "thinking"
        working = not thinking and (
            activity in ("connecting", "activating", "speaking") or bool(snap.get("terminal_text"))
        )
        if activity != "idle" or working or photo_preview:
            self._robot_idle_since = now
        frame = self._robot.render(
            now - self._robot_started_at, working,
            max(0.0, now - self._robot_idle_since), config.ROBOT_SLEEP_AFTER,
            self._select_watercolor_caption(snap, now),
            thinking=thinking,
            effects_allowed=(config.ROBOT_EVENTS_ENABLED and not photo_preview
                             and activity in ("idle", "speaking", "connecting", "activating")
                             and not snap.get("terminal_text")),
        )
        if photo_preview and photo_preview["kind"] == "robot":
            frame = self._composite_photo_preview(frame, photo_preview)
        frame = self._composite_watercolor_status_icons(frame, snap)
        frame = self._composite_caption_tool_tag(frame, snap)
        self.board.draw_image(0, 0, self.board.LCD_WIDTH, self.board.LCD_HEIGHT, frame)

    def _render_watercolor_frame(self, snap: dict, photo_preview: dict | None = None):
        now = time.monotonic()
        elapsed = min(0.10, now - self._watercolor_frame_at)
        self._watercolor_frame_at = now
        self._watercolor_phase += elapsed
        activity = snap.get("activity", "idle")
        role = "assistant" if activity == "speaking" else "user"
        with self._audio_lock:
            source = self._audio[role]
            assistant = self._audio["assistant"]
            age = max(0.0, now - source["updated_at"])
            decay = math.exp(-age * 5.0)
            level = source["level"] * decay
            peak = source["peak"] * decay
            bands = tuple(value * decay for value in source["bands"])
            # User audio expands the silhouette only. Assistant audio owns
            # the persistent travel of the internal watercolor field.
            cumulative = tuple(assistant["cumulative"])

        idle = 0.025 * (0.55 + 0.45 * math.sin(self._watercolor_phase * 0.85))
        if activity == "speaking":
            pigment_level = max(idle, level)
            pigment_bands = bands
            visual_scale = 1.0
        else:
            pigment_level = idle
            pigment_bands = (0.0, 0.0, 0.0, 0.0)
            visual_scale = (
                1.0 + min(0.13, level * 0.10 + peak * 0.035)
                if activity == "listening"
                else 1.0
            )

        caption = self._select_watercolor_caption(snap, now)
        frame = self._watercolor.rgb565(
            self._watercolor_phase,
            pigment_level,
            peak,
            pigment_bands,
            cumulative,
            visual_scale=visual_scale,
            caption_text=caption,
        )
        frame = self._composite_watercolor_status_icons(frame, snap)
        if photo_preview and photo_preview["kind"] == "watercolor":
            frame = self._composite_photo_preview(frame, photo_preview)
        frame = self._composite_caption_tool_tag(frame, snap)
        self.board.draw_image(
            0,
            0,
            self.board.LCD_WIDTH,
            self.board.LCD_HEIGHT,
            frame,
        )

    def _composite_photo_preview(self, frame: bytes, preview: dict) -> bytes:
        """Alpha-composite a prepared circular photo into an RGB565 frame."""
        width = self.board.LCD_WIDTH
        height = self.board.LCD_HEIGHT
        expected_size = width * height * 2
        if len(frame) != expected_size:
            raise ValueError(
                f"photo base frame has {len(frame)} bytes, expected {expected_size}"
            )
        x0, y0, x1, y1 = (
            preview["x0"],
            preview["y0"],
            preview["x1"],
            preview["y1"],
        )
        foreground = preview["rgb"]
        alpha = preview["alpha"]
        packed = np.frombuffer(frame, dtype=">u2").reshape(height, width)
        region = packed[y0:y1, x0:x1].astype(np.uint16)
        base = np.empty((*region.shape, 3), dtype=np.uint16)
        base[..., 0] = ((region >> 11) & 0x1F) * 255 // 31
        base[..., 1] = ((region >> 5) & 0x3F) * 255 // 63
        base[..., 2] = (region & 0x1F) * 255 // 31
        mixed = (base * (255 - alpha) + foreground * alpha + 127) // 255
        result = (
            ((mixed[..., 0] >> 3) << 11)
            | ((mixed[..., 1] >> 2) << 5)
            | (mixed[..., 2] >> 3)
        ).astype(">u2")
        output = bytearray(frame)
        row_bytes = (x1 - x0) * 2
        for row, pixels in enumerate(result):
            offset = ((y0 + row) * width + x0) * 2
            output[offset : offset + row_bytes] = pixels.tobytes()
        return bytes(output)

    def _composite_watercolor_status_icons(self, frame: bytes, snap: dict) -> bytes:
        """Alpha-composite the compact status group over native RGB565."""
        width = self.board.LCD_WIDTH
        height = self.board.LCD_HEIGHT
        overlay_height = min(height, _WATERCOLOR_STATUS_OVERLAY_HEIGHT)
        key = (
            width,
            overlay_height,
            snap.get("battery_level", -1),
            tuple(snap.get("battery_color", (128, 128, 128))),
            snap.get("wifi_signal_level", 0),
        )
        missing = object()
        cached = self._watercolor_status_overlay_cache.get(key, missing)
        if cached is missing:
            image = Image.new("RGBA", (width, overlay_height), (0, 0, 0, 0))
            self._draw_status_icons(ImageDraw.Draw(image), snap, width)
            overlay = np.asarray(image, dtype=np.uint8).copy()
            visible_y, visible_x = np.where(overlay[..., 3] > 0)
            if visible_x.size:
                x0 = int(visible_x.min())
                x1 = int(visible_x.max()) + 1
                y0 = int(visible_y.min())
                y1 = int(visible_y.max()) + 1
                crop = overlay[y0:y1, x0:x1]
                cached = (
                    x0,
                    y0,
                    x1,
                    y1,
                    crop[..., :3].astype(np.uint16),
                    crop[..., 3:4].astype(np.uint16),
                )
            else:
                cached = None
            if len(self._watercolor_status_overlay_cache) >= 12:
                self._watercolor_status_overlay_cache.clear()
            self._watercolor_status_overlay_cache[key] = cached

        if cached is None:
            return frame
        expected_size = width * height * 2
        if len(frame) != expected_size:
            raise ValueError(
                f"watercolor RGB565 frame has {len(frame)} bytes, expected {expected_size}"
            )

        x0, y0, x1, y1, foreground, alpha = cached
        packed = np.frombuffer(frame, dtype=">u2").reshape(height, width)
        region = packed[y0:y1, x0:x1].astype(np.uint16)
        base = np.empty((*region.shape, 3), dtype=np.uint16)
        base[..., 0] = ((region >> 11) & 0x1F) * 255 // 31
        base[..., 1] = ((region >> 5) & 0x3F) * 255 // 63
        base[..., 2] = (region & 0x1F) * 255 // 31
        mixed = (base * (255 - alpha) + foreground * alpha + 127) // 255
        result = (
            ((mixed[..., 0] >> 3) << 11)
            | ((mixed[..., 1] >> 2) << 5)
            | (mixed[..., 2] >> 3)
        ).astype(">u2")
        output = bytearray(frame)
        row_bytes = (x1 - x0) * 2
        for row, pixels in enumerate(result):
            offset = ((y0 + row) * width + x0) * 2
            output[offset : offset + row_bytes] = pixels.tobytes()
        return bytes(output)

    def _compact_caption_content(self, snap: dict):
        text = snap.get("text") or snap.get("status", "")
        terminal = snap.get("terminal_text") or ""
        key = (text, terminal)
        cached = getattr(self, "_compact_caption_cache", None)
        if cached is not None and cached[0] == key:
            return cached[1]
        matches = list(_TOOL_TAG_RE.finditer(text))
        caption = re.sub(r"\s+", " ", _TOOL_TAG_RE.sub("", text)).strip()
        label, count = "", 0
        for match in matches:
            name = match.group(1)
            count = count + 1 if name == label else 1
            label = name
        # Progress belongs to the separate tag region, never to caption paging.
        progress_tags = list(_TOOL_TAG_RE.finditer(terminal))
        if progress_tags:
            label, count = progress_tags[-1].group(1), 1
        elif terminal and not label:
            label, count = "工具执行中", 1
        result = (caption, label, count)
        self._compact_caption_cache = (key, result)
        return result

    def _composite_caption_tool_tag(self, frame: bytes, snap: dict) -> bytes:
        _, label, count = self._compact_caption_content(snap)
        if not label:
            return frame
        font = getattr(self, "_tool_tag_font", None) or getattr(self, "_status_font", None)
        if font is None:
            return frame
        width, height = self.board.LCD_WIDTH, self.board.LCD_HEIGHT
        renderer = self._watercolor or self._robot
        caption_top = renderer._captions.status_top
        tag_height = 28
        y0 = max(0, int(caption_top) - tag_height - 4)
        key = (label, count, width, y0, id(font))
        cached = getattr(self, "_compact_tag_cache", None)
        if cached is None or cached[0] != key:
            reserve = int(font.getlength(f"x{count}")) + 7 if count > 1 else 0
            clipped = self._clip_to_width(label, font, max(1, width - 44 - reserve))
            tag_width = min(width-24, int(font.getlength(clipped)) + reserve + 20)
            layer = Image.new("RGBA", (width, tag_height), (0, 0, 0, 0))
            self._draw_tool_tag(layer, clipped, count, font, (width-tag_width)//2, 0, tag_width, tag_height)
            rgba = np.asarray(layer, dtype=np.uint16)
            preview = {"x0": 0, "y0": y0, "x1": width, "y1": y0+tag_height,
                       "rgb": rgba[..., :3], "alpha": rgba[..., 3:]}
            self._compact_tag_cache = (key, preview)
        return self._composite_photo_preview(frame, self._compact_tag_cache[1])

    def _select_watercolor_caption(self, snap: dict, now: float) -> str:
        """Advance speaking captions page by page without skipping new text."""
        activity = snap.get("activity", "idle")
        caption, tool_label, _ = self._compact_caption_content(snap)
        if not caption and tool_label:
            caption = self._watercolor_caption_source
        # The classic UI uses this speaker emoji as a visual label. Emoji
        # glyphs are intentionally absent from the compact watercolor caption
        # font set, so remove only this known prefix instead of showing tofu.
        for speaker_prefix in ("🗣️", "🗣"):
            if caption.startswith(speaker_prefix):
                caption = caption[len(speaker_prefix):].lstrip()
                break
        continuing_caption = (activity != "listening" and bool(self._watercolor_caption_source)
                              and caption.startswith(self._watercolor_caption_source))
        if activity != "speaking" and not continuing_caption:
            self._watercolor_caption_source = ""
            self._watercolor_caption_page = 0
            self._watercolor_caption_started_at = now
            return caption

        if caption != self._watercolor_caption_source:
            appended = bool(self._watercolor_caption_source) and caption.startswith(
                self._watercolor_caption_source
            )
            self._watercolor_caption_source = caption
            if not appended:
                self._watercolor_caption_page = 0
                self._watercolor_caption_started_at = now

        renderer = self._watercolor or self._robot
        pages = renderer.caption_pages(caption)
        if not pages:
            return ""
        self._watercolor_caption_page = min(
            self._watercolor_caption_page, len(pages) - 1
        )
        current = pages[self._watercolor_caption_page]
        page_seconds = max(
            config.WATERCOLOR_CAPTION_PAGE_SECONDS,
            len(current) * 0.12,
        )
        if (
            self._watercolor_caption_page + 1 < len(pages)
            and now - self._watercolor_caption_started_at >= page_seconds
        ):
            self._watercolor_caption_page += 1
            self._watercolor_caption_started_at = now
            current = pages[self._watercolor_caption_page]
        return current

    def _draw_header(self, image: Image.Image, draw: ImageDraw.Draw, snap: dict, width: int):
        if not self._status_font:
            return

        # Status text (top-left)
        draw_mixed_text(
            image,
            snap["status"],
            self._status_font,
            (self.board.CornerHeight, _HEADER_TOP_Y + _TITLE_OFFSET_Y),
        )

        # Emoji is centered normally; command output temporarily shares this row.
        emoji = snap["emoji"]
        if self._emoji_font:
            bbox = self._emoji_font.getbbox(emoji)
            ew = bbox[2] - bbox[0]
            terminal_text = snap.get("terminal_text", "")
            emoji_x = (width - ew) // 2
            if terminal_text:
                emoji_x = self.board.CornerHeight
            draw_mixed_text(image, emoji, self._emoji_font, (emoji_x, 28 + _EMOJI_OFFSET_Y))
            if terminal_text:
                term_x = emoji_x + ew + _TERMINAL_MARGIN_X
                self._draw_terminal_output(
                    draw,
                    terminal_text,
                    term_x,
                    29 + _EMOJI_OFFSET_Y,
                    width - term_x - _TERMINAL_MARGIN_X,
                )

        # Battery icon (top-right)
        self._draw_status_icons(draw, snap, width)

    def _draw_terminal_output(
        self,
        draw: ImageDraw.Draw,
        text: str,
        x: int,
        y: int,
        max_width: int,
    ):
        if not self._terminal_font or max_width <= 4:
            return
        font = self._terminal_font
        lines = [line for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n") if line]
        lines = lines[-_TERMINAL_MAX_LINES:]
        line_h = max(8, font.getbbox("Ag")[3] - font.getbbox("Ag")[1] + 1)
        for index, line in enumerate(lines):
            clipped = self._clip_to_width(line, font, max_width)
            draw.text((x, y + index * line_h), clipped, font=font, fill=_TERMINAL_FG)

    def _clip_to_width(self, text: str, font: ImageFont.FreeTypeFont, max_width: int) -> str:
        if font.getlength(text) <= max_width:
            return text
        ellipsis = "..."
        available = max(0, max_width - int(font.getlength(ellipsis)))
        clipped = ""
        for char in text:
            if font.getlength(clipped + char) > available:
                break
            clipped += char
        return clipped + ellipsis

    def _draw_status_icons(self, draw: ImageDraw.Draw, snap: dict, width: int):
        cursor_x = width - 15
        icon_gap = 8

        battery_w = self._measure_battery_icon(snap["battery_level"])
        if battery_w > 0:
            cursor_x -= battery_w
            self._draw_battery(draw, snap, cursor_x, _HEADER_TOP_Y + _STATUS_ICON_GROUP_DOWN_PX)
            cursor_x -= icon_gap

        wifi_w = self._measure_wifi_icon(snap["wifi_signal_level"])
        if wifi_w > 0:
            cursor_x -= wifi_w
            self._draw_wifi(
                draw,
                snap["wifi_signal_level"],
                cursor_x,
                _HEADER_TOP_Y + _STATUS_ICON_GROUP_DOWN_PX - _WIFI_EXTRA_UP_PX,
            )

    def _measure_battery_icon(self, level: int) -> int:
        if level < 0:
            return 0
        bw = 26
        head_w = 2
        return bw + head_w

    def _draw_battery(self, draw: ImageDraw.Draw, snap: dict, x: int, y: int):
        level = snap["battery_level"]
        if level < 0:
            return
        color = snap["battery_color"]
        font = self._battery_font

        bw, bh = 26, 14
        corner = 3
        lw = 2
        head_w, head_h = 2, 5

        # Outline
        draw.rounded_rectangle([x, y, x + bw, y + bh], radius=corner,
                               outline="white", width=lw)
        # Fill
        if color != (0, 0, 0):
            draw.rectangle([x + lw, y + lw, x + bw - lw, y + bh - lw], fill=color)
        # Head
        draw.rectangle([x + bw, y + (bh - head_h) // 2,
                        x + bw + head_w, y + (bh + head_h) // 2], fill="white")
        # Level text
        if font:
            txt = str(level)
            tb = font.getbbox(txt)
            tw = tb[2] - tb[0]
            tx = x + (bw - tw) // 2
            asc, desc = font.getmetrics()
            ty = y + (bh - asc - desc) // 2
            fill = "black" if luminance(color) > 128 else "white"
            draw.text((tx, ty), txt, font=font, fill=fill)

    def _measure_wifi_icon(self, level: int) -> int:
        icon = self._get_wifi_icon(level)
        if not icon:
            return 0
        return max(1, int(round(icon.width / _NETWORK_ICON_CENTER_SCALE)))

    def _draw_wifi(self, draw: ImageDraw.Draw, level: int, x: int, y: int):
        icon = self._get_wifi_icon(level)
        if not icon:
            return

        base_w = self._measure_wifi_icon(level)
        paste_x = x + (base_w - icon.width) // 2
        paste_y = y + (_STATUS_ICON_HEIGHT - icon.height) // 2
        draw._image.paste(icon, (paste_x, paste_y), icon)

    def _get_wifi_icon(self, level: int) -> Image.Image | None:
        try:
            lvl = int(level)
        except (TypeError, ValueError):
            return None
        if lvl < 1 or lvl > 3:
            return None

        icon_name = _WIFI_LEVEL_ICONS[lvl]
        cache_key = (icon_name, _STATUS_ICON_HEIGHT, _NETWORK_ICON_CENTER_SCALE)
        if cache_key in self._wifi_scaled_icon_cache:
            return self._wifi_scaled_icon_cache[cache_key]

        if icon_name in self._wifi_source_icon_cache:
            src = self._wifi_source_icon_cache[icon_name]
        else:
            icon_path = os.path.join(_ASSETS_DIR, icon_name)
            src = None
            if os.path.exists(icon_path):
                src = Image.open(icon_path).convert("RGBA")
            self._wifi_source_icon_cache[icon_name] = src
        if not src:
            self._wifi_scaled_icon_cache[cache_key] = None
            return None

        src_w, src_h = src.size
        if src_h <= 0:
            self._wifi_scaled_icon_cache[cache_key] = None
            return None

        scaled_h = max(1, int(round(_STATUS_ICON_HEIGHT * _NETWORK_ICON_CENTER_SCALE)))
        scaled_w = max(1, int(round(src_w * scaled_h / src_h)))
        resized = src.resize((scaled_w, scaled_h), Image.LANCZOS)
        self._wifi_scaled_icon_cache[cache_key] = resized
        return resized

    def _draw_text_area(self, image: Image.Image, area_h: int, snap: dict):
        text = snap["text"]
        if not text or not self._text_font:
            return

        font = self._text_font
        lh = self._line_height
        W = self.board.LCD_WIDTH
        lines = self._build_text_lines(text, font, W - 20)
        content_h = sum(self._line_item_height(line, lh) for line in lines) + lh
        max_scroll = max(0, content_h - area_h)

        scroll_top = snap["scroll_top"]
        speed = snap["scroll_speed"]

        # Render visible lines
        y = 0
        line_top = 0
        for line in lines:
            item_h = self._line_item_height(line, lh)
            line_bot = line_top + item_h
            if line_bot >= scroll_top and line_top - scroll_top <= area_h:
                y = int(line_top - scroll_top)
                if isinstance(line, dict) and line.get("type") == "tool_tag":
                    self._draw_tool_tag(
                        image,
                        line["label"],
                        int(line.get("count", 1)),
                        font,
                        10,
                        y,
                        W - 20,
                        item_h,
                    )
                else:
                    draw_mixed_text(image, str(line), font, (10, y))
            line_top = line_bot

        # Advance scroll
        if speed > 0 and scroll_top < max_scroll:
            new_top = min(scroll_top + speed, max_scroll)
            with self.state.lock:
                self.state.scroll_top = new_top

    def _build_text_lines(self, text: str, font: ImageFont.FreeTypeFont, max_width: int) -> list:
        lines = []
        pending_tool_name = ""
        pending_tool_count = 0

        def flush_tool_tag():
            nonlocal pending_tool_name, pending_tool_count
            if not pending_tool_name or pending_tool_count <= 0:
                return
            lines.append({"type": "tool_tag", "label": pending_tool_name, "count": pending_tool_count})
            pending_tool_name = ""
            pending_tool_count = 0

        def append_tool_tag(name: str):
            nonlocal pending_tool_name, pending_tool_count
            if pending_tool_name and pending_tool_name != name:
                flush_tool_tag()
            pending_tool_name = name
            pending_tool_count += 1

        def append_text(value: str):
            parts = value.replace("\r\n", "\n").replace("\r", "\n").split("\n")
            for i, raw_line in enumerate(parts):
                if raw_line:
                    lines.extend(wrap_text(raw_line, font, max_width))
                elif lines and 0 < i < len(parts) - 1:
                    lines.append("")

        def visible_tail_after_marker(value: str) -> str:
            return value.lstrip(" \t:-—,，.。…")

        for raw_line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
            matches = list(_TOOL_TAG_RE.finditer(raw_line))
            if not matches:
                flush_tool_tag()
                append_text(raw_line)
                continue

            before = raw_line[:matches[0].start()]
            if before.strip():
                flush_tool_tag()
                append_text(before)

            cursor = matches[0].start()
            for match in matches:
                between = raw_line[cursor:match.start()]
                visible_between = visible_tail_after_marker(between)
                if visible_between.strip():
                    flush_tool_tag()
                    append_text(visible_between)
                append_tool_tag(match.group(1))
                cursor = match.end()

            tail = visible_tail_after_marker(raw_line[cursor:])
            if tail.strip():
                flush_tool_tag()
                append_text(tail)

        flush_tool_tag()
        return lines

    def _line_item_height(self, line, line_height: int) -> int:
        if isinstance(line, dict) and line.get("type") == "tool_tag":
            return line_height + _TOOL_TAG_MARGIN_Y * 2
        return line_height

    def _draw_tool_tag(
        self,
        image: Image.Image,
        label: str,
        count: int,
        font: ImageFont.FreeTypeFont,
        x: int,
        y: int,
        max_width: int,
        line_height: int,
    ):
        draw = ImageDraw.Draw(image)
        tag_font = self._tool_tag_font or font
        bbox = tag_font.getbbox(label)
        text_w = bbox[2] - bbox[0]
        text_h = bbox[3] - bbox[1]
        count_text = f"x{count}" if count > 1 else ""
        count_bbox = tag_font.getbbox(count_text) if count_text else (0, 0, 0, 0)
        count_w = count_bbox[2] - count_bbox[0]
        count_h = count_bbox[3] - count_bbox[1]
        count_gap = 7 if count_text else 0
        pad_x = 10
        tag_w = min(max_width, text_w + count_gap + count_w + pad_x * 2)
        inner_h = max(1, line_height - _TOOL_TAG_MARGIN_Y * 2)
        tag_h = min(max(12, inner_h - 2), 22)
        tag_y = y + _TOOL_TAG_MARGIN_Y + max(0, (inner_h - tag_h) // 2)
        draw.rounded_rectangle(
            [x, tag_y, x + tag_w, tag_y + tag_h],
            radius=6,
            fill=_TOOL_TAG_BG,
        )
        content_w = text_w + count_gap + count_w
        text_x = x + (tag_w - content_w) // 2
        text_y = tag_y + (tag_h - text_h) // 2 - bbox[1]
        draw.text((text_x, text_y), label, font=tag_font, fill=_TOOL_TAG_FG)
        if count_text:
            count_x = text_x + text_w + count_gap
            draw.text((count_x, text_y), count_text, font=tag_font, fill=_TOOL_TAG_COUNT_FG)
