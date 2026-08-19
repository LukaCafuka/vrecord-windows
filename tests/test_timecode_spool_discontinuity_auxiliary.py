from __future__ import annotations

from fractions import Fraction
from pathlib import Path

from app.decklink.input_device import CapturedFrame
from app.ffmpeg.timecode import (
    TimecodeEntry,
    find_timecode_discontinuities,
    parse_ffmpeg_timecode_log_file,
)
from app.ffmpeg.timecode_spool import AsyncTimecodeSpool


def _captured_frame(
    timecode: str,
    *,
    stream_time: int,
    source: str = "RP188 VITC1",
    user_bits: str = "A1B2C3D4",
) -> CapturedFrame:
    return CapturedFrame(
        width=720,
        height=576,
        row_bytes=1440,
        pixel_format=0,
        video_bytes=b"video",
        audio_bytes=b"",
        audio_sample_frame_count=0,
        has_signal=True,
        stream_time=stream_time,
        stream_duration=40_000,
        time_scale=1_000_000,
        timecode_source=source,
        timecode=timecode,
        timecode_user_bits=user_bits,
    )


def test_async_spool_preserves_pal_pts_source_user_bits_and_duration(
    tmp_path: Path,
) -> None:
    partial = tmp_path / "capture_frame_timecodes.partial.txt"
    spool = AsyncTimecodeSpool(partial, queue_size=4)
    spool.start()
    assert spool.write_frame(_captured_frame("10:00:00:00", stream_time=0), 0)
    assert spool.write_frame(_captured_frame("10:00:00:01", stream_time=40_000), 1)
    result = spool.stop()

    assert result.error == ""
    assert result.dropped_entries == 0
    assert len(result.entries) == 2
    assert result.entries[1].pts_time == Fraction(1, 25)
    report = parse_ffmpeg_timecode_log_file(partial)
    assert report.issues == ()
    assert [entry.timecode for entry in report.entries] == [
        "10:00:00:00",
        "10:00:00:01",
    ]
    assert ("timecode_user_bits", "A1B2C3D4") in report.entries[0].metadata
    assert ("frame_duration", "1/25") in report.entries[0].metadata


def test_spool_queue_full_drops_callback_record_without_blocking(tmp_path: Path) -> None:
    partial = tmp_path / "bounded.partial.txt"
    spool = AsyncTimecodeSpool(partial, queue_size=1)
    assert spool.write_frame(_captured_frame("01:00:00:00", stream_time=0), 0)
    assert not spool.write_frame(_captured_frame("01:00:00:01", stream_time=40_000), 1)
    assert spool.dropped_entries == 1

    spool.start()
    result = spool.stop()
    assert result.dropped_entries == 1
    assert len(result.entries) == 1


def test_spool_refuses_to_overwrite_existing_partial(tmp_path: Path) -> None:
    partial = tmp_path / "existing.partial.txt"
    partial.write_text("keep me\n", encoding="utf-8")
    spool = AsyncTimecodeSpool(partial)
    spool.start()
    result = spool.stop()
    assert result.error
    assert partial.read_text(encoding="utf-8") == "keep me\n"


def _entry(frame: int, value: str) -> TimecodeEntry:
    return TimecodeEntry(frame, frame, Fraction(frame, 25), value)


def test_pal_timecode_discontinuities_handle_capture_gaps_and_midnight_rollover() -> None:
    continuous = (
        _entry(0, "23:59:59:24"),
        _entry(1, "00:00:00:00"),
        _entry(3, "00:00:00:02"),
    )
    assert find_timecode_discontinuities(continuous, frame_rate=25) == ()

    discontinuities = find_timecode_discontinuities(
        (_entry(0, "10:00:00:00"), _entry(1, "10:00:00:03")),
        frame_rate=25,
    )
    assert len(discontinuities) == 1
    assert discontinuities[0].expected_frame_delta == 1
    assert discontinuities[0].actual_timecode_delta == 3


def test_ntsc_drop_frame_minute_boundary_is_continuous() -> None:
    entries = (
        TimecodeEntry(0, 0, Fraction(0), "00:00:59;29"),
        TimecodeEntry(1, 1, Fraction(1001, 30000), "00:01:00;02"),
    )
    assert find_timecode_discontinuities(
        entries, frame_rate=Fraction(30000, 1001)
    ) == ()
