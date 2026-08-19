"""Pack DeckLink frame buffers to FFmpeg-expected raw sizes."""

from __future__ import annotations

from app.decklink.constants import bmdFormat10BitYUV, bmdFormat8BitYUV
from app.decklink.input_device import CapturedFrame


class UnsupportedFramePixelFormat(ValueError):
    """The captured DeckLink buffer cannot be fed to the configured encoder."""


def ffmpeg_v210_row_bytes(width: int) -> int:
    """FFmpeg raw v210 stride: (((w + 47) / 48) * 128)."""
    return ((width + 47) // 48) * 128


def ffmpeg_uyvy_row_bytes(width: int) -> int:
    return width * 2


def pack_frame_for_ffmpeg(frame: CapturedFrame, pix_fmt: str) -> bytes:
    """Return tightly sized frame bytes matching FFmpeg rawvideo expectations."""
    if not frame.video_bytes:
        return b""

    if pix_fmt == "v210":
        expected_pixel_format = bmdFormat10BitYUV
        dst_stride = ffmpeg_v210_row_bytes(frame.width)
    elif pix_fmt == "uyvy422":
        expected_pixel_format = bmdFormat8BitYUV
        dst_stride = ffmpeg_uyvy_row_bytes(frame.width)
    else:
        raise UnsupportedFramePixelFormat(
            f"Unsupported FFmpeg raw pixel format {pix_fmt!r}"
        )

    if frame.pixel_format != expected_pixel_format:
        raise UnsupportedFramePixelFormat(
            "DeckLink frame pixel format "
            f"0x{frame.pixel_format:08x} does not match encoder {pix_fmt!r}"
        )
    if frame.width <= 0 or frame.height <= 0:
        raise ValueError(f"Invalid frame dimensions {frame.width}x{frame.height}")

    expected = dst_stride * frame.height
    src_stride = frame.row_bytes
    if src_stride < dst_stride:
        raise ValueError(
            f"DeckLink row stride {src_stride} is smaller than required {dst_stride}"
        )
    source_size = src_stride * frame.height
    if len(frame.video_bytes) < source_size:
        raise ValueError(
            f"DeckLink frame buffer has {len(frame.video_bytes)} bytes; "
            f"expected at least {source_size}"
        )
    if src_stride == dst_stride and len(frame.video_bytes) >= expected:
        return frame.video_bytes[:expected]

    out = bytearray(expected)
    for y in range(frame.height):
        src = y * src_stride
        dst = y * dst_stride
        out[dst : dst + dst_stride] = frame.video_bytes[src : src + dst_stride]
    return bytes(out)
