"""Convert DeckLink frames to QImage for preview (off GUI thread)."""

from __future__ import annotations

import logging
import threading
from typing import Callable

from PySide6.QtCore import Qt
from PySide6.QtGui import QImage

from app.decklink.constants import (
    bmdFormat10BitYUV,
    bmdFormat8BitARGB,
    bmdFormat8BitBGRA,
    bmdFormat8BitYUV,
)
from app.decklink.input_device import CapturedFrame

logger = logging.getLogger(__name__)

PreviewResultCallback = Callable[[QImage | None, bool], None]

_PRESENTATION_ASPECTS: dict[str, tuple[int, int]] = {
    "4/3": (4, 3),
    "16/9": (16, 9),
}


def presentation_dimensions(
    source_width: int, source_height: int, aspect_ratio: str | None
) -> tuple[int, int]:
    """Return display dimensions for square-pixel Qt presentation.

    DeckLink SD frames remain 720x486/576 in capture and encoding.  Qt images
    have no sample-aspect-ratio metadata, so preview presentation corrects the
    selected 4:3 or 16:9 display aspect by changing only the returned QImage's
    display dimensions.
    """

    if source_width <= 0 or source_height <= 0:
        return source_width, source_height
    ratio = _PRESENTATION_ASPECTS.get(aspect_ratio or "")
    if ratio is None:
        return source_width, source_height
    numerator, denominator = ratio
    return max(1, round(source_height * numerator / denominator)), source_height


def apply_presentation_aspect(
    image: QImage, aspect_ratio: str | None
) -> QImage:
    """Return a display-only image with the selected aspect ratio."""

    width, height = presentation_dimensions(image.width(), image.height(), aspect_ratio)
    if width == image.width() and height == image.height():
        return image
    return image.scaled(
        width,
        height,
        Qt.AspectRatioMode.IgnoreAspectRatio,
        Qt.TransformationMode.FastTransformation,
    )


def uyvy_to_rgb24(frame: bytes, width: int, height: int, row_bytes: int) -> bytes:
    """Convert UYVY (4:2:2) to packed RGB24 (inlined for preview speed)."""
    out = bytearray(width * height * 3)
    oi = 0
    mv = memoryview(frame)
    for y in range(height):
        base = y * row_bytes
        x = 0
        while x < width - 1:
            i = base + x * 2
            if i + 3 >= len(mv):
                break
            u = mv[i]
            y0 = mv[i + 1]
            v = mv[i + 2]
            y1 = mv[i + 3]
            d = u - 128
            e = v - 128
            for luma in (y0, y1):
                c = luma - 16
                r = (298 * c + 409 * e + 128) >> 8
                g = (298 * c - 100 * d - 208 * e + 128) >> 8
                b = (298 * c + 516 * d + 128) >> 8
                out[oi] = 0 if r < 0 else 255 if r > 255 else r
                out[oi + 1] = 0 if g < 0 else 255 if g > 255 else g
                out[oi + 2] = 0 if b < 0 else 255 if b > 255 else b
                oi += 3
            x += 2
    return bytes(out)


def _read_u32_le(src: memoryview, si: int) -> int:
    return src[si] | (src[si + 1] << 8) | (src[si + 2] << 16) | (src[si + 3] << 24)


def _v210_group_uyvy6(src: memoryview, si: int) -> tuple[int, ...]:
    """Decode one 16-byte v210 group into 12 UYVY bytes (6 pixels) as ints."""
    w0 = _read_u32_le(src, si)
    w1 = _read_u32_le(src, si + 4)
    w2 = _read_u32_le(src, si + 8)
    w3 = _read_u32_le(src, si + 12)
    u0 = (w0 & 0x3FF) >> 2
    y0 = ((w0 >> 10) & 0x3FF) >> 2
    v0 = ((w0 >> 20) & 0x3FF) >> 2
    y1 = (w1 & 0x3FF) >> 2
    u1 = ((w1 >> 10) & 0x3FF) >> 2
    y2 = ((w1 >> 20) & 0x3FF) >> 2
    v1 = (w2 & 0x3FF) >> 2
    y3 = ((w2 >> 10) & 0x3FF) >> 2
    u2 = ((w2 >> 20) & 0x3FF) >> 2
    y4 = (w3 & 0x3FF) >> 2
    v2 = ((w3 >> 10) & 0x3FF) >> 2
    y5 = ((w3 >> 20) & 0x3FF) >> 2
    return (u0, y0, v0, y1, u1, y2, v1, y3, u2, y4, v2, y5)


def v210_to_uyvy_downsampled(
    frame: bytes, width: int, height: int, row_bytes: int, max_width: int
) -> tuple[bytes, int, int]:
    """Sample v210 → downsampled UYVY without leaving a green zero strip.

    Unpacks only the macropixel groups needed for the preview grid (not every
    source pixel), then fills the full preview width.
    """
    # Pure-Python v210+RGB is expensive; prefer ~180px-wide preview.
    step = 2
    if width > max_width:
        step = max(4, (width // max_width) & ~1)
    new_w = max(2, (width // step) & ~1)
    new_h = max(1, height // step)
    out = bytearray(new_w * new_h * 2)
    mv = memoryview(frame)

    for dy in range(new_h):
        src_y = dy * step
        if src_y >= height:
            break
        row = mv[src_y * row_bytes : (src_y + 1) * row_bytes]
        last_gi = -1
        group: tuple[int, ...] = ()
        dst = dy * new_w * 2
        for x in range(0, new_w, 2):
            sx = x * step
            if sx + 1 >= width:
                break
            gi = sx // 6
            if gi != last_gi:
                si = gi * 16
                if si + 15 >= len(row):
                    break
                group = _v210_group_uyvy6(row, si)
                last_gi = gi
            o = (sx % 6) & ~1
            oi = o * 2
            di = dst + x * 2
            out[di] = group[oi]
            out[di + 1] = group[oi + 1]
            out[di + 2] = group[oi + 2]
            out[di + 3] = group[oi + 3]
    return bytes(out), new_w, new_h


def downsample_uyvy(
    uyvy: bytes, width: int, height: int, row_bytes: int, max_width: int
) -> tuple[bytes, int, int]:
    step = 2
    if width > max_width:
        step = max(2, (width // max_width) & ~1)
    if step <= 1:
        # Still strip padding for RGB convert
        if row_bytes == width * 2:
            return uyvy, width, height
        packed = bytearray(width * height * 2)
        for y in range(height):
            src = y * row_bytes
            dst = y * width * 2
            packed[dst : dst + width * 2] = uyvy[src : src + width * 2]
        return bytes(packed), width, height

    new_w = (width // step) & ~1
    new_h = max(1, height // step)
    scaled = bytearray(new_w * new_h * 2)
    for y in range(new_h):
        src_y = y * step
        for x in range(0, new_w, 2):
            sx = x * step
            si = src_y * row_bytes + sx * 2
            di = y * new_w * 2 + x * 2
            if si + 4 <= len(uyvy) and di + 4 <= len(scaled):
                scaled[di : di + 4] = uyvy[si : si + 4]
    return bytes(scaled), new_w, new_h


def rgb32_to_rgb24_downsampled(
    frame: bytes,
    width: int,
    height: int,
    row_bytes: int,
    max_width: int,
    *,
    pixel_format: int,
) -> tuple[bytes, int, int]:
    """Convert DeckLink ARGB/BGRA to a packed, optionally sampled RGB preview."""

    if pixel_format == bmdFormat8BitBGRA:
        red_index, green_index, blue_index = 2, 1, 0
    elif pixel_format == bmdFormat8BitARGB:
        red_index, green_index, blue_index = 1, 2, 3
    else:
        raise ValueError(f"Unsupported 32-bit RGB pixel format: 0x{pixel_format:08x}")

    if max_width <= 0:
        raise ValueError("max_width must be positive")
    step = max(1, (width + max_width - 1) // max_width)
    new_w = max(1, (width + step - 1) // step)
    new_h = max(1, (height + step - 1) // step)
    src = memoryview(frame)
    out = bytearray(new_w * new_h * 3)
    oi = 0
    for dy in range(new_h):
        sy = min(dy * step, height - 1)
        row_start = sy * row_bytes
        for dx in range(new_w):
            sx = min(dx * step, width - 1)
            si = row_start + sx * 4
            if si + 3 >= len(src):
                oi += 3
                continue
            out[oi] = src[si + red_index]
            out[oi + 1] = src[si + green_index]
            out[oi + 2] = src[si + blue_index]
            oi += 3
    return bytes(out), new_w, new_h


def frame_to_qimage(
    frame: CapturedFrame,
    max_width: int = 640,
    presentation_aspect: str | None = None,
) -> QImage | None:
    """Fast preview conversion; always downsamples before RGB."""
    if not frame.video_bytes or frame.width <= 0 or frame.height <= 0:
        return None

    if frame.pixel_format == bmdFormat10BitYUV:
        uyvy, w, h = v210_to_uyvy_downsampled(
            frame.video_bytes,
            frame.width,
            frame.height,
            frame.row_bytes,
            max_width,
        )
        row = w * 2
        rgb = uyvy_to_rgb24(uyvy, w, h, row)
    elif frame.pixel_format == bmdFormat8BitYUV:
        uyvy, w, h = downsample_uyvy(
            frame.video_bytes,
            frame.width,
            frame.height,
            frame.row_bytes,
            max_width,
        )
        row = w * 2
        rgb = uyvy_to_rgb24(uyvy, w, h, row)
    elif frame.pixel_format in (bmdFormat8BitBGRA, bmdFormat8BitARGB):
        rgb, w, h = rgb32_to_rgb24_downsampled(
            frame.video_bytes,
            frame.width,
            frame.height,
            frame.row_bytes,
            max_width,
            pixel_format=frame.pixel_format,
        )
    else:
        logger.warning(
            "Unsupported DeckLink preview pixel format 0x%08x; frame skipped",
            frame.pixel_format,
        )
        return None

    image = QImage(rgb, w, h, w * 3, QImage.Format.Format_RGB888)
    return apply_presentation_aspect(image.copy(), presentation_aspect)


class PreviewWorker:
    """Latest-frame preview converter running off the GUI thread."""

    def __init__(
        self,
        on_result: PreviewResultCallback,
        max_width: int = 640,
        presentation_aspect: str | None = None,
    ) -> None:
        self._on_result = on_result
        self._max_width = max_width
        self._presentation_aspect = presentation_aspect
        self._lock = threading.Lock()
        self._pending: CapturedFrame | None = None
        self._busy = False
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread = threading.Thread(
            target=self._run, name="preview-worker", daemon=True
        )
        self._thread.start()

    def submit(self, frame: CapturedFrame) -> None:
        with self._lock:
            self._pending = frame
        self._wake.set()

    def set_presentation_aspect(self, aspect_ratio: str | None) -> None:
        """Set 4:3/16:9 preview presentation for subsequently converted frames."""

        if aspect_ratio is not None and aspect_ratio not in _PRESENTATION_ASPECTS:
            raise ValueError(f"Unsupported presentation aspect ratio: {aspect_ratio}")
        with self._lock:
            self._presentation_aspect = aspect_ratio

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        self._thread.join(timeout=2)

    def _run(self) -> None:
        while not self._stop.is_set():
            self._wake.wait(timeout=0.5)
            self._wake.clear()
            if self._stop.is_set():
                break
            with self._lock:
                frame = self._pending
                self._pending = None
                presentation_aspect = self._presentation_aspect
                if frame is None or self._busy:
                    continue
                self._busy = True
            try:
                if not frame.has_signal:
                    self._on_result(None, False)
                else:
                    image = frame_to_qimage(
                        frame,
                        max_width=self._max_width,
                        presentation_aspect=presentation_aspect,
                    )
                    self._on_result(image, True)
            except Exception as exc:
                logger.debug("preview convert failed: %s", exc)
            finally:
                with self._lock:
                    self._busy = False
                    # If a newer frame arrived while busy, wake again
                    if self._pending is not None:
                        self._wake.set()
