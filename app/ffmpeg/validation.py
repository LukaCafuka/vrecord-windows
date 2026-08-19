"""Post-capture ffprobe validation for archival and access outputs."""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

from app.decklink.constants import DISPLAY_MODES
from app.ffmpeg.access import expected_access_geometry, expected_access_rate


@dataclass(frozen=True)
class ValidationResult:
    valid: bool
    errors: tuple[str, ...]
    warnings: tuple[str, ...]
    size: int = 0


_VIDEO_CODECS = {
    "Uncompressed Video": {"rawvideo", "v210"},
    "FFV1 version 3": {"ffv1"},
    "ProRes": {"prores"},
    "ProRes (HQ)": {"prores"},
    "HuffYUV": {"ffvhuff", "huffyuv"},
    "h264": {"h264"},
}

_AUDIO_CODECS = {
    "24-bit PCM": {"pcm_s24le"},
    "24-bit FLAC": {"flac"},
    "AAC": {"aac"},
}


def expected_video_pixel_formats(
    video_codec: str, bit_depth: str
) -> tuple[str, ...]:
    """Return the decoded pixel format(s) expected from the selected encoder.

    Some delivery codecs have a fixed decoded precision which differs from the
    DeckLink input precision (notably ProRes and H.264), so validation follows
    the actual encode plan rather than assuming the capture pixel format is
    retained byte-for-byte.
    """
    ten_bit = bit_depth.startswith("10")
    if video_codec == "Uncompressed Video":
        # ffprobe exposes v210 as the decoded planar format; codec_name carries
        # the packed v210 identity and is checked separately above.
        return ("yuv422p10le",) if ten_bit else ("uyvy422",)
    if video_codec in {"FFV1 version 3", "HuffYUV"}:
        return ("yuv422p10le",) if ten_bit else ("yuv422p",)
    if video_codec in {"ProRes", "ProRes (HQ)"}:
        return ("yuv422p10le",)
    if video_codec == "h264":
        return ("yuv420p",)
    return ()


def _rate_matches(actual: object, expected: str) -> bool:
    try:
        actual_fraction = Fraction(str(actual))
        expected_fraction = Fraction(expected)
    except (ValueError, ZeroDivisionError):
        return False
    return actual_fraction > 0 and actual_fraction == expected_fraction


def _aspect_matches(actual: object, expected: str) -> bool:
    try:
        actual_fraction = Fraction(str(actual).replace(":", "/"))
        expected_fraction = Fraction(expected.replace(":", "/"))
    except (ValueError, ZeroDivisionError):
        return False
    return actual_fraction > 0 and actual_fraction == expected_fraction


def verify_output(
    ffprobe_path: str,
    output_path: Path,
    *,
    video_codec: str,
    bit_depth: str,
    audio_codec: str,
    width: int,
    height: int,
    frame_rate: str,
    display_aspect_ratio: str,
    field_order: str,
    color_primaries: str,
    color_transfer: str,
    color_space: str,
    color_range: str,
    expected_audio_channels: tuple[int, ...],
) -> ValidationResult:
    errors: list[str] = []
    warnings: list[str] = []
    if not output_path.is_file():
        return ValidationResult(False, ("Output file is missing",), (), 0)
    size = output_path.stat().st_size
    if size <= 0:
        return ValidationResult(False, ("Output file is empty",), (), size)

    cmd = [
        ffprobe_path,
        "-v",
        "error",
        "-show_streams",
        "-of",
        "json",
        str(output_path),
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return ValidationResult(False, (f"ffprobe failed: {exc}",), (), size)
    if proc.returncode != 0:
        tail = (proc.stderr or "").strip().splitlines()
        detail = tail[-1] if tail else f"exit {proc.returncode}"
        return ValidationResult(False, (f"ffprobe failed: {detail}",), (), size)
    try:
        streams = json.loads(proc.stdout).get("streams", [])
    except (json.JSONDecodeError, AttributeError) as exc:
        return ValidationResult(False, (f"Invalid ffprobe output: {exc}",), (), size)

    videos = [s for s in streams if s.get("codec_type") == "video"]
    audios = [s for s in streams if s.get("codec_type") == "audio"]
    if len(videos) != 1:
        errors.append(f"Expected 1 video stream, found {len(videos)}")
    else:
        video = videos[0]
        actual_codec = str(video.get("codec_name", ""))
        if actual_codec not in _VIDEO_CODECS.get(video_codec, {actual_codec}):
            errors.append(f"Video codec is {actual_codec or '?'}, expected {video_codec}")
        if (video.get("width"), video.get("height")) != (width, height):
            errors.append(
                f"Video geometry is {video.get('width')}x{video.get('height')}, "
                f"expected {width}x{height}"
            )
        expected_pixel_formats = expected_video_pixel_formats(video_codec, bit_depth)
        actual_pixel_format = str(video.get("pix_fmt", ""))
        if (
            expected_pixel_formats
            and actual_pixel_format not in expected_pixel_formats
        ):
            errors.append(
                f"Pixel format is {actual_pixel_format or '?'}, expected "
                f"{' or '.join(expected_pixel_formats)}"
            )
        for rate_key in ("r_frame_rate", "avg_frame_rate"):
            actual_rate = video.get(rate_key, "")
            if not _rate_matches(actual_rate, frame_rate):
                errors.append(
                    f"{rate_key} is {actual_rate or '?'}, expected {frame_rate}"
                )
        actual_aspect = video.get("display_aspect_ratio", "")
        if not _aspect_matches(actual_aspect, display_aspect_ratio):
            errors.append(
                "display_aspect_ratio is "
                f"{actual_aspect or '?'}, expected {display_aspect_ratio}"
            )
        actual_field = str(video.get("field_order", "unknown"))
        accepted_fields = {
            "tff": {"tt", "tb", "tff"},
            "bff": {"bb", "bt", "bff"},
            "progressive": {"progressive"},
        }
        if actual_field not in accepted_fields.get(field_order, {field_order}):
            errors.append(f"Field order is {actual_field}, expected {field_order}")
        for key, expected in (
            ("color_primaries", color_primaries),
            ("color_transfer", color_transfer),
            ("color_space", color_space),
        ):
            actual = str(video.get(key, ""))
            if actual != expected:
                errors.append(f"{key} is {actual or '?'}, expected {expected}")
        actual_range = str(video.get("color_range", ""))
        if actual_range != color_range:
            errors.append(
                f"color_range is {actual_range or '?'}, expected {color_range}"
            )

    if len(audios) != len(expected_audio_channels):
        errors.append(
            f"Expected {len(expected_audio_channels)} audio track(s), found {len(audios)}"
        )
    for index, (stream, channels) in enumerate(
        zip(audios, expected_audio_channels, strict=False), start=1
    ):
        actual_codec = str(stream.get("codec_name", ""))
        if actual_codec not in _AUDIO_CODECS.get(audio_codec, {actual_codec}):
            errors.append(
                f"Audio track {index} codec is {actual_codec or '?'}, expected {audio_codec}"
            )
        if int(stream.get("channels", 0) or 0) != channels:
            errors.append(
                f"Audio track {index} has {stream.get('channels', 0)} channel(s), "
                f"expected {channels}"
            )
        if audio_codec == "24-bit PCM" and int(stream.get("bits_per_sample", 0) or 0) not in (0, 24):
            warnings.append(
                f"Audio track {index} reports {stream.get('bits_per_sample')} bits per sample"
            )
    return ValidationResult(not errors, tuple(errors), tuple(warnings), size)


def mp4_has_faststart(path: Path) -> bool:
    """Return true when the top-level ``moov`` atom precedes ``mdat``."""
    try:
        file_size = Path(path).stat().st_size
        positions: dict[bytes, int] = {}
        with Path(path).open("rb") as stream:
            position = 0
            while position + 8 <= file_size:
                stream.seek(position)
                header = stream.read(8)
                if len(header) != 8:
                    break
                box_size = int.from_bytes(header[:4], "big")
                box_type = header[4:8]
                header_size = 8
                if box_size == 1:
                    extended = stream.read(8)
                    if len(extended) != 8:
                        return False
                    box_size = int.from_bytes(extended, "big")
                    header_size = 16
                elif box_size == 0:
                    box_size = file_size - position
                if box_size < header_size or position + box_size > file_size:
                    return False
                if box_type in {b"moov", b"mdat"}:
                    positions.setdefault(box_type, position)
                    if len(positions) == 2:
                        return positions[b"moov"] < positions[b"mdat"]
                position += box_size
    except OSError:
        return False
    return False


def verify_access_mp4(
    ffprobe_path: str,
    output_path: Path,
    *,
    display_mode: str,
    aspect_ratio: str,
    expected_audio_channels: tuple[int, ...],
) -> ValidationResult:
    """Validate the access-copy codec, presentation, cadence, and topology."""
    errors: list[str] = []
    warnings: list[str] = []
    output_path = Path(output_path)
    if not output_path.is_file():
        return ValidationResult(False, ("Access MP4 is missing",), (), 0)
    size = output_path.stat().st_size
    if size <= 0:
        return ValidationResult(False, ("Access MP4 is empty",), (), size)

    try:
        mode = DISPLAY_MODES[display_mode]
        width, height = expected_access_geometry(display_mode)
        frame_rate = expected_access_rate(display_mode)
    except (KeyError, ValueError) as exc:
        return ValidationResult(False, (str(exc),), (), size)

    cmd = [
        ffprobe_path,
        "-v",
        "error",
        "-show_streams",
        "-of",
        "json",
        str(output_path),
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return ValidationResult(False, (f"ffprobe failed: {exc}",), (), size)
    if proc.returncode != 0:
        tail = (proc.stderr or "").strip().splitlines()
        detail = tail[-1] if tail else f"exit {proc.returncode}"
        return ValidationResult(False, (f"ffprobe failed: {detail}",), (), size)
    try:
        streams = json.loads(proc.stdout).get("streams", [])
    except (json.JSONDecodeError, AttributeError) as exc:
        return ValidationResult(False, (f"Invalid ffprobe output: {exc}",), (), size)

    videos = [stream for stream in streams if stream.get("codec_type") == "video"]
    audios = [stream for stream in streams if stream.get("codec_type") == "audio"]
    if len(videos) != 1:
        errors.append(f"Expected 1 Access MP4 video stream, found {len(videos)}")
    else:
        video = videos[0]
        if video.get("codec_name") != "h264":
            errors.append(
                f"Access video codec is {video.get('codec_name') or '?'}, expected h264"
            )
        if video.get("pix_fmt") != "yuv420p":
            errors.append(
                f"Access pixel format is {video.get('pix_fmt') or '?'}, expected yuv420p"
            )
        if (video.get("width"), video.get("height")) != (width, height):
            errors.append(
                f"Access geometry is {video.get('width')}x{video.get('height')}, "
                f"expected {width}x{height}"
            )
        for rate_key in ("r_frame_rate", "avg_frame_rate"):
            actual_rate = video.get(rate_key, "")
            if not _rate_matches(actual_rate, frame_rate):
                errors.append(
                    f"Access {rate_key} is {actual_rate or '?'}, expected {frame_rate}"
                )
        actual_aspect = video.get("display_aspect_ratio", "")
        if not _aspect_matches(actual_aspect, aspect_ratio):
            errors.append(
                "Access display_aspect_ratio is "
                f"{actual_aspect or '?'}, expected {aspect_ratio}"
            )
        if str(video.get("field_order", "unknown")) != "progressive":
            errors.append(
                "Access field order is "
                f"{video.get('field_order') or 'unknown'}, expected progressive"
            )
        for key, expected in (
            ("color_primaries", mode.color_primaries),
            ("color_transfer", mode.color_trc),
            ("color_space", mode.colorspace),
        ):
            actual = str(video.get(key, ""))
            if actual != expected:
                errors.append(
                    f"Access {key} is {actual or '?'}, expected {expected}"
                )
        actual_range = str(video.get("color_range", ""))
        if actual_range != "tv":
            errors.append(
                f"Access color_range is {actual_range or '?'}, expected tv"
            )

    if len(audios) != len(expected_audio_channels):
        errors.append(
            "Expected "
            f"{len(expected_audio_channels)} Access MP4 audio track(s), "
            f"found {len(audios)}"
        )
    for index, (stream, channels) in enumerate(
        zip(audios, expected_audio_channels, strict=False), start=1
    ):
        if stream.get("codec_name") != "aac":
            errors.append(
                f"Access audio track {index} codec is "
                f"{stream.get('codec_name') or '?'}, expected aac"
            )
        actual_channels = int(stream.get("channels", 0) or 0)
        if actual_channels != channels:
            errors.append(
                f"Access audio track {index} has {actual_channels} channel(s), "
                f"expected {channels}"
            )

    if not mp4_has_faststart(output_path):
        errors.append("Access MP4 is not faststart (moov atom does not precede mdat)")
    return ValidationResult(not errors, tuple(errors), tuple(warnings), size)
