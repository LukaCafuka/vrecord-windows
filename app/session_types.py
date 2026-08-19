"""Thread-safe capture lifecycle value types shared by the session and UI."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path


class SessionState(str, Enum):
    IDLE = "idle"
    STARTING = "starting"
    PASSTHROUGH = "passthrough"
    RECORDING = "recording"
    STOPPING = "stopping"
    FINALIZING = "finalizing"

    @property
    def active(self) -> bool:
        return self is not SessionState.IDLE


class SignalStatus(str, Enum):
    UNKNOWN = "unknown"
    OK = "ok"
    NO_INPUT = "no_input"


class SessionOutcome(str, Enum):
    SUCCESS = "success"
    WARNING = "warning"
    FAILURE = "failure"
    CANCELLED = "cancelled"


class PostProcessStage(str, Enum):
    TIMECODE = "timecode"
    ACCESS_MP4 = "access_mp4"
    QCTOOLS = "qctools"
    EMBED_LOGS = "embed_logs"


class PostProcessStatus(str, Enum):
    NOT_REQUESTED = "not_requested"
    SUCCESS = "success"
    SKIPPED = "skipped"
    WARNING = "warning"
    FAILURE = "failure"
    CANCELLED = "cancelled"


@dataclass(frozen=True)
class PostProcessStageResult:
    stage: PostProcessStage
    status: PostProcessStatus
    message: str = ""
    output_paths: tuple[Path, ...] = field(default_factory=tuple)
    command: tuple[str, ...] = field(default_factory=tuple)
    raw_exit_code: int | None = None
    signed_exit_code: int | None = None
    stderr_tail: str = ""
    duration_seconds: float = 0.0

    @property
    def succeeded(self) -> bool:
        return self.status is PostProcessStatus.SUCCESS


@dataclass(frozen=True)
class RemuxResult:
    """Terminal status of the COM fallback's FFmpeg remux process."""

    raw_exit_code: int | None
    signed_exit_code: int | None
    error: str = ""

    @property
    def succeeded(self) -> bool:
        return self.signed_exit_code == 0 and not self.error


@dataclass(frozen=True)
class SessionStats:
    """Immutable snapshot safe to hand from capture threads to Qt."""

    state: SessionState = SessionState.IDLE
    frames: int = 0
    fps: float | None = None
    speed: str = ""
    duplicate_frames: int = 0
    dropped_frames: int = 0
    input_buffer_overruns: int = 0
    video_queue_overruns: int = 0
    audio_queue_overruns: int = 0
    signal: SignalStatus = SignalStatus.UNKNOWN
    output_path: str = ""
    pixel_format: str = ""
    frame_size: str = ""
    backend: str = ""
    preview_external: bool = False
    monitor_video_drops: int = 0
    monitor_audio_drops: int = 0
    monitor_dropped_bytes: int = 0
    monitor_status: str = ""
    postprocess_stage: str = ""
    postprocess_progress: str = ""
    effective_qctools_mode: str = "off"
    effective_access_mode: str = "off"


@dataclass(frozen=True)
class SessionResult:
    outcome: SessionOutcome
    message: str
    output_path: Path | None = None
    input_log_path: Path | None = None
    options_log_path: Path | None = None
    frame_md5_path: Path | None = None
    access_mp4_path: Path | None = None
    qctools_report_path: Path | None = None
    qctools_xml_path: Path | None = None
    qctools_graph_path: Path | None = None
    timecode_log_path: Path | None = None
    timecode_vtt_path: Path | None = None
    logs_embedded: bool = False
    effective_qctools_mode: str = "off"
    effective_access_mode: str = "off"
    signed_exit_code: int | None = None
    raw_exit_code: int | None = None
    player_signed_exit_code: int | None = None
    player_raw_exit_code: int | None = None
    output_size: int = 0
    frames: int = 0
    duplicate_frames: int = 0
    dropped_frames: int = 0
    input_buffer_overruns: int = 0
    video_queue_overruns: int = 0
    audio_queue_overruns: int = 0
    audio_sample_format: str = ""
    audio_sample_rate: int = 0
    audio_input_channels: int = 0
    audio_sample_frames: int = 0
    frame_md5_gaps: int = 0
    frame_md5_non_monotonic: int = 0
    timecode_discontinuities: int = 0
    monitor_video_drops: int = 0
    monitor_audio_drops: int = 0
    monitor_dropped_bytes: int = 0
    monitor_stderr_tail: str = ""
    errors: tuple[str, ...] = field(default_factory=tuple)
    warnings: tuple[str, ...] = field(default_factory=tuple)
    recovery_paths: tuple[Path, ...] = field(default_factory=tuple)
    remux_signed_exit_code: int | None = None
    remux_raw_exit_code: int | None = None
    postprocess_results: tuple[PostProcessStageResult, ...] = field(
        default_factory=tuple
    )

    @property
    def log_path(self) -> Path | None:
        if self.input_log_path and self.input_log_path.exists():
            return self.input_log_path
        if self.options_log_path and self.options_log_path.exists():
            return self.options_log_path
        return self.input_log_path or self.options_log_path

    @property
    def auxiliary_paths(self) -> tuple[Path, ...]:
        candidates = (
            self.frame_md5_path,
            self.access_mp4_path,
            self.qctools_report_path,
            self.qctools_xml_path,
            self.qctools_graph_path,
            self.timecode_log_path,
            self.timecode_vtt_path,
        )
        return tuple(path for path in candidates if path is not None)
