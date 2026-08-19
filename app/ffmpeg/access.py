"""Build and describe the upstream-compatible H.264 access copy.

The preservation encode and the access encode deliberately use independent
filter graphs and output maps.  A failure opening the optional access muxer is
therefore isolated by the tee slave's ``onfail=ignore`` policy and cannot
change the archival stream selection.
"""

from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

from app.decklink.constants import DISPLAY_MODES


@dataclass(frozen=True)
class AccessProfile:
    """H.264 settings used by upstream vrecord for an access copy."""

    level: str
    bitrate: str


_ACCESS_PROFILES: dict[str, AccessProfile] = {
    "NTSC": AccessProfile("3.1", "3500k"),
    "PAL": AccessProfile("3.1", "3500k"),
    "1080p23.98": AccessProfile("4.0", "8000k"),
    "1080p24": AccessProfile("4.0", "8000k"),
    "1080p25": AccessProfile("4.0", "8000k"),
    "1080p29.97": AccessProfile("4.0", "8000k"),
    "1080p30": AccessProfile("4.0", "8000k"),
    "1080p50": AccessProfile("4.2", "12000k"),
    "1080p59.94": AccessProfile("4.2", "12000k"),
    "1080p60": AccessProfile("4.2", "12000k"),
    "1080i50": AccessProfile("4.0", "10000k"),
    "1080i59.94": AccessProfile("4.2", "12000k"),
    "1080i60": AccessProfile("4.2", "12000k"),
    "720p50": AccessProfile("3.2", "5000k"),
    "720p59.94": AccessProfile("3.2", "7000k"),
    "720p60": AccessProfile("3.2", "7000k"),
}


def access_profile_for_mode(display_mode: str) -> AccessProfile:
    try:
        return _ACCESS_PROFILES[display_mode]
    except KeyError as exc:
        raise ValueError(f"Unsupported access-copy display mode: {display_mode}") from exc


def _dar_filter(aspect_ratio: str) -> str:
    if aspect_ratio == "4/3":
        return "setdar=4/3"
    if aspect_ratio == "16/9":
        return "setdar=16/9"
    raise ValueError(f"Unsupported display aspect ratio: {aspect_ratio}")


def access_video_filter(
    display_mode: str,
    aspect_ratio: str,
    *,
    source_already_cropped_ntsc: bool = False,
) -> str:
    """Return the raw-input filter chain for a progressive 4:2:0 access copy.

    SD and interlaced HD are deinterlaced with ``bwdif`` in send-field mode,
    matching upstream's full temporal cadence.  NTSC's six non-picture lines
    are removed before deinterlacing, producing 720x480.
    """
    try:
        mode = DISPLAY_MODES[display_mode]
    except KeyError as exc:
        raise ValueError(f"Unsupported access-copy display mode: {display_mode}") from exc

    filters: list[str] = []
    if display_mode == "NTSC" and not source_already_cropped_ntsc:
        filters.append("crop=w=720:h=480:x=0:y=4")

    if mode.field_order == "tt":
        filters.extend(
            (
                "setfield=tff",
                "bwdif=mode=send_field:parity=tff:deint=all",
            )
        )
    elif mode.field_order == "bb":
        filters.extend(
            (
                "setfield=bff",
                "bwdif=mode=send_field:parity=bff:deint=all",
            )
        )
    else:
        filters.append("setfield=prog")

    filters.extend(
        (
            _dar_filter(aspect_ratio),
            "format=yuv420p",
            "setparams="
            f"range=tv:color_primaries={mode.color_primaries}:"
            f"color_trc={mode.color_trc}:colorspace={mode.colorspace}:"
            "field_mode=prog",
        )
    )
    return ",".join(filters)


def expected_access_geometry(display_mode: str) -> tuple[int, int]:
    try:
        mode = DISPLAY_MODES[display_mode]
    except KeyError as exc:
        raise ValueError(f"Unsupported access-copy display mode: {display_mode}") from exc
    if display_mode == "NTSC":
        return 720, 480
    return mode.width, mode.height


def expected_access_rate(display_mode: str) -> str:
    try:
        mode = DISPLAY_MODES[display_mode]
    except KeyError as exc:
        raise ValueError(f"Unsupported access-copy display mode: {display_mode}") from exc
    rate = Fraction(mode.fps_num, mode.fps_den)
    if mode.field_order != "progressive":
        rate *= 2
    return f"{rate.numerator}/{rate.denominator}"


def escape_tee_path(path: Path) -> str:
    """Escape a filename for FFmpeg's tee slave-option parser."""
    value = Path(path).resolve().as_posix()
    if len(value) >= 2 and value[1] == ":":
        value = f"{value[0]}\\:{value[2:]}"
    return value.replace("'", r"\'")


def _access_audio_graph(
    audio_filter_complex: str | None,
    audio_map_labels: tuple[str, ...],
) -> tuple[str, tuple[str, ...]]:
    """Clone the archival raw-audio pans under access-specific pad names."""
    if not audio_filter_complex or not audio_map_labels:
        return "[0:a:0]anull[access_a0]", ("[access_a0]",)

    graph = audio_filter_complex
    access_labels: list[str] = []
    for index, original in enumerate(audio_map_labels):
        replacement = f"[access_a{index}]"
        graph = graph.replace(original, replacement)
        access_labels.append(replacement)
    return graph, tuple(access_labels)


def build_simultaneous_access_output_args(
    *,
    output_partial: Path,
    display_mode: str,
    aspect_ratio: str,
    audio_filter_complex: str | None,
    audio_map_labels: tuple[str, ...],
    audio_track_channels: tuple[int, ...],
) -> list[str]:
    """Build an independent raw-input access branch for a capture command."""
    if not audio_track_channels:
        raise ValueError("Access MP4 requires at least one audio track")
    audio_graph, access_audio_labels = _access_audio_graph(
        audio_filter_complex, audio_map_labels
    )
    if len(access_audio_labels) != len(audio_track_channels):
        raise ValueError("Access audio graph does not match delivery audio topology")

    profile = access_profile_for_mode(display_mode)
    mode = DISPLAY_MODES[display_mode]
    graph = (
        f"[0:v:0]{access_video_filter(display_mode, aspect_ratio)}[access_v];"
        f"{audio_graph}"
    )
    args = ["-filter_complex", graph, "-map", "[access_v]"]
    for label in access_audio_labels:
        args.extend(("-map", label))
    args.extend(
        (
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-g",
            "12",
            "-profile:v",
            "main",
            "-level:v",
            profile.level,
            "-b:v",
            profile.bitrate,
            "-color_range",
            "tv",
            "-color_primaries",
            mode.color_primaries,
            "-color_trc",
            mode.color_trc,
            "-colorspace",
            mode.colorspace,
            "-c:a",
            "aac",
            "-ar:a",
            "48000",
            "-f",
            "tee",
            (
                "[f=mp4:movflags=+write_colr+faststart:onfail=ignore:"
                f"select=v,a]{escape_tee_path(output_partial)}"
            ),
        )
    )
    return args


def build_post_capture_access_command(
    *,
    ffmpeg_path: str,
    source_path: Path,
    output_partial: Path,
    display_mode: str,
    aspect_ratio: str,
    audio_track_channels: tuple[int, ...],
    source_video_codec: str = "",
) -> list[str]:
    """Build a stock-FFmpeg command from the validated preservation master."""
    if not audio_track_channels:
        raise ValueError("Access MP4 requires at least one audio track")
    profile = access_profile_for_mode(display_mode)
    mode = DISPLAY_MODES[display_mode]
    args = [
        ffmpeg_path,
        "-hide_banner",
        "-n",
        "-i",
        str(source_path),
        "-filter_complex",
        (
            "[0:v:0]"
            + access_video_filter(
                display_mode,
                aspect_ratio,
                source_already_cropped_ntsc=(
                    display_mode == "NTSC" and source_video_codec == "h264"
                ),
            )
            + "[access_v]"
        ),
        "-map",
        "[access_v]",
    ]
    for index in range(len(audio_track_channels)):
        args.extend(("-map", f"0:a:{index}"))
    args.extend(
        (
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-g",
            "12",
            "-profile:v",
            "main",
            "-level:v",
            profile.level,
            "-b:v",
            profile.bitrate,
            "-color_range",
            "tv",
            "-color_primaries",
            mode.color_primaries,
            "-color_trc",
            mode.color_trc,
            "-colorspace",
            mode.colorspace,
            "-c:a",
            "aac",
            "-ar:a",
            "48000",
            "-movflags",
            "+write_colr+faststart",
            "-f",
            "mp4",
            str(output_partial),
        )
    )
    return args
