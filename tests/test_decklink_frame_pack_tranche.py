from __future__ import annotations

import unittest

from app.decklink.constants import (
    bmdFormat10BitYUV,
    bmdFormat8BitBGRA,
    bmdFormat8BitYUV,
)
from app.decklink.input_device import CapturedFrame
from app.ffmpeg.frame_pack import (
    UnsupportedFramePixelFormat,
    ffmpeg_v210_row_bytes,
    pack_frame_for_ffmpeg,
)


def _frame(pixel_format: int, data: bytes, width: int, height: int, row_bytes: int) -> CapturedFrame:
    return CapturedFrame(
        width=width,
        height=height,
        row_bytes=row_bytes,
        pixel_format=pixel_format,
        video_bytes=data,
        audio_bytes=b"",
        audio_sample_frame_count=0,
        has_signal=True,
    )


class DeckLinkFramePackTests(unittest.TestCase):
    def test_padded_uyvy_rows_are_tightly_packed(self) -> None:
        frame = _frame(
            bmdFormat8BitYUV,
            b"abcdXXefghYY",
            width=2,
            height=2,
            row_bytes=6,
        )
        self.assertEqual(pack_frame_for_ffmpeg(frame, "uyvy422"), b"abcdefgh")

    def test_v210_requires_v210_decklink_frames(self) -> None:
        stride = ffmpeg_v210_row_bytes(48)
        frame = _frame(bmdFormat10BitYUV, bytes(stride), 48, 1, stride)
        self.assertEqual(len(pack_frame_for_ffmpeg(frame, "v210")), stride)

        wrong = _frame(bmdFormat8BitYUV, bytes(stride), 48, 1, stride)
        with self.assertRaises(UnsupportedFramePixelFormat):
            pack_frame_for_ffmpeg(wrong, "v210")

    def test_rgb_and_unknown_encoder_formats_are_rejected(self) -> None:
        rgb = _frame(bmdFormat8BitBGRA, bytes(8), 2, 1, 8)
        with self.assertRaises(UnsupportedFramePixelFormat):
            pack_frame_for_ffmpeg(rgb, "uyvy422")
        with self.assertRaises(UnsupportedFramePixelFormat):
            pack_frame_for_ffmpeg(rgb, "bgra")

    def test_short_source_buffer_is_rejected_instead_of_zero_filled(self) -> None:
        frame = _frame(bmdFormat8BitYUV, b"abc", 2, 1, 4)
        with self.assertRaises(ValueError):
            pack_frame_for_ffmpeg(frame, "uyvy422")


if __name__ == "__main__":
    unittest.main()
