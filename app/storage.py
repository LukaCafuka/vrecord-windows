"""Capture storage estimates and low-space policy."""

from __future__ import annotations

import shutil
from dataclasses import dataclass
from pathlib import Path

from app.decklink.constants import DISPLAY_MODES
from app.ffmpeg.frame_pack import ffmpeg_v210_row_bytes

GIB = 1024**3
LOW_SPACE_WARNING_BYTES = 40 * GIB
QCTOOLS_GRAPH_ALLOWANCE_BYTES = 5 * 1024**2


@dataclass(frozen=True)
class StorageAssessment:
    free_bytes: int
    warn_low_space: bool
    required_bytes: int | None = None
    insufficient: bool = False
    auxiliary_bytes: int = 0
    estimated_total_bytes: int | None = None


def nearest_existing_directory(path: Path) -> Path:
    candidate = path.resolve()
    while not candidate.exists() and candidate.parent != candidate:
        candidate = candidate.parent
    if not candidate.is_dir():
        candidate = candidate.parent
    return candidate


def estimate_uncompressed_bytes(
    *,
    display_mode: str,
    bit_depth: str,
    duration_seconds: float,
    audio_channels: int = 8,
) -> int:
    if duration_seconds <= 0:
        return 0
    mode = DISPLAY_MODES[display_mode]
    fps = mode.fps_num / mode.fps_den
    if bit_depth.startswith("10"):
        frame_bytes = ffmpeg_v210_row_bytes(mode.width) * mode.height
    else:
        frame_bytes = mode.width * mode.height * 2
    video = frame_bytes * fps * duration_seconds
    # COM and native DeckLink ingest eight 32-bit channels. Include that rate
    # plus a small mux/index allowance in the archival safety estimate.
    audio = 48_000 * audio_channels * 4 * duration_seconds
    return int((video + audio) * 1.02)


def estimate_auxiliary_bytes(
    *,
    duration_seconds: float,
    access_mp4: bool = False,
    qctools: bool = False,
    timecode_sidecars: bool = False,
) -> int:
    """Conservative duration-based allowance for optional capture products.

    Access follows the upstream 3.5-12 Mbit/s table plus AAC.  QCTools reports
    vary with signal complexity and metric density, so reserve 20 Mbit/s.  The
    estimate covers the working ``.partial`` artifact because it is atomically
    promoted rather than duplicated at publication time.
    """

    # The fixed JPEG allowance is useful even for an unlimited capture where
    # duration-based QCTools report sizing is necessarily unknown.
    estimated = float(QCTOOLS_GRAPH_ALLOWANCE_BYTES if qctools else 0)
    if duration_seconds <= 0:
        return int(estimated)
    seconds = float(duration_seconds)
    if access_mp4:
        estimated += seconds * (12_000_000 + 512_000) / 8
    if qctools:
        estimated += seconds * 20_000_000 / 8
    if timecode_sidecars:
        # Text + WebVTT comfortably fit in this per-frame-oriented allowance.
        estimated += seconds * 100_000
    return int(estimated * 1.05)


def assess_storage(
    output_dir: Path,
    *,
    display_mode: str,
    bit_depth: str,
    video_codec: str,
    duration_seconds: float,
    access_mp4: bool = False,
    qctools: bool = False,
    timecode_sidecars: bool = False,
) -> StorageAssessment:
    free = shutil.disk_usage(nearest_existing_directory(output_dir)).free
    required: int | None = None
    insufficient = False
    auxiliary = estimate_auxiliary_bytes(
        duration_seconds=duration_seconds,
        access_mp4=access_mp4,
        qctools=qctools,
        timecode_sidecars=timecode_sidecars,
    )
    if video_codec == "Uncompressed Video" and duration_seconds > 0:
        required = estimate_uncompressed_bytes(
            display_mode=display_mode,
            bit_depth=bit_depth,
            duration_seconds=duration_seconds,
        )
        required += auxiliary
        insufficient = required > free
    estimated_total = required if required is not None else (auxiliary or None)
    return StorageAssessment(
        free_bytes=free,
        warn_low_space=free < LOW_SPACE_WARNING_BYTES,
        required_bytes=required,
        insufficient=insufficient,
        auxiliary_bytes=auxiliary,
        estimated_total_bytes=estimated_total,
    )
