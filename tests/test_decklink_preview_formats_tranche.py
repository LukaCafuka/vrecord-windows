from __future__ import annotations

import unittest
from unittest.mock import patch

from app.decklink.constants import (
    bmdFormat8BitARGB,
    bmdFormat8BitBGRA,
)
from app.decklink.input_device import CapturedFrame
from app.decklink.preview import frame_to_qimage, presentation_dimensions


def _frame(pixel_format: int, data: bytes, *, width: int = 2, height: int = 1) -> CapturedFrame:
    return CapturedFrame(
        width=width,
        height=height,
        row_bytes=width * 4,
        pixel_format=pixel_format,
        video_bytes=data,
        audio_bytes=b"",
        audio_sample_frame_count=0,
        has_signal=True,
    )


class DeckLinkPreviewFormatTests(unittest.TestCase):
    def test_bgra_is_converted_as_bgra_not_uyvy(self) -> None:
        frame = _frame(
            bmdFormat8BitBGRA,
            bytes((0, 0, 255, 255, 0, 255, 0, 255)),
        )
        original = frame.video_bytes
        with patch(
            "app.decklink.preview.downsample_uyvy",
            side_effect=AssertionError("BGRA must never enter the UYVY decoder"),
        ):
            image = frame_to_qimage(frame, max_width=16)

        self.assertIsNotNone(image)
        assert image is not None
        self.assertEqual((image.width(), image.height()), (2, 1))
        self.assertEqual(image.pixelColor(0, 0).getRgb()[:3], (255, 0, 0))
        self.assertEqual(image.pixelColor(1, 0).getRgb()[:3], (0, 255, 0))
        self.assertEqual(frame.video_bytes, original)

    def test_argb_is_converted_as_argb_not_uyvy(self) -> None:
        frame = _frame(
            bmdFormat8BitARGB,
            bytes((255, 0, 0, 255, 255, 255, 255, 255)),
        )
        with patch(
            "app.decklink.preview.downsample_uyvy",
            side_effect=AssertionError("ARGB must never enter the UYVY decoder"),
        ):
            image = frame_to_qimage(frame, max_width=16)

        self.assertIsNotNone(image)
        assert image is not None
        self.assertEqual(image.pixelColor(0, 0).getRgb()[:3], (0, 0, 255))
        self.assertEqual(image.pixelColor(1, 0).getRgb()[:3], (255, 255, 255))

    def test_unknown_pixel_format_is_skipped(self) -> None:
        frame = _frame(0x12345678, bytes(8))
        self.assertIsNone(frame_to_qimage(frame, max_width=16))

    def test_selected_aspect_changes_only_preview_dimensions(self) -> None:
        frame = _frame(
            bmdFormat8BitBGRA,
            bytes((0, 0, 255, 255)) * (720 * 576),
            width=720,
            height=576,
        )
        original = frame.video_bytes
        image_43 = frame_to_qimage(frame, max_width=360, presentation_aspect="4/3")
        image_169 = frame_to_qimage(frame, max_width=360, presentation_aspect="16/9")

        self.assertIsNotNone(image_43)
        self.assertIsNotNone(image_169)
        assert image_43 is not None and image_169 is not None
        self.assertEqual(image_43.width() * 3, image_43.height() * 4)
        self.assertEqual(image_169.width() * 9, image_169.height() * 16)
        self.assertEqual(frame.video_bytes, original)

    def test_presentation_dimensions_keep_unknown_aspect_native(self) -> None:
        self.assertEqual(presentation_dimensions(360, 288, "4/3"), (384, 288))
        self.assertEqual(presentation_dimensions(360, 288, "16/9"), (512, 288))
        self.assertEqual(presentation_dimensions(360, 288, None), (360, 288))


if __name__ == "__main__":
    unittest.main()
