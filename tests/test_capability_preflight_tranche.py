from __future__ import annotations

import subprocess
import unittest
from unittest.mock import patch

from app.ffmpeg.capabilities import (
    FFmpegCapabilities,
    clear_ffmpeg_capability_cache,
    parse_ffmpeg_devices,
    parse_ffmpeg_encoders,
    parse_ffmpeg_muxers,
    preflight_encode_combination,
    validate_encode_combination,
)


class CapabilityParsingTests(unittest.TestCase):
    def test_parsers_accept_real_ffmpeg_listing_shapes(self):
        encoders = parse_ffmpeg_encoders(
            " ------\n"
            " V.S..D ffv1 FFmpeg video codec #1\n"
            " A....D pcm_s24le PCM signed 24-bit little-endian\n"
        )
        muxers = parse_ffmpeg_muxers(
            " --\n E  matroska Matroska\n DE mov,mp4 QuickTime / MOV\n"
        )
        devices = parse_ffmpeg_devices(
            " --\n DE decklink Blackmagic DeckLink output\n D  dshow DirectShow capture\n"
        )
        self.assertEqual(encoders, {"ffv1", "pcm_s24le"})
        self.assertEqual(muxers, {"matroska", "mov", "mp4"})
        self.assertEqual(devices, {"decklink", "dshow"})

    def test_missing_required_encoder_fails_before_synthetic_run(self):
        capabilities = FFmpegCapabilities(
            "ffmpeg-ma",
            encoders=frozenset({"aac"}),
            muxers=frozenset({"matroska"}),
            devices=frozenset({"decklink"}),
        )
        result = validate_encode_combination(
            capabilities,
            container="Matroska",
            video_codec="h264",
            audio_codec="AAC",
            bit_depth="8 bit",
        )
        self.assertFalse(result.ok)
        self.assertIn("libx264", result.message)

    def test_upstream_incompatible_combinations_are_rejected(self):
        capabilities = FFmpegCapabilities(
            "ffmpeg",
            encoders=frozenset({"ffv1", "pcm_s24le", "flac"}),
            muxers=frozenset({"mxf", "mp4", "mov"}),
            devices=frozenset(),
        )
        for container in ("MXF", "MP4"):
            with self.subTest(container=container):
                result = validate_encode_combination(
                    capabilities,
                    container=container,
                    video_codec="FFV1 version 3",
                    audio_codec="24-bit PCM",
                    bit_depth="8 bit",
                )
                self.assertFalse(result.ok)
                self.assertIn("Upstream vrecord", result.message)

        flac_mov = validate_encode_combination(
            capabilities,
            container="QuickTime",
            video_codec="FFV1 version 3",
            audio_codec="24-bit FLAC",
            bit_depth="8 bit",
        )
        self.assertFalse(flac_mov.ok)
        self.assertIn("FLAC in QuickTime", flac_mov.message)


class SyntheticPreflightTests(unittest.TestCase):
    def setUp(self):
        clear_ffmpeg_capability_cache()

    def tearDown(self):
        clear_ffmpeg_capability_cache()

    def test_successful_exact_preflight_is_cached(self):
        capabilities = FFmpegCapabilities(
            "fake-ffmpeg",
            encoders=frozenset({"ffv1", "pcm_s24le"}),
            muxers=frozenset({"matroska"}),
            devices=frozenset(),
        )
        completed = subprocess.CompletedProcess([], 0, "", "")
        with patch(
            "app.ffmpeg.capabilities.probe_ffmpeg_capabilities",
            return_value=capabilities,
        ), patch(
            "app.ffmpeg.capabilities.subprocess.run", return_value=completed
        ) as run:
            first = preflight_encode_combination(
                "fake-ffmpeg",
                container="Matroska",
                video_codec="FFV1 version 3",
                audio_codec="24-bit PCM",
            )
            second = preflight_encode_combination(
                "fake-ffmpeg",
                container="Matroska",
                video_codec="FFV1 version 3",
                audio_codec="24-bit PCM",
            )
        self.assertTrue(first.ok)
        self.assertEqual(first, second)
        run.assert_called_once()

    def test_selected_audio_mapping_is_exercised_and_part_of_cache_key(self):
        capabilities = FFmpegCapabilities(
            "fake-ffmpeg",
            encoders=frozenset({"ffv1", "pcm_s24le"}),
            muxers=frozenset({"matroska"}),
            devices=frozenset(),
        )
        completed = subprocess.CompletedProcess([], 0, "", "")
        dual_stereo = "2 Stereo Tracks (Channels 1 & 2 + 3 & 4)"
        channel_two_mono = "Channel 2 -> Single Track Mono"
        with patch(
            "app.ffmpeg.capabilities.probe_ffmpeg_capabilities",
            return_value=capabilities,
        ), patch(
            "app.ffmpeg.capabilities.subprocess.run", return_value=completed
        ) as run:
            dual_result = preflight_encode_combination(
                "fake-ffmpeg",
                container="Matroska",
                video_codec="FFV1 version 3",
                audio_codec="24-bit PCM",
                audio_mapping=dual_stereo,
            )
            mono_result = preflight_encode_combination(
                "fake-ffmpeg",
                container="Matroska",
                video_codec="FFV1 version 3",
                audio_codec="24-bit PCM",
                audio_mapping=channel_two_mono,
            )

        self.assertTrue(dual_result.ok)
        self.assertTrue(mono_result.ok)
        self.assertEqual(run.call_count, 2)
        self.assertIn("[stereo2]", dual_result.command)
        self.assertTrue(
            any("pan=mono|c0=c1[mono1]" in arg for arg in mono_result.command)
        )


if __name__ == "__main__":
    unittest.main()
