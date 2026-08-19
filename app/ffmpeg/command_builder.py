"""Build FFmpeg argv for DeckLink raw → archival file (ported from vrecord _lookup_choice)."""

from __future__ import annotations

from dataclasses import dataclass, replace
import os
from pathlib import Path
import re

from app.decklink.constants import DISPLAY_MODES
from app.ffmpeg.access import build_simultaneous_access_output_args


CONTAINERS = {
    "QuickTime": ("mov", "mov"),
    "Matroska": ("mkv", "matroska"),
    "AVI": ("avi", "avi"),
    "MXF": ("mxf", "mxf"),
    "MP4": ("mp4", "mp4"),
}

VIDEO_CODECS = [
    "Uncompressed Video",
    "FFV1 version 3",
    "ProRes",
    "ProRes (HQ)",
    "HuffYUV",
    "h264",
]

AUDIO_CODECS = ["24-bit PCM", "24-bit FLAC", "AAC"]


@dataclass
class EncodePlan:
    output_path: Path
    ffmpeg_args: list[str]
    pix_fmt: str
    width: int
    height: int
    fps: str
    audio_channels_out: int
    audio_filter: str | None
    extension: str
    video_suffix: str
    mux_format: str = "matroska"
    video_filter: str | None = None
    # Audio-only filter_complex (uses [0:a:0]…); remap input index for remux.
    audio_filter_complex: str | None = None
    audio_map_labels: tuple[str, ...] = ()
    tee_audio_select: str = "a"
    audio_track_channels: tuple[int, ...] = ()
    video_codec_args: tuple[str, ...] = ()
    audio_codec_args: tuple[str, ...] = ()
    duration_seconds: float = 0.0
    frame_md5_path: Path | None = None
    display_mode: str = ""
    aspect_ratio: str = "4/3"
    audio_mapping: str = ""


@dataclass(frozen=True)
class AudioLayout:
    """How DeckLink multi-channel audio is split into delivery track(s)."""

    # Simple -af when a single filtered stream is enough (optional)
    simple_af: str | None
    # filter_complex audio graph producing labeled pads (optional)
    filter_complex: str | None
    # Labels to -map, e.g. ("[stereo1]", "[stereo2]")
    map_labels: tuple[str, ...]
    # Tee select for audio legs, e.g. "a" or "a:0,a:1"
    tee_select: str
    channels_out: int
    # Channel count for each delivery audio track, in output order.
    track_channels: tuple[int, ...]


_WINDOWS_INVALID_FILENAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
WINDOWS_MAX_COMPONENT_CODE_UNITS = 255
_WINDOWS_RESERVED_NAMES = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


def validate_filename_component(
    value: str,
    *,
    field_name: str = "filename",
    allow_empty: bool = False,
) -> str:
    """Validate a user-controlled Windows filename component without rewriting it."""
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be text")
    if not value:
        if allow_empty:
            return value
        raise ValueError(f"{field_name} cannot be empty")
    if value in {".", ".."} or _WINDOWS_INVALID_FILENAME_CHARS.search(value):
        raise ValueError(f"{field_name} contains characters not allowed in Windows filenames")
    if value.endswith((" ", ".")):
        raise ValueError(f"{field_name} cannot end with a space or period")
    # Win32/NTFS component limits are measured in UTF-16 code units rather
    # than Python Unicode code points.  In particular, an astral character
    # such as an emoji occupies two units and must not slip through a simple
    # ``len(value)`` check.  Generated suffixes are checked separately when
    # OutputArtifacts is assembled, because a legal identifier can still
    # produce an overlong capture-options or sidecar filename.
    code_units = len(value.encode("utf-16-le")) // 2
    if code_units > WINDOWS_MAX_COMPONENT_CODE_UNITS:
        raise ValueError(
            f"{field_name} is {code_units} UTF-16 code units; Windows filename "
            f"components are limited to {WINDOWS_MAX_COMPONENT_CODE_UNITS}"
        )
    base = value.split(".", 1)[0].upper()
    if base in _WINDOWS_RESERVED_NAMES:
        raise ValueError(f"{field_name} uses reserved Windows device name {base}")
    return value


def tee_preview_path(output_path: Path) -> str:
    """Escape a Windows path for FFmpeg tee muxer filename syntax."""
    # Forward slashes; escape drive colon so tee does not treat it as an option sep.
    path = output_path.resolve().as_posix()
    if len(path) >= 2 and path[1] == ":":
        path = f"{path[0]}\\:{path[2:]}"
    # The tee parser treats a single quote as syntax even though argv bypasses
    # the command shell.  Without this escape FFmpeg succeeds but silently
    # writes ``captures.mkv`` for a requested ``capture's.mkv``.
    return path.replace("'", r"\'")


def build_tee_output_args(
    mux_format: str,
    output_path: Path,
    *,
    audio_select: str = "a",
) -> list[str]:
    """Upstream vrecord: encode once, tee to file + NUT on pipe:1 for ffplay.

    Stream ``-map`` must already be present on the command (tee does not auto-map).
    The Windows tee parser misreads colons in stream selectors, so both legs use
    exactly ``select=v,a`` after the delivery-only streams have been mapped.
    """
    if audio_select != "a":
        raise ValueError("Windows tee output requires audio_select='a'")
    escaped = tee_preview_path(output_path)
    select = "v,a"
    file_opts = f"f={mux_format}:select={select}"
    if mux_format == "mov":
        file_opts = f"f=mov:movflags=+write_colr:select={select}"
    sink = (
        f"[{file_opts}]{escaped}"
        f"|[f=nut:onfail=abort:select={select}]pipe:1"
    )
    return ["-f", "tee", sink]


def with_live_preview_tee(
    ffmpeg_args: list[str],
    *,
    mux_format: str,
    output_path: Path,
    audio_select: str = "a",
) -> list[str]:
    """Replace the delivery output with tee, preserving later sidecar outputs."""
    args = list(ffmpeg_args)
    delivery_index = -1
    for index in range(len(args) - 2):
        if (
            args[index] == "-f"
            and args[index + 1] == mux_format
            and Path(args[index + 2]) == output_path
        ):
            delivery_index = index
            break
    if delivery_index < 0:
        raise ValueError("Delivery output was not found in FFmpeg arguments")

    before = args[:delivery_index]
    after = args[delivery_index + 3 :]
    # movflags apply via tee options for QuickTime.  -rf64 is a WAV-only muxer
    # option and is not valid on the tee delivery/NUT legs.
    cleaned: list[str] = []
    skip_next = False
    for arg in before:
        if skip_next:
            skip_next = False
            continue
        if arg in ("-movflags", "-rf64"):
            skip_next = True
            continue
        cleaned.append(arg)
    cleaned += build_tee_output_args(
        mux_format, output_path, audio_select=audio_select
    )
    return cleaned + after


def with_output_path(plan: EncodePlan, output_path: Path) -> EncodePlan:
    """Return a plan whose single preservation target uses a staging path."""

    destination = Path(output_path)
    args = list(plan.ffmpeg_args)
    matches = [
        index
        for index in range(len(args) - 2)
        if args[index] == "-f"
        and args[index + 1] == plan.mux_format
        and Path(args[index + 2]) == plan.output_path
    ]
    if len(matches) != 1:
        raise ValueError(
            "Preservation output could not be identified uniquely in FFmpeg arguments"
        )
    args[matches[0] + 2] = str(destination)
    return replace(plan, output_path=destination, ffmpeg_args=args)


def with_access_mp4_output(
    ffmpeg_args: list[str],
    *,
    plan: EncodePlan,
    output_partial: Path,
) -> list[str]:
    """Insert an isolated access output after delivery and before FrameMD5.

    The existing argument list is copied verbatim.  In particular, archival
    maps and the live-preview tee's Windows-safe ``select=v,a`` selectors are
    never rewritten when the optional access branch is enabled.
    """
    if not plan.display_mode:
        raise ValueError("Encode plan does not identify its display mode")
    access_args = build_simultaneous_access_output_args(
        output_partial=Path(output_partial),
        display_mode=plan.display_mode,
        aspect_ratio=plan.aspect_ratio,
        audio_filter_complex=plan.audio_filter_complex,
        audio_map_labels=plan.audio_map_labels,
        audio_track_channels=plan.audio_track_channels,
    )
    insertion = len(ffmpeg_args)
    if plan.frame_md5_path is not None:
        marker = str(plan.frame_md5_path)
        for index, argument in enumerate(ffmpeg_args):
            if argument != marker or index < 7:
                continue
            candidate = ffmpeg_args[index - 7 : index + 1]
            if candidate == [
                "-map",
                "0:v:0",
                "-an",
                "-c:v",
                "rawvideo",
                "-f",
                "framemd5",
                marker,
            ]:
                insertion = index - 7
                break
    return [*ffmpeg_args[:insertion], *access_args, *ffmpeg_args[insertion:]]


def _filter_path(path: Path) -> str:
    """Escape a filename through both FFmpeg filter parsing levels.

    A filter option is parsed once as part of the filtergraph and again as an
    AVOption value.  Applying only one escape level (or wrapping the result in
    single quotes) silently removes apostrophes from metadata output paths.
    Direct ``subprocess`` argv avoids shell escaping, but these two FFmpeg
    parser levels still apply.
    """

    def escape_level(value: str) -> str:
        special = frozenset("\\':,;[]")
        return "".join(
            f"\\{character}" if character in special else character
            for character in value
        )

    value = Path(path).resolve().as_posix()
    return escape_level(escape_level(value))


def build_timecode_metadata_output_args(output_partial: Path) -> list[str]:
    """Print raw DeckLink frame metadata to a sidecar via a null output.

    This output intentionally maps ``0:v:0`` rather than an archival or access
    filter pad.  DeckLink's input-scoped ``-timecode_format all`` can therefore
    expose the original frame timecode metadata without changing any delivery
    filter or stream map.
    """
    metadata_filter = f"metadata=mode=print:file={_filter_path(output_partial)}"
    return [
        "-map",
        "0:v:0",
        "-an",
        "-vf",
        metadata_filter,
        "-f",
        "null",
        os.devnull,
    ]


def _ffv1_slices(width: int, height: int) -> int:
    if width >= 1920:
        return 128
    if width >= 1280:
        return 64
    return 24


def audio_layout_for_mapping(mapping: str) -> AudioLayout:
    """Match upstream vrecord AUDIOMAP / AUDIO_CHANNEL_MAP delivery tracks."""
    if mapping.startswith("2 Stereo"):
        # Two separate stereo streams (ch 1+2 and ch 3+4) — not one 4-channel track.
        # Only these two audio streams are mapped, so tee select=v,a is enough
        # (upstream also maps [orig] and then uses a:1,a:2 to exclude it).
        return AudioLayout(
            simple_af=None,
            filter_complex=(
                "[0:a:0]pan=stereo|c0=c0|c1=c1[stereo1];"
                "[0:a:0]pan=stereo|c0=c2|c1=c3[stereo2]"
            ),
            map_labels=("[stereo1]", "[stereo2]"),
            tee_select="a",
            channels_out=2,
            track_channels=(2, 2),
        )
    if "Channels 3 & 4" in mapping:
        return AudioLayout(
            simple_af="pan=stereo|c0=c2|c1=c3",
            filter_complex="[0:a:0]pan=stereo|c0=c2|c1=c3[stereo1]",
            map_labels=("[stereo1]",),
            tee_select="a",
            channels_out=2,
            track_channels=(2,),
        )
    if "8 Channel" in mapping:
        return AudioLayout(
            simple_af=None,
            filter_complex=None,
            map_labels=(),
            tee_select="a",
            channels_out=8,
            track_channels=(8,),
        )
    if mapping.startswith("Channel 1 -> 1st Track Mono"):
        return AudioLayout(
            simple_af=None,
            filter_complex=(
                "[0:a:0]pan=mono|c0=c0[mono1];"
                "[0:a:0]pan=mono|c0=c1[mono2]"
            ),
            map_labels=("[mono1]", "[mono2]"),
            tee_select="a",
            channels_out=1,
            track_channels=(1, 1),
        )
    if mapping.startswith("Channel 2 -> 1st Track Mono"):
        return AudioLayout(
            simple_af=None,
            filter_complex=(
                "[0:a:0]pan=mono|c0=c1[mono1];"
                "[0:a:0]pan=mono|c0=c0[mono2]"
            ),
            map_labels=("[mono1]", "[mono2]"),
            tee_select="a",
            channels_out=1,
            track_channels=(1, 1),
        )
    if mapping.startswith("Channel 1 -> Single Track Mono"):
        return AudioLayout(
            simple_af="pan=mono|c0=c0",
            filter_complex="[0:a:0]pan=mono|c0=c0[mono1]",
            map_labels=("[mono1]",),
            tee_select="a",
            channels_out=1,
            track_channels=(1,),
        )
    if mapping.startswith("Channel 2 -> Single Track Mono"):
        return AudioLayout(
            simple_af="pan=mono|c0=c1",
            filter_complex="[0:a:0]pan=mono|c0=c1[mono1]",
            map_labels=("[mono1]",),
            tee_select="a",
            channels_out=1,
            track_channels=(1,),
        )
    # default: 1 stereo from channels 1 & 2
    return AudioLayout(
        simple_af="pan=stereo|c0=c0|c1=c1",
        filter_complex="[0:a:0]pan=stereo|c0=c0|c1=c1[stereo1]",
        map_labels=("[stereo1]",),
        tee_select="a",
        channels_out=2,
        track_channels=(2,),
    )


def audio_filter_for_mapping(mapping: str) -> tuple[str | None, int]:
    """Return (simple -af or None, channels_out). Kept for callers expecting -af."""
    layout = audio_layout_for_mapping(mapping)
    return layout.simple_af, layout.channels_out


def build_encode_plan(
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
    mode = DISPLAY_MODES[display_mode]
    width, height = mode.width, mode.height
    fps = mode.fps

    validate_filename_component(identifier, field_name="identifier", allow_empty=True)
    validate_filename_component(prefix, field_name="prefix", allow_empty=True)

    ext, mux_format = CONTAINERS[container]
    pix_fmt = "yuv422p10le" if bit_depth.startswith("10") else "uyvy422"
    # DeckLink 8-bit is UYVY; 10-bit capture is v210 packed — encoder expects matching raw
    raw_pix = "v210" if bit_depth.startswith("10") else "uyvy422"

    video_args: list[str] = []
    suffix = ""
    if video_codec == "Uncompressed Video":
        if bit_depth.startswith("10"):
            video_args = ["-c:v", "v210"]
        else:
            video_args = ["-c:v", "rawvideo", "-pix_fmt", "uyvy422", "-tag:v", "2vuy"]
    elif video_codec == "FFV1 version 3":
        video_args = [
            "-c:v",
            "ffv1",
            "-level",
            "3",
            "-g",
            "1",
            "-slices",
            str(mode.ffv1_slices),
            "-slicecrc",
            "1",
        ]
        suffix = "_ffv1"
    elif video_codec == "ProRes":
        video_args = ["-c:v", "prores_ks", "-flags", "+ildct", "-profile:v", "2"]
        suffix = "_prores"
    elif video_codec == "ProRes (HQ)":
        video_args = ["-c:v", "prores_ks", "-flags", "+ildct", "-profile:v", "3"]
        suffix = "_prores"
    elif video_codec == "HuffYUV":
        if bit_depth.startswith("10"):
            video_args = [
                "-c:v",
                "ffvhuff",
                "-pix_fmt",
                "yuv422p10le",
                "-pred",
                "median",
                "-context",
                "1",
            ]
        else:
            video_args = [
                "-c:v",
                "ffvhuff",
                "-pix_fmt",
                "yuv422p",
                "-pred",
                "median",
                "-context",
                "1",
            ]
        suffix = "_huff"
    elif video_codec == "h264":
        video_args = ["-c:v", "libx264", "-pix_fmt", "yuv420p"]
        suffix = "_h264"
    else:
        raise ValueError(f"Unsupported video codec: {video_codec}")

    if audio_codec == "24-bit PCM":
        audio_args = ["-c:a", "pcm_s24le", "-rf64", "auto"]
    elif audio_codec == "24-bit FLAC":
        audio_args = ["-c:a", "flac", "-sample_fmt", "s32", "-bits_per_raw_sample:a", "24"]
    elif audio_codec == "AAC":
        audio_args = ["-c:a", "aac"]
    else:
        raise ValueError(f"Unsupported audio codec: {audio_codec}")

    a_layout = audio_layout_for_mapping(audio_mapping)

    # SAR / DAR + color metadata (match upstream vrecord setparams)
    vf_parts: list[str] = []
    if aspect_ratio == "4/3":
        vf_parts.append("setdar=4/3")
    elif aspect_ratio == "16/9":
        vf_parts.append("setdar=16/9")
    if display_mode == "NTSC" and video_codec == "h264":
        vf_parts.append("crop=w=720:h=480:x=0:y=4")
    if mode.field_order == "bb":
        vf_parts.append("setfield=bff")
    elif mode.field_order == "tt":
        vf_parts.append("setfield=tff")
    elif mode.field_order == "progressive":
        vf_parts.append("setfield=prog")

    primaries = mode.color_primaries
    trc = mode.color_trc
    colorspace = mode.colorspace
    field_mode = mode.field_mode
    vf_parts.append(
        "setparams="
        f"range=tv:color_primaries={primaries}:color_trc={trc}:"
        f"colorspace={colorspace}:field_mode={field_mode}"
    )

    stem = f"{prefix}{identifier}{suffix}"
    if not stem:
        stem = "capture" + suffix
    validate_filename_component(stem, field_name="output filename")
    output_path = Path(output_dir) / f"{stem}.{ext}"

    video_filter = ",".join(vf_parts) if vf_parts else None

    # Args after inputs: prefer filter_complex (upstream) so multi-track audio works.
    middle: list[str] = []
    if a_layout.filter_complex:
        fc_parts: list[str] = []
        if video_filter:
            fc_parts.append(f"[0:v:0]{video_filter}[vout]")
        fc_parts.append(a_layout.filter_complex)
        middle += ["-filter_complex", ";".join(fc_parts)]
        if video_filter:
            middle += ["-map", "[vout]"]
        else:
            middle += ["-map", "0:v:0"]
        for label in a_layout.map_labels:
            middle += ["-map", label]
    else:
        if video_filter:
            middle += ["-vf", video_filter]
        middle += ["-map", "0:v:0", "-map", "0:a:0"]

    # Mirror upstream's DeckLink behavior: copy frame-stream metadata (which
    # can include captured timecode) into the preservation output when the
    # selected container supports it.  This is an output metadata operation;
    # it does not change pixels, delivery maps, or analytical filters.
    middle += ["-map_metadata", "0:s:v:0"]

    middle += video_args
    middle += audio_args
    if mux_format == "mov":
        middle += ["-movflags", "write_colr"]
    middle += ["-f", mux_format, str(output_path)]

    md5_path: Path | None = None
    if frame_md5:
        md5_path = frame_md5_path or output_path.with_suffix(".framemd5")
        middle += [
            "-map",
            "0:v:0",
            "-an",
            "-c:v",
            "rawvideo",
            "-f",
            "framemd5",
            str(md5_path),
        ]

    return EncodePlan(
        output_path=output_path,
        ffmpeg_args=middle,
        pix_fmt=raw_pix,
        width=width,
        height=height,
        fps=fps,
        audio_channels_out=a_layout.channels_out,
        audio_filter=a_layout.simple_af,
        extension=ext,
        video_suffix=suffix,
        mux_format=mux_format,
        video_filter=video_filter,
        audio_filter_complex=a_layout.filter_complex,
        audio_map_labels=a_layout.map_labels,
        tee_audio_select=a_layout.tee_select,
        audio_track_channels=a_layout.track_channels,
        video_codec_args=tuple(video_args),
        audio_codec_args=tuple(audio_args),
        duration_seconds=max(0.0, float(duration_seconds)),
        frame_md5_path=md5_path,
        display_mode=display_mode,
        aspect_ratio=aspect_ratio,
        audio_mapping=audio_mapping,
    )


def _video_codec_args_from_plan(plan: EncodePlan) -> list[str]:
    if plan.video_codec_args:
        return list(plan.video_codec_args)
    # Compatibility for plans constructed by older callers.
    take = {
        "-c:v",
        "-level",
        "-g",
        "-slices",
        "-slicecrc",
        "-pix_fmt",
        "-tag:v",
        "-flags",
        "-profile:v",
        "-pred",
        "-context",
    }
    result: list[str] = []
    index = 0
    while index < len(plan.ffmpeg_args):
        option = plan.ffmpeg_args[index]
        if option in take and index + 1 < len(plan.ffmpeg_args):
            result.extend((option, plan.ffmpeg_args[index + 1]))
            index += 2
            continue
        index += 1
    return result


def build_video_only_plan(
    plan: EncodePlan,
    output_path: Path,
    *,
    frame_md5_path: Path | None = None,
) -> EncodePlan:
    """Build the COM fallback's video-only encode without argv surgery."""
    args: list[str] = []
    if plan.video_filter:
        args += ["-vf", plan.video_filter]
    args += ["-map", "0:v:0"]
    args += _video_codec_args_from_plan(plan)
    if plan.mux_format == "mov":
        args += ["-movflags", "write_colr"]
    args += ["-f", plan.mux_format, str(output_path)]
    if frame_md5_path is not None:
        args += [
            "-map",
            "0:v:0",
            "-an",
            "-c:v",
            "rawvideo",
            "-f",
            "framemd5",
            str(frame_md5_path),
        ]

    return EncodePlan(
        output_path=output_path,
        ffmpeg_args=args,
        pix_fmt=plan.pix_fmt,
        width=plan.width,
        height=plan.height,
        fps=plan.fps,
        audio_channels_out=plan.audio_channels_out,
        audio_filter=plan.audio_filter,
        extension=plan.extension,
        video_suffix=plan.video_suffix,
        mux_format=plan.mux_format,
        video_filter=plan.video_filter,
        audio_filter_complex=plan.audio_filter_complex,
        audio_map_labels=plan.audio_map_labels,
        tee_audio_select=plan.tee_audio_select,
        audio_track_channels=plan.audio_track_channels,
        video_codec_args=tuple(_video_codec_args_from_plan(plan)),
        audio_codec_args=plan.audio_codec_args,
        duration_seconds=plan.duration_seconds,
        frame_md5_path=frame_md5_path,
        display_mode=plan.display_mode,
        aspect_ratio=plan.aspect_ratio,
        audio_mapping=plan.audio_mapping,
    )


def build_ffmpeg_input_args(
    plan: EncodePlan,
    audio_pipe_path: str | None,
    *,
    audio_channels_in: int = 8,
    audio_sample_fmt: str = "s32le",
) -> list[str]:
    """Video on stdin. Optional live audio pipe (prefer WAV+remux for reliability)."""
    if plan.pix_fmt == "v210":
        video = [
            "-f",
            "v210",
            "-video_size",
            f"{plan.width}x{plan.height}",
            "-framerate",
            plan.fps,
            "-i",
            "pipe:0",
        ]
    else:
        video = [
            "-f",
            "rawvideo",
            "-pixel_format",
            plan.pix_fmt,
            "-video_size",
            f"{plan.width}x{plan.height}",
            "-framerate",
            plan.fps,
            "-i",
            "pipe:0",
        ]

    if audio_pipe_path:
        args = video + [
            "-thread_queue_size",
            "512",
            "-f",
            audio_sample_fmt,
            "-ar",
            "48000",
            "-ac",
            str(audio_channels_in),
            "-i",
            audio_pipe_path,
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
            "-shortest",
        ]
        return args

    # Video-only capture: the output plan owns stream maps.  Keeping maps out of
    # input declaration avoids accidentally creating duplicate video tracks.
    return video
