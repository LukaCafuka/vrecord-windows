from __future__ import annotations

from pathlib import Path

from app.ffmpeg.resolve import resolve_ffprobe_path


def test_resolve_ffprobe_prefers_ma_sibling(tmp_path: Path) -> None:
    ffmpeg = tmp_path / "ffmpeg-ma.exe"
    ffprobe_ma = tmp_path / "ffprobe-ma.exe"
    ffprobe = tmp_path / "ffprobe.exe"
    for path in (ffmpeg, ffprobe_ma, ffprobe):
        path.touch()

    assert resolve_ffprobe_path(str(ffmpeg)) == str(ffprobe_ma.resolve())


def test_resolve_ffprobe_prefers_regular_sibling_for_regular_ffmpeg(
    tmp_path: Path,
) -> None:
    ffmpeg = tmp_path / "ffmpeg.exe"
    ffprobe_ma = tmp_path / "ffprobe-ma.exe"
    ffprobe = tmp_path / "ffprobe.exe"
    for path in (ffmpeg, ffprobe_ma, ffprobe):
        path.touch()

    assert resolve_ffprobe_path(str(ffmpeg)) == str(ffprobe.resolve())
