from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import replace
from functools import lru_cache

import pytest

from app.ffmpeg.playback_views import (
    PlaybackFilterCapabilities,
    PlaybackViewContext,
    build_ffplay_playback_command,
    build_playback_graph,
    playback_view_availability,
    probe_ffplay_filter_capabilities,
)


pytestmark = pytest.mark.integration


PAL = PlaybackViewContext(
    width=720,
    height=576,
    fps="25/1",
    field_order="tt",
    aspect_ratio="4/3",
    bit_depth="8 bit",
    monitor_audio=False,
)

PROGRESSIVE = PlaybackViewContext(
    width=640,
    height=360,
    fps="25/1",
    field_order="progressive",
    aspect_ratio="16/9",
    bit_depth="8 bit",
    monitor_audio=False,
)


@pytest.fixture(scope="module")
def stock_playback_tools() -> tuple[str, str, PlaybackFilterCapabilities]:
    ffmpeg = os.environ.get("VRECORD_TEST_STOCK_FFMPEG") or shutil.which("ffmpeg")
    ffplay = os.environ.get("VRECORD_TEST_STOCK_FFPLAY") or shutil.which("ffplay")
    if not ffmpeg or not ffplay:
        pytest.skip("stock ffmpeg and ffplay are required for playback integration")
    capabilities = probe_ffplay_filter_capabilities(ffplay)
    if not capabilities.available:
        pytest.skip(f"ffplay capability probe unavailable: {capabilities.error}")
    return ffmpeg, ffplay, capabilities


def _decode(payload: bytes | None) -> str:
    return (payload or b"").decode("utf-8", errors="replace")


def _assert_headless_ffplay_succeeded(
    command: list[str],
    nut_payload: bytes,
) -> None:
    command = list(command)
    command[1:1] = ["-v", "error"]
    environment = os.environ.copy()
    environment.update(
        SDL_VIDEODRIVER="dummy",
        SDL_AUDIODRIVER="dummy",
        SDL_RENDER_DRIVER="software",
    )
    try:
        result = subprocess.run(
            command,
            input=nut_payload,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=45,
            env=environment,
        )
    except subprocess.TimeoutExpired as exc:
        pytest.fail(
            "ffplay did not consume the finite synthetic NUT stream; stderr:\n"
            + _decode(exc.stderr)
        )
    stderr = _decode(result.stderr)
    if result.returncode != 0 and any(
        marker in stderr.casefold()
        for marker in (
            "could not initialize sdl",
            "no available video device",
            "failed to create renderer",
            "no available renderers",
        )
    ):
        pytest.skip(f"ffplay headless renderer unavailable: {stderr.strip()}")
    assert result.returncode == 0, stderr


def _require_view_filters(
    view: str,
    capabilities: PlaybackFilterCapabilities,
    context: PlaybackViewContext | None = None,
) -> None:
    availability = playback_view_availability(capabilities, context)[view]
    if not availability.available:
        pytest.skip(f"{view} unavailable in stock ffplay: {availability.reason}")


@lru_cache(maxsize=12)
def _synthetic_video_nut(
    ffmpeg: str,
    width: int,
    height: int,
    fps: str,
    pixel_format: str,
) -> bytes:
    command = [
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "lavfi",
        "-i",
        f"testsrc2=size={width}x{height}:rate={fps}",
        "-map",
        "0:v:0",
        "-c:v",
        "rawvideo",
        "-threads:v",
        "1",
        "-pix_fmt",
        pixel_format,
        "-t",
        "0.28",
        "-f",
        "nut",
        "pipe:1",
    ]
    result = subprocess.run(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=30,
    )
    assert result.returncode == 0, _decode(result.stderr)
    assert result.stdout.startswith(b"nut/multimedia container")
    return result.stdout


@lru_cache(maxsize=6)
def _synthetic_two_stereo_nut(
    ffmpeg: str,
    width: int,
    height: int,
    fps: str,
) -> bytes:
    command = [
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "lavfi",
        "-i",
        f"testsrc2=size={width}x{height}:rate={fps}",
        "-f",
        "lavfi",
        "-i",
        "anullsrc=r=48000:cl=stereo",
        "-f",
        "lavfi",
        "-i",
        "anullsrc=r=48000:cl=stereo",
        "-map",
        "0:v:0",
        "-map",
        "1:a:0",
        "-map",
        "2:a:0",
        "-c:v",
        "rawvideo",
        "-threads:v",
        "1",
        "-pix_fmt",
        "yuv422p",
        "-c:a",
        "pcm_s16le",
        "-t",
        "0.60",
        "-f",
        "nut",
        "pipe:1",
    ]
    result = subprocess.run(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=30,
    )
    assert result.returncode == 0, _decode(result.stderr)
    assert result.stdout.startswith(b"nut/multimedia container")
    return result.stdout


@lru_cache(maxsize=6)
def _synthetic_mono_nut(
    ffmpeg: str,
    width: int,
    height: int,
    fps: str,
    track_count: int,
) -> bytes:
    command = [
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "lavfi",
        "-i",
        f"testsrc2=size={width}x{height}:rate={fps}",
    ]
    for _index in range(track_count):
        command += ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono"]
    command += ["-map", "0:v:0"]
    for index in range(track_count):
        command += ["-map", f"{index + 1}:a:0"]
    command += [
        "-c:v",
        "rawvideo",
        "-threads:v",
        "1",
        "-pix_fmt",
        "yuv422p",
        "-c:a",
        "pcm_s16le",
        "-t",
        "0.60",
        "-f",
        "nut",
        "pipe:1",
    ]
    result = subprocess.run(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=30,
    )
    assert result.returncode == 0, _decode(result.stderr)
    assert result.stdout.startswith(b"nut/multimedia container")
    return result.stdout


VIDEO_VIEW_CASES = (
    pytest.param("Unfiltered", PAL, id="unfiltered-pal-interlaced"),
    pytest.param("Visual", PAL, id="visual-pal-interlaced"),
    pytest.param("Visual", PROGRESSIVE, id="visual-progressive"),
    pytest.param(
        "Visual + Numerical",
        PAL,
        id="visual-numerical-pal-interlaced",
    ),
    pytest.param(
        "Visual + Numerical",
        PROGRESSIVE,
        id="visual-numerical-progressive",
    ),
    pytest.param("Color Matrix", PAL, id="color-matrix-pal"),
    pytest.param("Bit Planes", PAL, id="bit-planes-pal-8-bit"),
    pytest.param(
        "Bit Planes",
        replace(PAL, bit_depth="10 bit"),
        id="bit-planes-pal-10-bit",
    ),
)


@pytest.mark.parametrize(("view", "context"), VIDEO_VIEW_CASES)
def test_stock_ffplay_consumes_every_video_playback_graph(
    stock_playback_tools: tuple[str, str, PlaybackFilterCapabilities],
    view: str,
    context: PlaybackViewContext,
) -> None:
    ffmpeg, ffplay, capabilities = stock_playback_tools
    _require_view_filters(view, capabilities)
    graph = build_playback_graph(view, context)
    if view == "Visual":
        if context.interlaced:
            assert "field=top" in (graph.video_filter or "")
            assert "field=bottom" in (graph.video_filter or "")
        else:
            assert "field=top" not in (graph.video_filter or "")
            assert "field=bottom" not in (graph.video_filter or "")
    if view == "Bit Planes":
        expected_planes = range(context.source_bits, 0, -1)
        for plane in expected_planes:
            assert f"bitplanenoise=bitplane={plane}" in (graph.video_filter or "")
            for component in range(3):
                assert (
                    f"lavfi.bitplanenoise.{component}.{plane}"
                    in (graph.video_filter or "")
                )

    pixel_format = "yuv422p10le" if context.source_bits == 10 else "yuv422p"
    payload = _synthetic_video_nut(
        ffmpeg,
        context.width,
        context.height,
        context.fps,
        pixel_format,
    )
    command = build_ffplay_playback_command(ffplay, view, context)
    assert command is not None
    _assert_headless_ffplay_succeeded(command, payload)


@pytest.mark.parametrize(
    "base_context",
    (
        pytest.param(PAL, id="pal-interlaced"),
        pytest.param(PROGRESSIVE, id="progressive"),
    ),
)
@pytest.mark.parametrize("monitor_audio", (False, True), ids=("muted", "monitored"))
def test_audio_video_two_stereo_graph_in_stock_ffplay(
    stock_playback_tools: tuple[str, str, PlaybackFilterCapabilities],
    base_context: PlaybackViewContext,
    monitor_audio: bool,
) -> None:
    ffmpeg, ffplay, capabilities = stock_playback_tools
    context = replace(
        base_context,
        audio_track_channels=(2, 2),
        audio_mapping="2 Stereo Tracks (Channels 1 & 2 + 3 & 4)",
        monitor_audio=monitor_audio,
    )
    _require_view_filters("Audio + Video", capabilities, context)
    graph = build_playback_graph("Audio + Video", context)
    assert graph.lavfi_input is not None
    assert "streams='v\\:0+a\\:0+a\\:1'" in graph.lavfi_input
    assert "[aud0][aud1]amerge=inputs=2[aud]" in graph.lavfi_input
    assert "pan=stereo|c0=c0|c1=c1" in graph.lavfi_input
    assert "pan=stereo|c0=c2|c1=c3" in graph.lavfi_input
    assert graph.lavfi_input.count("aphasemeter=") == 2
    assert "[phasepanel0]" in graph.lavfi_input
    assert "[phasepanel1]" in graph.lavfi_input
    assert "[pairscope0]" in graph.lavfi_input
    assert "[pairscope1]" in graph.lavfi_input
    assert tuple(panel.label for panel in graph.phase_panels) == (
        "Phase Ch. 1/2",
        "Phase Ch. 3/4",
    )
    assert ("[out1]" in graph.lavfi_input) is monitor_audio
    if context.interlaced:
        assert "field=top" in graph.lavfi_input
        assert "field=bottom" in graph.lavfi_input
    else:
        assert "field=top" not in graph.lavfi_input
        assert "field=bottom" not in graph.lavfi_input

    payload = _synthetic_two_stereo_nut(
        ffmpeg,
        context.width,
        context.height,
        context.fps,
    )
    command = build_ffplay_playback_command(
        ffplay,
        "Audio + Video",
        context,
    )
    assert command is not None
    _assert_headless_ffplay_succeeded(command, payload)


@pytest.mark.parametrize(
    ("track_channels", "monitor_audio"),
    (
        pytest.param((1,), False, id="one-mono-muted"),
        pytest.param((1,), True, id="one-mono-monitored"),
        pytest.param((1, 1), False, id="two-mono-tracks-muted"),
        pytest.param((1, 1), True, id="two-mono-tracks-monitored"),
    ),
)
def test_audio_video_mono_phase_unavailable_graph_in_stock_ffplay(
    stock_playback_tools: tuple[str, str, PlaybackFilterCapabilities],
    track_channels: tuple[int, ...],
    monitor_audio: bool,
) -> None:
    ffmpeg, ffplay, capabilities = stock_playback_tools
    context = replace(
        PAL,
        audio_track_channels=track_channels,
        audio_mapping="mono delivery",
        monitor_audio=monitor_audio,
    )
    _require_view_filters("Audio + Video", capabilities, context)
    graph = build_playback_graph("Audio + Video", context)
    lavfi = graph.lavfi_input or ""
    assert "Phase unavailable (mono)" in lavfi
    assert "color=c=black:s=320x240" in lavfi
    assert "aphasemeter=" not in lavfi
    assert "avectorscope=" in lavfi
    assert "[phasepanel0]" in lavfi
    assert "[pairscope0]" in lavfi
    assert ("[out1]" in lavfi) is monitor_audio
    if track_channels == (1,):
        assert "pan=stereo|c0=c0|c1=c0" in lavfi

    payload = _synthetic_mono_nut(
        ffmpeg,
        context.width,
        context.height,
        context.fps,
        len(track_channels),
    )
    command = build_ffplay_playback_command(
        ffplay,
        "Audio + Video",
        context,
    )
    assert command is not None
    _assert_headless_ffplay_succeeded(command, payload)
