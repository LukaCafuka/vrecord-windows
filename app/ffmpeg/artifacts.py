"""Plan capture filenames and refuse destructive output collisions."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

from app.config import QCToolsMode
from app.ffmpeg.command_builder import (
    EncodePlan,
    build_encode_plan,
    validate_filename_component,
)
from app.ffmpeg.qctools_graph import GRAPH_SUFFIX


@dataclass(frozen=True)
class OutputArtifacts:
    final_path: Path
    master_partial: Path
    output_staging_dir: Path
    log_staging_dir: Path
    input_log: Path
    options_log: Path
    frame_md5: Path | None
    video_temp: Path
    audio_pcm: Path
    access_mp4: Path | None = None
    access_mp4_partial: Path | None = None
    qctools_report: Path | None = None
    qctools_report_partial: Path | None = None
    qctools_xml: Path | None = None
    qctools_xml_partial: Path | None = None
    qctools_graph: Path | None = None
    qctools_graph_partial: Path | None = None
    timecode_log: Path | None = None
    timecode_log_partial: Path | None = None
    timecode_vtt: Path | None = None
    timecode_vtt_partial: Path | None = None
    embedded_master_partial: Path | None = None

    def staging_directories(self) -> tuple[Path, ...]:
        return tuple(dict.fromkeys((self.output_staging_dir, self.log_staging_dir)))

    def collision_candidates(self) -> tuple[Path, ...]:
        paths = (
            self.final_path,
            self.master_partial,
            self.input_log,
            self.options_log,
            self.frame_md5,
            self.video_temp,
            self.audio_pcm,
            self.access_mp4,
            self.access_mp4_partial,
            self.qctools_report,
            self.qctools_report_partial,
            self.qctools_xml,
            self.qctools_xml_partial,
            self.qctools_graph,
            self.qctools_graph_partial,
            self.timecode_log,
            self.timecode_log_partial,
            self.timecode_vtt,
            self.timecode_vtt_partial,
            self.embedded_master_partial,
        )
        return tuple(path for path in paths if path is not None)


@dataclass(frozen=True)
class PreparedCapture:
    plan: EncodePlan
    artifacts: OutputArtifacts


class OutputCollisionError(FileExistsError):
    def __init__(self, paths: tuple[Path, ...]) -> None:
        self.paths = paths
        joined = ", ".join(str(path) for path in paths)
        super().__init__(f"Capture output already exists; refusing to overwrite: {joined}")


def build_output_artifacts(
    final_path: Path,
    *,
    log_dir: Path | None = None,
    frame_md5: bool = True,
    access_mp4: bool = False,
    qctools_mode: QCToolsMode | str = QCToolsMode.OFF,
    timecode_vtt: bool = False,
    embed_logs: bool = False,
) -> OutputArtifacts:
    final_path = Path(final_path)
    validate_filename_component(final_path.stem, field_name="output filename")
    logs = Path(log_dir) if log_dir is not None else final_path.parent
    stem = final_path.stem
    try:
        qc_mode = QCToolsMode(qctools_mode)
    except ValueError as exc:
        raise ValueError(f"Unsupported QCTools mode: {qctools_mode}") from exc
    if access_mp4 and final_path.suffix.lower() == ".mp4":
        raise ValueError("Access MP4 cannot be enabled for an MP4 preservation file")
    if embed_logs and final_path.suffix.lower() not in {".mkv", ".webm"}:
        raise ValueError("Capture-log embedding is supported only for Matroska")

    access_path = (
        final_path.with_name(f"{stem}_access.mp4") if access_mp4 else None
    )
    qc_report = (
        logs / f"{final_path.name}.qctools.mkv"
        if qc_mode is not QCToolsMode.OFF
        else None
    )
    qc_xml = (
        logs / f"{final_path.name}.qctools.xml.gz"
        if qc_mode is not QCToolsMode.OFF
        else None
    )
    qc_graph = (
        logs / f"{stem}{GRAPH_SUFFIX}"
        if qc_mode is not QCToolsMode.OFF
        else None
    )
    timecode_log = logs / f"{stem}_frame_timecodes.txt" if timecode_vtt else None
    timecode_webvtt = logs / f"{stem}.timecode.vtt" if timecode_vtt else None
    embed_partial = (
        final_path.with_name(f".{final_path.name}.embed.partial{final_path.suffix}")
        if embed_logs
        else None
    )
    staging_name = f".vrecord-work-{uuid4().hex}"
    output_staging_dir = final_path.parent / staging_name
    log_staging_dir = (
        output_staging_dir if logs == final_path.parent else logs / staging_name
    )

    def staged(path: Path | None, directory: Path) -> Path | None:
        if path is None:
            return None
        return directory / partial_artifact_path(path).name

    artifacts = OutputArtifacts(
        final_path=final_path,
        master_partial=staged(final_path, output_staging_dir),
        output_staging_dir=output_staging_dir,
        log_staging_dir=log_staging_dir,
        input_log=logs / f"{stem}_vrecord_input.log",
        options_log=logs / f"{stem}_capture_options.log",
        frame_md5=(logs / f"{stem}.framemd5") if frame_md5 else None,
        video_temp=final_path.with_suffix(final_path.suffix + ".video.tmp"),
        audio_pcm=final_path.with_suffix(".capture.pcm"),
        access_mp4=access_path,
        access_mp4_partial=staged(access_path, output_staging_dir),
        qctools_report=qc_report,
        # qcli chooses its output format from the filename.  A name such as
        # ``master.mkv.qctools.partial.mkv`` is treated as a non-standard
        # extension and qcli 1.4 writes gzip XML instead of a Matroska report.
        # The per-capture staging directory is already private and claimed
        # exclusively, so keep the canonical ``*.qctools.mkv`` basename here.
        qctools_report_partial=(
            log_staging_dir / qc_report.name if qc_report is not None else None
        ),
        qctools_xml=qc_xml,
        qctools_xml_partial=staged(qc_xml, log_staging_dir),
        qctools_graph=qc_graph,
        qctools_graph_partial=staged(qc_graph, log_staging_dir),
        timecode_log=timecode_log,
        timecode_log_partial=(
            staged(timecode_log, log_staging_dir)
        ),
        timecode_vtt=timecode_webvtt,
        timecode_vtt_partial=(
            staged(timecode_webvtt, log_staging_dir)
        ),
        embedded_master_partial=staged(embed_partial, output_staging_dir),
    )
    # Validate the complete generated component, not only the user-controlled
    # stem.  Suffix expansion (for example ``.qctools.xml.partial.gz``) can
    # exceed the Windows component limit even when the identifier itself is
    # legal.  Every path the capture may create is covered here before any
    # file is opened.
    for path in artifacts.collision_candidates():
        validate_filename_component(
            path.name,
            field_name=f"generated artifact filename {path.name!r}",
        )
    for directory in artifacts.staging_directories():
        validate_filename_component(
            directory.name,
            field_name=f"generated staging directory {directory.name!r}",
        )
    return artifacts


def partial_artifact_path(path: Path) -> Path:
    """Return a same-directory work path that cannot be mistaken for final output."""
    path = Path(path)
    return path.with_name(f"{path.stem}.partial{path.suffix}")


def find_output_collisions(artifacts: OutputArtifacts) -> tuple[Path, ...]:
    return tuple(path for path in artifacts.collision_candidates() if path.exists())


def ensure_outputs_available(artifacts: OutputArtifacts) -> None:
    collisions = find_output_collisions(artifacts)
    if collisions:
        raise OutputCollisionError(collisions)


def claim_staging_directories(artifacts: OutputArtifacts) -> None:
    """Atomically claim private per-capture work directories.

    FFmpeg's tee muxer does not honor global ``-n`` for slave paths. Keeping
    those paths inside a freshly-created unpredictable directory prevents a
    late user-file collision while allowing validated files to be promoted to
    deterministic final names afterward.
    """

    claimed: list[Path] = []
    try:
        for directory in artifacts.staging_directories():
            directory.parent.mkdir(parents=True, exist_ok=True)
            directory.mkdir(exist_ok=False)
            claimed.append(directory)
    except FileExistsError as exc:
        for directory in reversed(claimed):
            try:
                directory.rmdir()
            except OSError:
                pass
        raise OutputCollisionError((Path(exc.filename),)) from exc
    except OSError:
        for directory in reversed(claimed):
            try:
                directory.rmdir()
            except OSError:
                pass
        raise


def prepare_capture(
    *,
    log_dir: Path | None = None,
    refuse_collisions: bool = True,
    frame_md5: bool = True,
    access_mp4: bool = False,
    qctools_mode: QCToolsMode | str = QCToolsMode.OFF,
    timecode_vtt: bool = False,
    embed_logs: bool = False,
    **encode_options: Any,
) -> PreparedCapture:
    """Build an encode plan and all paths before any capture file is opened."""
    options = dict(encode_options)
    options.pop("frame_md5", None)
    options.pop("frame_md5_path", None)
    provisional = build_encode_plan(**options, frame_md5=False)
    artifacts = build_output_artifacts(
        provisional.output_path,
        log_dir=log_dir,
        frame_md5=frame_md5,
        access_mp4=access_mp4,
        qctools_mode=qctools_mode,
        timecode_vtt=timecode_vtt,
        embed_logs=embed_logs,
    )
    plan = build_encode_plan(
        **options,
        frame_md5=frame_md5,
        frame_md5_path=artifacts.frame_md5,
    )
    if refuse_collisions:
        ensure_outputs_available(artifacts)
    claim_staging_directories(artifacts)
    return PreparedCapture(plan=plan, artifacts=artifacts)
