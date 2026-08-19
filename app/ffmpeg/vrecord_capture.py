"""Build vrecord-style single-process FFmpeg capture commands (Windows)."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

from app.decklink.constants import DISPLAY_MODES
from app.ffmpeg.command_builder import (
    EncodePlan,
    build_encode_plan,
    build_timecode_metadata_output_args,
    with_access_mp4_output,
    with_live_preview_tee,
)


# Upstream vrecord labels -> FFmpeg decklink/dshow option values
_VIDEO_INPUT_MAP = {
    "SDI": "sdi",
    "HDMI": "hdmi",
    "Optical SDI": "optical_sdi",
    "Component": "component",
    "Composite": "composite",
    "S-Video": "s_video",
}

_AUDIO_INPUT_MAP = {
    "SDI Embedded": "embedded",
    "HDMI Embedded": "embedded",
    "AES/EBU": "aes_ebu",
    "Analog": "analog",
    "Analog XLR": "analog_xlr",
    "Analog RCA": "analog_rca",
}

# ffmpeg -sources decklink prints names inside brackets, e.g. [DeckLink Mini Recorder]
_SOURCE_NAME_RE = re.compile(r"\[([^\]]+)\]")


def _format_code(display_mode: str) -> str:
    return DISPLAY_MODES[display_mode].format_code


def ffmpeg_has_decklink(ffmpeg_path: str = "ffmpeg") -> bool:
    try:
        proc = subprocess.run(
            [ffmpeg_path, "-hide_banner", "-devices"],
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    text = (proc.stdout or "") + (proc.stderr or "")
    return "decklink" in text.lower()


def list_decklink_sources(ffmpeg_path: str = "ffmpeg") -> list[str]:
    """Device names from `ffmpeg -sources decklink` (upstream-compatible)."""
    try:
        proc = subprocess.run(
            [ffmpeg_path, "-hide_banner", "-nostdin", "-v", "0", "-sources", "decklink"],
            capture_output=True,
            text=True,
            timeout=20,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    text = (proc.stdout or "") + (proc.stderr or "")
    names: list[str] = []
    seen: set[str] = set()
    for match in _SOURCE_NAME_RE.finditer(text):
        name = match.group(1).strip()
        if not name or name in seen:
            continue
        # Skip noise like empty or pure whitespace
        seen.add(name)
        names.append(name)
    return names


def build_grab_input_args(
    *,
    ffmpeg_path: str,
    device_name: str,
    display_mode: str,
    bit_depth: str,
    video_connection: str,
    audio_connection: str,
    prefer_decklink: bool | None = None,
    duration_seconds: float = 0.0,
) -> tuple[list[str], str]:
    """Return (grab_input_argv, backend) matching upstream vrecord GRAB_INPUT.

    backend is 'decklink' or 'dshow'. Stock Windows FFmpeg often lacks decklink;
    dshow Decklink Video/Audio Capture is the Windows equivalent single-process path.
    """
    mode = DISPLAY_MODES[display_mode]
    width, height = mode.width, mode.height
    # Upstream vrecord: yuv422p10 (10-bit) / uyvy422 (8-bit)
    raw = "yuv422p10" if bit_depth.startswith("10") else "uyvy422"
    use_decklink = (
        ffmpeg_has_decklink(ffmpeg_path) if prefer_decklink is None else prefer_decklink
    )

    if use_decklink:
        # Exact vrecord shape (see vrecord GRAB_INPUT DEVICE_INPUT_CHOICE=0)
        v_in = _VIDEO_INPUT_MAP.get(video_connection, "sdi")
        a_in = _AUDIO_INPUT_MAP.get(audio_connection, "embedded")
        # Device name from Desktop Video / ffmpeg -sources decklink
        name = device_name or "DeckLink"
        duration_args = ["-t", str(duration_seconds)] if duration_seconds > 0 else []
        args = [
            "-f",
            "decklink",
            "-signal_loss_action",
            "none",
            "-audio_input",
            a_in,
            "-video_input",
            v_in,
            "-format_code",
            _format_code(display_mode),
            "-channels",
            "8",
            "-audio_depth",
            "32",
            "-raw_format",
            raw,
            # Input options must precede -i (FFmpeg treats post-i flags as output opts)
            "-timecode_format",
            "all",
            "-guess_layout_max",
            "0",
            *duration_args,
            "-i",
            name,
        ]
        return args, "decklink"

    # Windows fallback: one dshow input with muxed video+audio (vrecord-equivalent)
    video_size = f"{width}x{height}"
    # Prefer integer fps when den==1 for dshow
    fr = str(mode.fps_num) if mode.fps_den == 1 else mode.fps
    dshow_spec = "video=Decklink Video Capture:audio=Decklink Audio Capture"
    duration_args = ["-t", str(duration_seconds)] if duration_seconds > 0 else []
    args = [
        "-f",
        "dshow",
        "-rtbufsize",
        "100M",
        "-video_size",
        video_size,
        "-framerate",
        fr,
        *duration_args,
        "-i",
        dshow_spec,
    ]
    return args, "dshow"


def build_record_command(
    *,
    ffmpeg_path: str,
    plan: EncodePlan,
    device_name: str,
    display_mode: str,
    bit_depth: str,
    video_connection: str,
    audio_connection: str,
    live_preview: bool = False,
    prefer_decklink: bool | None = None,
    access_mp4_partial: Path | None = None,
    timecode_log_partial: Path | None = None,
) -> tuple[list[str], str]:
    """Full ffmpeg argv: grab input + vrecord encode filters/codecs + output.

    When live_preview is True, use upstream-style ``-f tee`` to the file and a
    NUT stream on ``pipe:1`` for ffplay.
    """
    grab, backend = build_grab_input_args(
        ffmpeg_path=ffmpeg_path,
        device_name=device_name,
        display_mode=display_mode,
        bit_depth=bit_depth,
        video_connection=video_connection,
        audio_connection=audio_connection,
        prefer_decklink=prefer_decklink,
        duration_seconds=plan.duration_seconds,
    )
    encode_args = list(plan.ffmpeg_args)
    if live_preview:
        encode_args = with_live_preview_tee(
            encode_args,
            mux_format=plan.mux_format,
            output_path=plan.output_path,
            audio_select=plan.tee_audio_select,
        )
    if access_mp4_partial is not None:
        encode_args = with_access_mp4_output(
            encode_args,
            plan=plan,
            output_partial=access_mp4_partial,
        )
    if timecode_log_partial is not None:
        encode_args.extend(build_timecode_metadata_output_args(timecode_log_partial))
    cmd = [ffmpeg_path, "-hide_banner", "-n", *grab, *encode_args]
    return cmd, backend


def build_plan_for_config(
    *,
    output_dir: Path,
    identifier: str,
    prefix: str,
    container: str,
    video_codec: str,
    audio_codec: str,
    bit_depth: str,
    display_mode: str,
    audio_mapping: str,
    aspect_ratio: str,
    duration_seconds: float = 0.0,
    frame_md5: bool = True,
    frame_md5_path: Path | None = None,
) -> EncodePlan:
    return build_encode_plan(
        output_dir=output_dir,
        identifier=identifier,
        prefix=prefix,
        container=container,
        video_codec=video_codec,
        audio_codec=audio_codec,
        bit_depth=bit_depth,
        display_mode=display_mode,
        audio_mapping=audio_mapping,
        aspect_ratio=aspect_ratio,
        duration_seconds=duration_seconds,
        frame_md5=frame_md5,
        frame_md5_path=frame_md5_path,
    )
