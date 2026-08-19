"""Synthetic end-to-end checks for the archival paths.

These tests require no DeckLink hardware. They skip cleanly when suitable local
FFmpeg/ffprobe binaries are unavailable, while exercising the same codecs,
metadata, stream layout, FrameMD5, tee syntax, and raw-PCM remux used in capture.
"""

from __future__ import annotations

from functools import lru_cache
import json
import os
from pathlib import Path
import re
import shutil
import subprocess

import pytest


pytestmark = pytest.mark.integration


def _which_from_env(variable: str, *names: str) -> str | None:
    configured = os.environ.get(variable)
    if configured:
        candidate = Path(configured).expanduser()
        if candidate.is_file():
            return str(candidate)
        resolved = shutil.which(configured)
        if resolved:
            return resolved
    for name in names:
        resolved = shutil.which(name)
        if resolved:
            return resolved
    return None


@pytest.fixture(scope="session")
def media_tools() -> tuple[str, str]:
    ffmpeg = _which_from_env("VRECORD_TEST_FFMPEG", "ffmpeg-ma", "ffmpeg")
    ffprobe = _which_from_env("VRECORD_TEST_FFPROBE", "ffprobe-ma", "ffprobe")
    if not ffmpeg or not ffprobe:
        pytest.skip("synthetic integration tests require FFmpeg and ffprobe")
    if not _has_token(ffmpeg, "-encoders", "ffv1"):
        pytest.skip(f"{ffmpeg} has no FFV1 encoder")
    return ffmpeg, ffprobe


@lru_cache(maxsize=None)
def _has_token(executable: str, listing_option: str, token: str) -> bool:
    try:
        completed = subprocess.run(
            [executable, "-hide_banner", listing_option],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return completed.returncode == 0 and re.search(
        rf"(?<![\w-]){re.escape(token)}(?![\w-])", completed.stdout, re.IGNORECASE
    ) is not None


def _run(command: list[str], *, binary_stdout: bool = False) -> subprocess.CompletedProcess:
    completed = subprocess.run(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=not binary_stdout,
        errors=None if binary_stdout else "replace",
        timeout=90,
        check=False,
    )
    if completed.returncode:
        stderr = completed.stderr
        if isinstance(stderr, bytes):
            stderr = stderr.decode(errors="replace")
        pytest.fail(
            f"FFmpeg command failed with {completed.returncode}:\n"
            f"{' '.join(command)}\n{stderr}"
        )
    return completed


def _probe(ffprobe: str, media_path: Path) -> dict:
    completed = _run(
        [
            ffprobe,
            "-v",
            "error",
            "-show_streams",
            "-show_format",
            "-of",
            "json",
            str(media_path),
        ]
    )
    return json.loads(completed.stdout)


def _assert_pal_delivery(probe: dict, *, pixel_format: str) -> None:
    video = next(stream for stream in probe["streams"] if stream["codec_type"] == "video")
    audio = [stream for stream in probe["streams"] if stream["codec_type"] == "audio"]

    assert video["codec_name"] == "ffv1"
    assert (video["width"], video["height"]) == (720, 576)
    assert video["pix_fmt"] == pixel_format
    assert video["field_order"] == "tb"
    assert video["color_range"] == "tv"
    assert video["color_space"] == "bt470bg"
    assert video["color_transfer"] == "bt709"
    assert video["color_primaries"] == "bt470bg"
    assert video["r_frame_rate"] == "25/1"
    assert video["display_aspect_ratio"] == "4:3"

    assert len(audio) == 2
    assert [stream["codec_name"] for stream in audio] == ["pcm_s24le", "pcm_s24le"]
    assert [stream["channels"] for stream in audio] == [2, 2]


def _pal_video_filter(pixel_format: str) -> str:
    return (
        f"format={pixel_format},setdar=4/3,setfield=tff,"
        "setparams=range=tv:color_primaries=bt470bg:"
        "color_trc=bt709:colorspace=bt470bg:field_mode=tff"
    )


def _assert_sequential_framemd5(path: Path) -> None:
    rows: list[tuple[int, int]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line or line.startswith("#"):
            continue
        fields = [field.strip() for field in line.split(",")]
        assert len(fields) >= 6
        pts = int(fields[2])
        duration = int(fields[3])
        assert duration > 0
        rows.append((pts, duration))

    assert len(rows) >= 3
    for previous, current in zip(rows, rows[1:]):
        assert current[0] == previous[0] + previous[1]


@pytest.mark.parametrize("pixel_format", ["yuv422p", "yuv422p10le"])
def test_pal_ffv1_two_stereo_and_framemd5(
    media_tools: tuple[str, str], tmp_path: Path, pixel_format: str
) -> None:
    ffmpeg, ffprobe = media_tools
    delivery = tmp_path / f"pal-{pixel_format}.mkv"
    frame_md5 = tmp_path / f"pal-{pixel_format}.framemd5"
    graph = (
        f"[0:v:0]{_pal_video_filter(pixel_format)},split=2[vdelivery][vhash];"
        "[1:a:0]pan=stereo|c0=c0|c1=c1[stereo1];"
        "[1:a:0]pan=stereo|c0=c2|c1=c3[stereo2]"
    )

    _run(
        [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-n",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=720x576:rate=25:duration=0.20",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=48000:cl=7.1:d=0.20",
            "-filter_complex",
            graph,
            "-map",
            "[vdelivery]",
            "-map",
            "[stereo1]",
            "-map",
            "[stereo2]",
            "-c:v",
            "ffv1",
            "-level",
            "3",
            "-g",
            "1",
            "-slices",
            "24",
            "-slicecrc",
            "1",
            "-c:a",
            "pcm_s24le",
            "-f",
            "matroska",
            str(delivery),
            "-map",
            "[vhash]",
            "-an",
            "-c:v",
            "rawvideo",
            "-f",
            "framemd5",
            str(frame_md5),
        ]
    )

    assert delivery.stat().st_size > 0
    assert frame_md5.stat().st_size > 0
    _assert_pal_delivery(_probe(ffprobe, delivery), pixel_format=pixel_format)
    _assert_sequential_framemd5(frame_md5)


def _escape_tee_path(path: Path) -> str:
    value = path.resolve().as_posix()
    if len(value) >= 2 and value[1] == ":":
        value = f"{value[0]}\\:{value[2:]}"
    return value


def test_native_tee_uses_windows_safe_all_audio_selector(
    media_tools: tuple[str, str], tmp_path: Path
) -> None:
    ffmpeg, ffprobe = media_tools
    if not _has_token(ffmpeg, "-muxers", "tee"):
        pytest.skip(f"{ffmpeg} has no tee muxer")

    delivery = tmp_path / "native-tee.mkv"
    escaped_delivery = _escape_tee_path(delivery)
    sink = (
        f"[f=matroska:select=v,a]{escaped_delivery}"
        "|[f=nut:onfail=abort:select=v,a]pipe:1"
    )
    graph = (
        f"[0:v:0]{_pal_video_filter('yuv422p')}[video];"
        "[1:a:0]pan=stereo|c0=c0|c1=c1[stereo1];"
        "[1:a:0]pan=stereo|c0=c2|c1=c3[stereo2]"
    )

    assert sink.count("select=v,a") == 2
    assert "select=v,a:" not in sink
    assert "select=v,a:0" not in sink
    if delivery.drive:
        assert f"{delivery.drive[0]}\\:" in sink

    completed = _run(
        [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-n",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=720x576:rate=25:duration=0.16",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=48000:cl=7.1:d=0.16",
            "-filter_complex",
            graph,
            "-map",
            "[video]",
            "-map",
            "[stereo1]",
            "-map",
            "[stereo2]",
            "-c:v",
            "ffv1",
            "-level",
            "3",
            "-g",
            "1",
            "-slices",
            "24",
            "-slicecrc",
            "1",
            "-c:a",
            "pcm_s24le",
            "-f",
            "tee",
            sink,
        ],
        binary_stdout=True,
    )

    assert completed.stdout.startswith(b"nut/multimedia container")
    _assert_pal_delivery(_probe(ffprobe, delivery), pixel_format="yuv422p")


def test_com_style_video_and_raw_pcm_remux(
    media_tools: tuple[str, str], tmp_path: Path
) -> None:
    ffmpeg, ffprobe = media_tools
    video_intermediate = tmp_path / "capture.video.mkv"
    pcm_intermediate = tmp_path / "capture.audio.s32le"
    delivery = tmp_path / "capture-remuxed.mkv"

    _run(
        [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-n",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=720x576:rate=25:duration=0.24",
            "-vf",
            _pal_video_filter("yuv422p"),
            "-map",
            "0:v:0",
            "-c:v",
            "ffv1",
            "-level",
            "3",
            "-g",
            "1",
            "-slices",
            "24",
            "-slicecrc",
            "1",
            "-f",
            "matroska",
            str(video_intermediate),
        ]
    )
    _run(
        [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-n",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=48000:cl=7.1:d=0.24",
            "-map",
            "0:a:0",
            "-c:a",
            "pcm_s32le",
            "-f",
            "s32le",
            str(pcm_intermediate),
        ]
    )

    _run(
        [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-n",
            "-i",
            str(video_intermediate),
            "-f",
            "s32le",
            "-ar",
            "48000",
            "-ac",
            "8",
            "-i",
            str(pcm_intermediate),
            "-filter_complex",
            (
                "[1:a:0]pan=stereo|c0=c0|c1=c1[stereo1];"
                "[1:a:0]pan=stereo|c0=c2|c1=c3[stereo2]"
            ),
            "-map",
            "0:v:0",
            "-map",
            "[stereo1]",
            "-map",
            "[stereo2]",
            "-c:v",
            "copy",
            "-c:a",
            "pcm_s24le",
            "-shortest",
            "-f",
            "matroska",
            str(delivery),
        ]
    )

    assert video_intermediate.stat().st_size > 0
    assert pcm_intermediate.stat().st_size > 0
    probe = _probe(ffprobe, delivery)
    _assert_pal_delivery(probe, pixel_format="yuv422p")
    assert 0.10 <= float(probe["format"]["duration"]) <= 0.50
