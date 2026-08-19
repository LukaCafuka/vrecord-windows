from __future__ import annotations

import tempfile
import unittest
from datetime import date
from fractions import Fraction
from pathlib import Path

from app.ffmpeg.timecode import (
    TimecodeEntry,
    build_fadgi_timecode_vtt,
    format_ffmpeg_timecode_log,
    parse_ffmpeg_timecode_log,
    write_fadgi_timecode_vtt,
    write_timecode_log,
)


class FFmpegTimecodeLogTests(unittest.TestCase):
    SAMPLE = """frame:0    pts:0       pts_time:0
timecode=10:20:30:00
[Parsed_metadata_2 @ 000001] frame:1    pts:1       pts_time:0.04
[Parsed_metadata_2 @ 000001] timecode=10:20:30:01
[Parsed_metadata_2 @ 000001] source=VITC
"""

    def test_parse_upstream_metadata_print_format(self):
        report = parse_ffmpeg_timecode_log(self.SAMPLE)

        self.assertEqual(report.issues, ())
        self.assertEqual(len(report.entries), 2)
        self.assertEqual(report.entries[1].frame, 1)
        self.assertEqual(report.entries[1].pts_time, Fraction(1, 25))
        self.assertEqual(report.entries[1].timecode, "10:20:30:01")
        self.assertEqual(report.entries[1].metadata[-1], ("source", "VITC"))

    def test_canonical_format_and_atomic_writer(self):
        report = parse_ffmpeg_timecode_log(self.SAMPLE)
        canonical = format_ffmpeg_timecode_log(report.entries)
        self.assertEqual(canonical, self.SAMPLE.replace("[Parsed_metadata_2 @ 000001] ", ""))

        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "item_frame_timecodes.txt"
            returned = write_timecode_log(destination, report.entries)
            self.assertEqual(returned, destination)
            self.assertEqual(destination.read_text(encoding="utf-8"), canonical)

    def test_truncated_lines_are_reported_without_losing_good_frames(self):
        report = parse_ffmpeg_timecode_log(
            "frame:broken\nframe:2 pts:2 pts_time:0.08\ntimecode=bad\n"
        )
        self.assertEqual(report.malformed_lines, (1,))
        self.assertEqual(len(report.entries), 1)
        self.assertFalse(report.has_timecode)


class FadgiTimecodeVTTTests(unittest.TestCase):
    def test_pal_vtt_uses_pts_and_technician_header(self):
        entries = (
            TimecodeEntry(0, 0, Fraction(0), "10:00:00:00"),
            TimecodeEntry(1, 1, Fraction(1, 25), "10:00:00:01"),
        )
        content = build_fadgi_timecode_vtt(
            entries,
            frame_rate=Fraction(25, 1),
            media_identifier="tape-001",
            originating_file=Path("capture_ffv1.mkv"),
            technician="Željka Horvat",
            creation_date=date(2026, 8, 8),
            video_input="component",
            audio_input="analog",
        )

        self.assertIsNotNone(content)
        assert content is not None
        self.assertIn("NOTE\nType: timecode", content)
        self.assertIn("File Creator: Željka Horvat", content)
        self.assertIn("File Creation Date: 2026-08-08", content)
        self.assertIn(
            "Local Usage Element: [VIDEO_INPUT] component; [AUDIO_INPUT] analog",
            content,
        )
        self.assertIn("00:00:00.000 --> 00:00:00.040\n10:00:00:00", content)
        self.assertIn("00:00:00.040 --> 00:00:00.080\n10:00:00:01", content)

    def test_2997_uses_exact_rational_pts_and_preserves_drop_frame(self):
        entries = (
            TimecodeEntry(0, 0, None, "01:00:00;00"),
            TimecodeEntry(1, 1, None, "01:00:00;01"),
            TimecodeEntry(2, 2, None, "01:00:00;02"),
        )
        content = build_fadgi_timecode_vtt(
            entries,
            frame_rate="30000/1001",
            time_base="1001/30000",
            media_identifier="ntsc",
            originating_file="ntsc.mkv",
            creation_date="2026-08-08T12:00:00+02:00",
        )

        self.assertIsNotNone(content)
        assert content is not None
        self.assertIn("00:00:00.000 --> 00:00:00.033\n01:00:00;00", content)
        self.assertIn("00:00:00.033 --> 00:00:00.067\n01:00:00;01", content)
        self.assertIn("00:00:00.067 --> 00:00:00.100\n01:00:00;02", content)

    def test_no_timecode_does_not_publish_empty_vtt(self):
        entries = (
            TimecodeEntry(0, 0, Fraction(0), None),
            TimecodeEntry(
                1,
                1,
                Fraction(1, 25),
                None,
                metadata=(("timecode", "not-a-timecode"),),
            ),
        )
        self.assertIsNone(
            build_fadgi_timecode_vtt(
                entries,
                frame_rate=25,
                media_identifier="empty",
                originating_file="empty.mkv",
                creation_date="2026-08-08",
            )
        )
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "empty.timecode.vtt"
            written = write_fadgi_timecode_vtt(
                destination,
                entries,
                frame_rate=25,
                media_identifier="empty",
                originating_file="empty.mkv",
                creation_date="2026-08-08",
            )
            self.assertFalse(written)
            self.assertFalse(destination.exists())


if __name__ == "__main__":
    unittest.main()
