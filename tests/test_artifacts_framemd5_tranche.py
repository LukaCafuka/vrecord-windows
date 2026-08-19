from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from app.ffmpeg.artifacts import (
    OutputCollisionError,
    build_output_artifacts,
    ensure_outputs_available,
    prepare_capture,
)
from app.ffmpeg.framemd5 import parse_framemd5


class ArtifactPlanningTests(unittest.TestCase):
    def test_artifact_names_and_prepared_plan_share_sidecar(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            prepared = prepare_capture(
                output_dir=root / "delivery",
                log_dir=root / "logs",
                identifier="cassette",
                prefix="",
                container="Matroska",
                video_codec="FFV1 version 3",
                audio_codec="24-bit PCM",
                bit_depth="8 bit",
                display_mode="PAL",
                audio_mapping="1 Stereo Track (From Channels 1 & 2)",
                aspect_ratio="4/3",
                duration_seconds=0,
                frame_md5=True,
            )
        artifacts = prepared.artifacts
        self.assertEqual(artifacts.final_path.name, "cassette_ffv1.mkv")
        self.assertEqual(artifacts.input_log.name, "cassette_ffv1_vrecord_input.log")
        self.assertEqual(artifacts.options_log.name, "cassette_ffv1_capture_options.log")
        self.assertEqual(artifacts.frame_md5.name, "cassette_ffv1.framemd5")
        self.assertEqual(artifacts.audio_pcm.name, "cassette_ffv1.capture.pcm")
        self.assertEqual(prepared.plan.frame_md5_path, artifacts.frame_md5)

    def test_any_existing_artifact_refuses_capture(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            artifacts = build_output_artifacts(root / "capture.mkv")
            artifacts.options_log.write_text("old", encoding="utf-8")
            with self.assertRaises(OutputCollisionError) as raised:
                ensure_outputs_available(artifacts)
        self.assertEqual(raised.exception.paths, (artifacts.options_log,))


class FrameMD5ParsingTests(unittest.TestCase):
    SAMPLE = """#format: frame checksums
#version: 2
#hash: MD5
#stream#, dts, pts, duration, size, hash
0, 0, 0, 1, 829440, 00000000000000000000000000000000
0, 1, 1, 1, 829440, 11111111111111111111111111111111
0, 3, 3, 1, 829440, 22222222222222222222222222222222
"""

    def test_parse_and_report_pts_gap(self):
        report = parse_framemd5(self.SAMPLE)
        self.assertEqual(len(report.entries), 3)
        self.assertEqual(dict(report.metadata)["hash"], "MD5")
        self.assertEqual(len(report.discontinuities), 1)
        gap = report.discontinuities[0]
        self.assertEqual((gap.expected_pts, gap.actual_pts), (2, 3))
        self.assertEqual(gap.line_number, 7)

    def test_malformed_checksum_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "invalid MD5"):
            parse_framemd5("0, 0, 0, 1, 10, not-a-checksum")


if __name__ == "__main__":
    unittest.main()

