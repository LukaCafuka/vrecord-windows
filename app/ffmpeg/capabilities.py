"""FFmpeg feature discovery and cached exact codec/container preflight."""

from __future__ import annotations

import re
import subprocess
import tempfile
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from app.decklink.constants import DISPLAY_MODES
from app.ffmpeg.access import build_post_capture_access_command
from app.ffmpeg.command_builder import (
    CONTAINERS,
    build_encode_plan,
    build_timecode_metadata_output_args,
    with_access_mp4_output,
)


_ENCODER_FLAGS_RE = re.compile(r"^[VAS][A-Z.]{5,6}$")


def parse_ffmpeg_encoders(text: str) -> frozenset[str]:
    encoders: set[str] = set()
    for line in text.splitlines():
        parts = line.strip().split()
        if len(parts) >= 2 and _ENCODER_FLAGS_RE.fullmatch(parts[0]):
            encoders.add(parts[1])
    return frozenset(encoders)


def _parse_format_listing(text: str, *, required_flag: str) -> frozenset[str]:
    names: set[str] = set()
    for line in text.splitlines():
        parts = line.strip().split()
        if len(parts) < 2:
            continue
        flags = parts[0]
        if not set(flags) <= {"D", "E", "."} or required_flag not in flags:
            continue
        if parts[1] == "=":
            continue
        names.update(name for name in parts[1].split(",") if name)
    return frozenset(names)


def parse_ffmpeg_muxers(text: str) -> frozenset[str]:
    return _parse_format_listing(text, required_flag="E")


def parse_ffmpeg_devices(text: str) -> frozenset[str]:
    return _parse_format_listing(text, required_flag="D")


def parse_ffmpeg_filters(text: str) -> frozenset[str]:
    """Parse FFmpeg filter listings with either two or three flag columns."""
    names: set[str] = set()
    for line in text.splitlines():
        parts = line.strip().split()
        if len(parts) < 3:
            continue
        flags, name = parts[0], parts[1]
        if name == "=" or not re.fullmatch(r"[TSC.]{2,3}", flags):
            continue
        if re.fullmatch(r"[A-Za-z0-9_]+", name):
            names.add(name)
    return frozenset(names)


@dataclass(frozen=True)
class FFmpegCapabilities:
    ffmpeg_path: str
    encoders: frozenset[str]
    muxers: frozenset[str]
    devices: frozenset[str]
    probe_errors: tuple[str, ...] = ()
    filters: frozenset[str] = frozenset()
    filter_probe_errors: tuple[str, ...] = ()

    @property
    def has_decklink(self) -> bool:
        return "decklink" in self.devices

    @property
    def supports_access_mp4(self) -> bool:
        return (
            not self.probe_errors
            and not self.filter_probe_errors
            and {"libx264", "aac"}.issubset(self.encoders)
            and {"mp4", "tee"}.issubset(self.muxers)
            and {"bwdif", "format"}.issubset(self.filters)
        )

    @property
    def supports_timecode_metadata(self) -> bool:
        return (
            not self.probe_errors
            and not self.filter_probe_errors
            and "metadata" in self.filters
        )


@dataclass(frozen=True)
class PreflightResult:
    ok: bool
    errors: tuple[str, ...] = ()
    stderr: str = ""
    command: tuple[str, ...] = ()

    @property
    def message(self) -> str:
        return "; ".join(self.errors) if self.errors else "Compatible"


def _run_listing(ffmpeg_path: str, option: str) -> tuple[str, str | None]:
    try:
        proc = subprocess.run(
            [ffmpeg_path, "-hide_banner", option],
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return "", f"{option}: {exc}"
    text = (proc.stdout or "") + (proc.stderr or "")
    if proc.returncode != 0:
        return text, f"{option}: FFmpeg exited with code {proc.returncode}"
    return text, None


@lru_cache(maxsize=16)
def probe_ffmpeg_capabilities(ffmpeg_path: str) -> FFmpegCapabilities:
    encoder_text, encoder_error = _run_listing(ffmpeg_path, "-encoders")
    muxer_text, muxer_error = _run_listing(ffmpeg_path, "-muxers")
    device_text, device_error = _run_listing(ffmpeg_path, "-devices")
    filter_text, filter_error = _run_listing(ffmpeg_path, "-filters")
    errors = tuple(error for error in (encoder_error, muxer_error, device_error) if error)
    return FFmpegCapabilities(
        ffmpeg_path=ffmpeg_path,
        encoders=parse_ffmpeg_encoders(encoder_text),
        muxers=parse_ffmpeg_muxers(muxer_text),
        devices=parse_ffmpeg_devices(device_text),
        probe_errors=errors,
        filters=parse_ffmpeg_filters(filter_text),
        filter_probe_errors=((filter_error,) if filter_error else ()),
    )


def clear_ffmpeg_capability_cache() -> None:
    probe_ffmpeg_capabilities.cache_clear()
    preflight_encode_combination.cache_clear()
    preflight_post_capture_access.cache_clear()


def required_encoders(video_codec: str, audio_codec: str, bit_depth: str) -> tuple[str, str]:
    video = {
        "Uncompressed Video": "v210" if bit_depth.startswith("10") else "rawvideo",
        "FFV1 version 3": "ffv1",
        "ProRes": "prores_ks",
        "ProRes (HQ)": "prores_ks",
        "HuffYUV": "ffvhuff",
        "h264": "libx264",
    }.get(video_codec)
    audio = {
        "24-bit PCM": "pcm_s24le",
        "24-bit FLAC": "flac",
        "AAC": "aac",
    }.get(audio_codec)
    if video is None:
        raise ValueError(f"Unsupported video codec: {video_codec}")
    if audio is None:
        raise ValueError(f"Unsupported audio codec: {audio_codec}")
    return video, audio


def validate_encode_combination(
    capabilities: FFmpegCapabilities,
    *,
    container: str,
    video_codec: str,
    audio_codec: str,
    bit_depth: str,
    access_mp4: bool = False,
    timecode_vtt: bool = False,
) -> PreflightResult:
    if capabilities.probe_errors:
        return PreflightResult(False, capabilities.probe_errors)
    if container not in CONTAINERS:
        return PreflightResult(False, (f"Unsupported container: {container}",))
    video_encoder, audio_encoder = required_encoders(
        video_codec, audio_codec, bit_depth
    )
    muxer = CONTAINERS[container][1]
    errors: list[str] = []
    # Keep upstream vrecord's form-level compatibility rules even when a newer
    # FFmpeg happens to accept one of these combinations syntactically.
    if video_codec == "FFV1 version 3" and container in {"MXF", "MP4"}:
        errors.append(f"Upstream vrecord does not support FFV1 in {container}")
    if audio_codec == "24-bit FLAC" and container == "QuickTime":
        errors.append("Upstream vrecord does not support FLAC in QuickTime")
    if access_mp4 and container == "MP4":
        errors.append("Access MP4 cannot be enabled for an MP4 preservation file")
    if video_encoder not in capabilities.encoders:
        errors.append(f"FFmpeg does not provide video encoder {video_encoder}")
    if audio_encoder not in capabilities.encoders:
        errors.append(f"FFmpeg does not provide audio encoder {audio_encoder}")
    if muxer not in capabilities.muxers:
        errors.append(f"FFmpeg does not provide muxer {muxer}")
    if access_mp4:
        if capabilities.filter_probe_errors:
            errors.extend(capabilities.filter_probe_errors)
        for encoder in ("libx264", "aac"):
            if encoder not in capabilities.encoders:
                errors.append(
                    f"Capture FFmpeg cannot create Access MP4: missing encoder {encoder}"
                )
        if "mp4" not in capabilities.muxers:
            errors.append("Capture FFmpeg cannot create Access MP4: missing muxer mp4")
        if "tee" not in capabilities.muxers:
            errors.append("Capture FFmpeg cannot create Access MP4: missing muxer tee")
        for filter_name in ("bwdif", "format"):
            if filter_name not in capabilities.filters:
                errors.append(
                    "Capture FFmpeg cannot create Access MP4: "
                    f"missing filter {filter_name}"
                )
    if timecode_vtt:
        if capabilities.filter_probe_errors:
            errors.extend(capabilities.filter_probe_errors)
        if "metadata" not in capabilities.filters:
            errors.append(
                "Capture FFmpeg cannot extract frame timecode: missing filter metadata"
            )
    unique_errors = tuple(dict.fromkeys(errors))
    return PreflightResult(not unique_errors, unique_errors)


def _stderr_summary(stderr: str) -> str:
    lines = [line.strip() for line in stderr.splitlines() if line.strip()]
    return "\n".join(lines[-8:])


@lru_cache(maxsize=128)
def preflight_encode_combination(
    ffmpeg_path: str,
    *,
    container: str,
    video_codec: str,
    audio_codec: str,
    bit_depth: str = "8 bit",
    display_mode: str = "PAL",
    audio_mapping: str = "1 Stereo Track (From Channels 1 & 2)",
    aspect_ratio: str = "4/3",
    access_mp4: bool = False,
    timecode_vtt: bool = False,
    timeout: float = 30.0,
) -> PreflightResult:
    """Encode a tiny synthetic A/V input to prove the exact combination works."""
    capabilities = probe_ffmpeg_capabilities(ffmpeg_path)
    basic = validate_encode_combination(
        capabilities,
        container=container,
        video_codec=video_codec,
        audio_codec=audio_codec,
        bit_depth=bit_depth,
        access_mp4=access_mp4,
        timecode_vtt=timecode_vtt,
    )
    if not basic.ok:
        return basic

    pixel_format = "yuv422p10le" if bit_depth.startswith("10") else "uyvy422"
    with tempfile.TemporaryDirectory(prefix="vrecord-preflight-") as temp_dir:
        plan = build_encode_plan(
            output_dir=Path(temp_dir),
            identifier="preflight",
            prefix="",
            container=container,
            video_codec=video_codec,
            audio_codec=audio_codec,
            bit_depth=bit_depth,
            display_mode=display_mode,
            audio_mapping=audio_mapping,
            aspect_ratio=aspect_ratio,
            duration_seconds=0.0,
            frame_md5=False,
        )
        access_path = Path(temp_dir) / "preflight_access.partial.mp4"
        timecode_path = Path(temp_dir) / "preflight_timecode.partial.txt"
        output_args = list(plan.ffmpeg_args)
        if access_mp4:
            output_args = with_access_mp4_output(
                output_args,
                plan=plan,
                output_partial=access_path,
            )
        if timecode_vtt:
            output_args.extend(build_timecode_metadata_output_args(timecode_path))
        graph = (
            f"testsrc2=size={plan.width}x{plan.height}:rate={plan.fps},"
            f"format={pixel_format}[out0];"
            "anullsrc=channel_layout=7.1:sample_rate=48000[out1]"
        )
        command = (
            ffmpeg_path,
            "-hide_banner",
            "-v",
            "error",
            "-n",
            "-f",
            "lavfi",
            "-t",
            "0.08",
            "-i",
            graph,
            *output_args,
        )
        try:
            proc = subprocess.run(
                command,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
                timeout=timeout,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return PreflightResult(
                False,
                (f"Synthetic FFmpeg preflight could not run: {exc}",),
                command=command,
            )
        if proc.returncode != 0:
            stderr = _stderr_summary(proc.stderr or "")
            return PreflightResult(
                False,
                ("Selected codec/container combination failed synthetic encode",),
                stderr=stderr,
                command=command,
            )
        if access_mp4 and (
            not access_path.is_file() or access_path.stat().st_size <= 0
        ):
            return PreflightResult(
                False,
                ("Synthetic Access MP4 output was not created",),
                command=command,
            )
        if timecode_vtt and not timecode_path.is_file():
            return PreflightResult(
                False,
                ("Synthetic frame-timecode output could not be opened",),
                command=command,
            )
        return PreflightResult(True, command=command)


@lru_cache(maxsize=64)
def preflight_post_capture_access(
    ffmpeg_path: str,
    *,
    capture_ffmpeg_path: str | None = None,
    container: str = "Matroska",
    video_codec: str = "FFV1 version 3",
    audio_codec: str = "24-bit PCM",
    bit_depth: str = "8 bit",
    display_mode: str,
    aspect_ratio: str,
    audio_mapping: str = "1 Stereo Track (From Channels 1 & 2)",
    audio_track_channels: tuple[int, ...],
    timeout: float = 30.0,
) -> PreflightResult:
    """Exercise adaptive Access against the exact selected preservation tuple."""

    if not audio_track_channels:
        return PreflightResult(False, ("Access MP4 requires an audio track",))
    try:
        mode = DISPLAY_MODES[display_mode]
    except KeyError:
        return PreflightResult(False, (f"Unsupported display mode: {display_mode}",))

    with tempfile.TemporaryDirectory(prefix="vrecord-access-preflight-") as temp_dir:
        root = Path(temp_dir)
        try:
            source_plan = build_encode_plan(
                output_dir=root,
                identifier="source",
                prefix="",
                container=container,
                video_codec=video_codec,
                audio_codec=audio_codec,
                bit_depth=bit_depth,
                display_mode=display_mode,
                audio_mapping=audio_mapping,
                aspect_ratio=aspect_ratio,
                frame_md5=False,
            )
        except ValueError as exc:
            return PreflightResult(False, (str(exc),))
        if source_plan.audio_track_channels != audio_track_channels:
            return PreflightResult(
                False,
                (
                    "Selected preservation and Access audio topologies disagree: "
                    f"{source_plan.audio_track_channels} != {audio_track_channels}",
                ),
            )
        source = source_plan.output_path
        output = root / "access.partial.mp4"
        pixel_format = "yuv422p10le" if bit_depth.startswith("10") else "uyvy422"
        graph = (
            f"testsrc2=size={mode.width}x{mode.height}:rate={mode.fps},"
            f"format={pixel_format}[out0];"
            "anullsrc=channel_layout=7.1:sample_rate=48000[out1]"
        )
        source_command: tuple[str, ...] = (
            capture_ffmpeg_path or ffmpeg_path,
            "-hide_banner",
            "-v",
            "error",
            "-n",
            "-f",
            "lavfi",
            "-t",
            "0.12",
            "-i",
            graph,
            *source_plan.ffmpeg_args,
        )
        try:
            created = subprocess.run(
                source_command,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
                timeout=timeout,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return PreflightResult(
                False,
                (f"Synthetic Access source could not be created: {exc}",),
                command=source_command,
            )
        if created.returncode != 0:
            return PreflightResult(
                False,
                ("Synthetic Access source creation failed",),
                stderr=_stderr_summary(created.stderr or ""),
                command=source_command,
            )

        command = tuple(
            build_post_capture_access_command(
                ffmpeg_path=ffmpeg_path,
                source_path=source,
                output_partial=output,
                display_mode=display_mode,
                aspect_ratio=aspect_ratio,
                audio_track_channels=audio_track_channels,
                source_video_codec=video_codec,
            )
        )
        try:
            encoded = subprocess.run(
                command,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
                timeout=timeout,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return PreflightResult(
                False,
                (f"Adaptive Access MP4 preflight could not run: {exc}",),
                command=command,
            )
        if encoded.returncode != 0 or not output.is_file() or output.stat().st_size <= 0:
            return PreflightResult(
                False,
                ("Selected adaptive Access MP4 combination failed synthetic encode",),
                stderr=_stderr_summary(encoded.stderr or ""),
                command=command,
            )
        return PreflightResult(True, command=command)
