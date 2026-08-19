"""Serialized record / passthrough session orchestration."""

from __future__ import annotations

import logging
import shutil
import subprocess
import tempfile
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Callable

from app.config import AppConfig, PlaybackView, QCToolsMode, validate_config
from app.decklink.constants import DISPLAY_MODES
from app.decklink.discovery import DeviceInfo, find_device_by_index, list_devices
from app.decklink.input_device import CapturedFrame, DeckLinkInputDevice
from app.ffmpeg.artifacts import OutputArtifacts, PreparedCapture, prepare_capture
from app.ffmpeg.access import build_post_capture_access_command
from app.ffmpeg.attachments import (
    build_mkvmerge_inventory_command,
    build_mkvpropedit_attachment_command,
    capture_log_attachments,
    parse_mkvmerge_inventory,
    validate_attachment_inventory,
)
from app.ffmpeg.audio_pcm import AsyncPCMSpool, PCMSpoolResult
from app.ffmpeg.capabilities import (
    preflight_encode_combination,
    preflight_post_capture_access,
    probe_ffmpeg_capabilities,
)
from app.ffmpeg.command_builder import (
    EncodePlan,
    audio_layout_for_mapping,
    build_video_only_plan,
    with_output_path,
)
from app.ffmpeg.direct_recorder import DirectFFmpegRecorder
from app.ffmpeg.encoder import FFmpegEncoder
from app.ffmpeg.frame_pack import UnsupportedFramePixelFormat, pack_frame_for_ffmpeg
from app.ffmpeg.framemd5 import FrameMD5Report, parse_framemd5_file
from app.ffmpeg.monitor_bridge import COMMonitorBridge, MonitorBridgeResult
from app.ffmpeg.nut_fanout import StreamConsumerResult, StreamConsumerSpec
from app.ffmpeg.playback_views import (
    PlaybackViewContext,
    build_ffplay_playback_command,
    playback_view_availability,
    probe_ffplay_filter_capabilities,
)
from app.ffmpeg.process_utils import normalize_windows_returncode
from app.ffmpeg.publication import publish_no_replace
from app.ffmpeg.qctools import (
    build_qctools_command,
    build_qctools_xml_extract_command,
    run_cancellable,
    validate_qctools_report,
    validate_qctools_xml,
)
from app.ffmpeg.qctools_graph import (
    QCToolsGraphCancelled,
    generate_qctools_graph_image,
)
from app.ffmpeg.recorder_diagnostics import (
    FFmpegDiagnostics,
    RecorderDiagnosticsEvent,
    RecorderTerminalInfo,
)
from app.ffmpeg.resolve import (
    build_ffplay_command,
    resolve_ffmpeg_path,
    resolve_ffplay_path,
    resolve_ffprobe_path,
)
from app.ffmpeg.timecode import (
    TimecodeEntry,
    find_timecode_discontinuities,
    parse_ffmpeg_timecode_log_file,
    write_fadgi_timecode_vtt,
    write_timecode_log,
)
from app.ffmpeg.timecode_spool import AsyncTimecodeSpool, TimecodeSpoolResult
from app.ffmpeg.toolchain import ToolchainPaths, discover_toolchain
from app.ffmpeg.validation import ValidationResult, verify_access_mp4, verify_output
from app.ffmpeg.vrecord_capture import build_record_command, list_decklink_sources
from app.session_types import (
    PostProcessStage,
    PostProcessStageResult,
    PostProcessStatus,
    RemuxResult,
    SessionOutcome,
    SessionResult,
    SessionState,
    SessionStats,
    SignalStatus,
)

logger = logging.getLogger(__name__)

PreviewCallback = Callable[[CapturedFrame], None]
StatusCallback = Callable[[str], None]
ResultCallback = Callable[[SessionResult], None]


class SessionMode(str, Enum):
    """Compatibility view of the richer :class:`SessionState`."""

    IDLE = "idle"
    PASSTHROUGH = "passthrough"
    RECORD = "record"


def _initialize_control_thread() -> None:
    try:
        import comtypes

        comtypes.CoInitialize()
    except Exception:
        pass


def _uninitialize_control_thread() -> None:
    try:
        import comtypes

        comtypes.CoUninitialize()
    except Exception:
        pass


class _StartCancelled(RuntimeError):
    pass


@dataclass(frozen=True)
class _AuxiliaryPipelineResult:
    stages: tuple[PostProcessStageResult, ...] = ()
    warnings: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()
    timecode_discontinuities: int = 0
    logs_embedded: bool = False


class CaptureSession:
    """Own all capture resources on one background control worker.

    DeckLink callbacks only copy/queue frame data and update immutable statistics.
    Start, stop, process teardown, remuxing, and validation are serialized so an
    instant child-process exit cannot race the UI back into a recording state.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._control = ThreadPoolExecutor(
            max_workers=1,
            thread_name_prefix="vrecord-control",
            initializer=_initialize_control_thread,
        )
        self._closed = False
        self._generation = 0
        self._completed_generations: set[int] = set()
        self._stop_future: Future[SessionResult | None] | None = None
        self._stop_requested = False
        self._stop_reason = ""
        self._session_kind = SessionMode.IDLE

        self._device: DeckLinkInputDevice | None = None
        self._encoder: FFmpegEncoder | None = None
        self._recorder: DirectFFmpegRecorder | None = None
        self._audio_spool: AsyncPCMSpool | None = None
        self._timecode_spool: AsyncTimecodeSpool | None = None
        self._monitor_bridge: COMMonitorBridge | None = None
        self._monitor_result: MonitorBridgeResult | None = None
        self._monitor_warnings: list[str] = []
        self._duration_timer: threading.Timer | None = None
        self._encoder_failure = ""
        self._encode_dead = False

        self._ffmpeg_path = "ffmpeg"
        self._config: AppConfig | None = None
        self._prepared: PreparedCapture | None = None
        self._plan: EncodePlan | None = None
        self._capture_backend = ""
        self._toolchain: ToolchainPaths | None = None
        self._capture_capabilities = None
        self._effective_qctools_mode = QCToolsMode.OFF
        self._effective_access_mode = "off"
        self._postprocess_results = []
        self._aux_cancel = threading.Event()
        self._options_log_owned = False
        self._input_log_owned = False
        self._state = SessionState.IDLE
        self._stats = SessionStats()
        self._last_result: SessionResult | None = None

        self._preview_cb: PreviewCallback | None = None
        self._status_cb: StatusCallback | None = None
        self._result_cb: ResultCallback | None = None
        self._preview_every = 3

        self._source_cache: dict[str, tuple[str, ...]] = {}
        self._device_indexes: dict[str, int] = {}

    @property
    def state(self) -> SessionState:
        with self._lock:
            return self._state

    @property
    def mode(self) -> SessionMode:
        with self._lock:
            if self._session_kind is SessionMode.PASSTHROUGH and self._state.active:
                return SessionMode.PASSTHROUGH
            if self._session_kind is SessionMode.RECORD and self._state.active:
                return SessionMode.RECORD
            return SessionMode.IDLE

    @property
    def stats(self) -> SessionStats:
        with self._lock:
            return self._stats

    @property
    def last_result(self) -> SessionResult | None:
        with self._lock:
            return self._last_result

    def set_preview_callback(self, cb: PreviewCallback | None) -> None:
        self._preview_cb = cb

    def set_status_callback(self, cb: StatusCallback | None) -> None:
        self._status_cb = cb

    def set_result_callback(self, cb: ResultCallback | None) -> None:
        self._result_cb = cb

    def _status(self, message: str) -> None:
        logger.info(message)
        callback = self._status_cb
        if callback:
            try:
                callback(message)
            except Exception:
                logger.debug("Status callback failed", exc_info=True)

    def _set_state(self, state: SessionState) -> None:
        with self._lock:
            self._state = state
            self._stats = replace(self._stats, state=state)

    def refresh_devices(self) -> list[DeviceInfo]:
        devices = list_devices()
        with self._lock:
            self._device_indexes = {d.display_name: d.index for d in devices}
            for device in devices:
                self._device_indexes.setdefault(device.model_name, device.index)
        return devices

    def cache_devices(self, devices: list[DeviceInfo]) -> None:
        with self._lock:
            self._device_indexes = {d.display_name: d.index for d in devices}
            for device in devices:
                self._device_indexes.setdefault(device.model_name, device.index)

    def refresh_ffmpeg_sources(self, ffmpeg_path: str) -> list[str]:
        resolved = resolve_ffmpeg_path(ffmpeg_path)
        with self._lock:
            cached = self._source_cache.get(resolved)
        if cached is not None:
            return list(cached)
        capabilities = probe_ffmpeg_capabilities(resolved)
        sources = list_decklink_sources(resolved) if capabilities.has_decklink else []
        with self._lock:
            self._source_cache[resolved] = tuple(sources)
        return sources

    def cache_ffmpeg_sources(self, ffmpeg_path: str, sources: list[str]) -> None:
        with self._lock:
            self._source_cache[resolve_ffmpeg_path(ffmpeg_path)] = tuple(sources)

    def start_passthrough_async(
        self, config: AppConfig, *, device_index: int | None = None
    ) -> Future[bool]:
        return self._begin_async(config, record=False, device_index=device_index)

    def start_record_async(
        self, config: AppConfig, *, device_index: int | None = None
    ) -> Future[bool]:
        return self._begin_async(config, record=True, device_index=device_index)

    def start_passthrough(
        self, config: AppConfig, *, device_index: int | None = None
    ) -> None:
        self.start_passthrough_async(config, device_index=device_index).result()

    def start_record(
        self, config: AppConfig, *, device_index: int | None = None
    ) -> None:
        self.start_record_async(config, device_index=device_index).result()

    def _begin_async(
        self,
        config: AppConfig,
        *,
        record: bool,
        device_index: int | None,
    ) -> Future[bool]:
        with self._lock:
            if self._closed:
                raise RuntimeError("Capture session is closed")
            if self._state is not SessionState.IDLE:
                raise RuntimeError("Session already active; stop it first")
            self._generation += 1
            generation = self._generation
            self._stop_requested = False
            self._stop_reason = ""
            self._stop_future = None
            self._session_kind = SessionMode.RECORD if record else SessionMode.PASSTHROUGH
            self._last_result = None
            self._device = None
            self._encoder = None
            self._recorder = None
            self._audio_spool = None
            self._timecode_spool = None
            self._monitor_bridge = None
            self._monitor_result = None
            self._monitor_warnings = []
            self._prepared = None
            self._plan = None
            self._config = None
            self._capture_backend = ""
            self._toolchain = None
            self._capture_capabilities = None
            self._effective_qctools_mode = QCToolsMode.OFF
            self._effective_access_mode = "off"
            self._postprocess_results = []
            self._aux_cancel.clear()
            self._options_log_owned = False
            self._input_log_owned = False
            self._encoder_failure = ""
            self._encode_dead = False
            self._state = SessionState.STARTING
            self._stats = SessionStats(state=SessionState.STARTING)
        self._status("Starting recording…" if record else "Starting passthrough…")
        return self._control.submit(
            self._start_worker,
            replace(validate_config(config)),
            record,
            generation,
            device_index,
        )

    def _start_worker(
        self,
        config: AppConfig,
        record: bool,
        generation: int,
        device_index: int | None,
    ) -> bool:
        try:
            ffmpeg_path = resolve_ffmpeg_path(config.ffmpeg_path)
            if record and not self._is_runnable(ffmpeg_path):
                raise RuntimeError(f"FFmpeg executable is unavailable: {ffmpeg_path}")
            config.ffmpeg_path = ffmpeg_path
            self._ffmpeg_path = ffmpeg_path
            self._config = config
            self._check_cancelled(generation)

            if not record:
                device = self._resolve_com_device(config, device_index)
                self._start_com_passthrough(config, device, generation)
                return True

            self._status("Checking FFmpeg codec and container compatibility…")
            if not resolve_ffprobe_path(ffmpeg_path):
                raise RuntimeError(
                    "Capture validation requires ffprobe-ma or ffprobe, but no "
                    "runnable probe executable was found"
                )
            capabilities = probe_ffmpeg_capabilities(ffmpeg_path)
            self._capture_capabilities = capabilities
            self._toolchain = discover_toolchain(capture_ffmpeg_path=ffmpeg_path)
            self._preflight_auxiliary(config, capabilities, self._toolchain)
            simultaneous_access = bool(
                config.access_mp4 and capabilities.supports_access_mp4
            )
            if config.access_mp4 and not simultaneous_access:
                processing_ffmpeg = self._toolchain.processing_ffmpeg
                assert processing_ffmpeg is not None
                access_preflight = preflight_post_capture_access(
                    processing_ffmpeg,
                    capture_ffmpeg_path=ffmpeg_path,
                    container=config.container,
                    video_codec=config.video_codec,
                    audio_codec=config.audio_codec,
                    bit_depth=config.bit_depth,
                    display_mode=config.display_mode,
                    aspect_ratio=config.aspect_ratio,
                    audio_mapping=config.audio_mapping,
                    audio_track_channels=audio_layout_for_mapping(
                        config.audio_mapping
                    ).track_channels,
                )
                if not access_preflight.ok:
                    detail = access_preflight.message
                    if access_preflight.stderr:
                        detail += f"\n{access_preflight.stderr}"
                    raise RuntimeError(detail)
            preflight = preflight_encode_combination(
                ffmpeg_path,
                container=config.container,
                video_codec=config.video_codec,
                audio_codec=config.audio_codec,
                bit_depth=config.bit_depth,
                display_mode=config.display_mode,
                audio_mapping=config.audio_mapping,
                aspect_ratio=config.aspect_ratio,
                access_mp4=(config.access_mp4 and capabilities.supports_access_mp4),
                timecode_vtt=config.timecode_vtt,
            )
            if not preflight.ok:
                detail = preflight.message
                if preflight.stderr:
                    detail += f"\n{preflight.stderr}"
                raise RuntimeError(detail)
            self._check_cancelled(generation)

            identifier = config.identifier or datetime.now().strftime("%Y%m%d_%H%M%S")
            config.identifier = identifier
            prepared = prepare_capture(
                output_dir=Path(config.output_dir),
                log_dir=config.resolved_log_dir(),
                identifier=identifier,
                prefix=config.prefix,
                container=config.container,
                video_codec=config.video_codec,
                audio_codec=config.audio_codec,
                bit_depth=config.bit_depth,
                display_mode=config.display_mode,
                audio_mapping=config.audio_mapping,
                aspect_ratio=config.aspect_ratio,
                duration_seconds=config.duration_seconds,
                frame_md5=config.frame_md5,
                access_mp4=config.access_mp4,
                qctools_mode=config.qctools_mode,
                timecode_vtt=config.timecode_vtt,
                embed_logs=config.embed_logs,
            )
            self._prepared = prepared
            self._plan = prepared.plan
            self._validate_artifact_directories(prepared.artifacts)
            with self._lock:
                self._stats = replace(
                    self._stats, output_path=str(prepared.artifacts.final_path)
                )

            if capabilities.has_decklink:
                device_name = self._resolve_decklink_device_name(config, ffmpeg_path)
                self._start_direct_record(config, device_name, prepared, generation)
            else:
                device = self._resolve_com_device(config, device_index)
                self._start_com_record(config, device, prepared, generation)
            return True
        except _StartCancelled as exc:
            self._rollback_resources("cancelled_start")
            self._complete_start_failure(generation, exc, cancelled=True)
            return False
        except Exception as exc:  # noqa: BLE001 - transaction boundary
            logger.exception("Capture startup failed")
            self._rollback_resources("startup_failure")
            self._complete_start_failure(generation, exc, cancelled=False)
            return False

    @staticmethod
    def _preflight_auxiliary(
        config: AppConfig,
        capabilities: object,
        toolchain: ToolchainPaths,
    ) -> None:
        """Fail stale mandatory-tool selections before opening any artifact."""

        if config.qctools_mode is not QCToolsMode.OFF and not toolchain.qcli:
            raise RuntimeError(
                "QCTools was requested, but qcli.exe is unavailable. Install "
                "QCTools or turn QCTools reporting off."
            )
        if (
            config.qctools_mode is not QCToolsMode.OFF
            and not toolchain.qctools_graph_jpeg
        ):
            raise RuntimeError(
                "QCTools was requested, but this Qt installation cannot write "
                "JPEG graph images. Repair the PySide6 installation or turn "
                "QCTools reporting off."
            )
        if config.embed_logs and not toolchain.has_matroska_tools:
            raise RuntimeError(
                "Matroska log embedding requires both mkvpropedit.exe and "
                "mkvmerge.exe from MKVToolNix."
            )
        has_decklink = bool(getattr(capabilities, "has_decklink", False))
        simultaneous_access = has_decklink and bool(
            getattr(capabilities, "supports_access_mp4", False)
        )
        if config.access_mp4 and not simultaneous_access and not toolchain.has_access_encoder:
            raise RuntimeError(
                "Access MP4 requires an FFmpeg build with libx264, AAC, MP4, "
                "bwdif, and format support plus a matching ffprobe; no suitable "
                "processing toolchain was found."
            )
    @staticmethod
    def _is_runnable(path: str) -> bool:
        candidate = Path(path)
        return candidate.is_file() or shutil.which(path) is not None

    def _check_cancelled(self, generation: int) -> None:
        with self._lock:
            if generation != self._generation or self._stop_requested:
                raise _StartCancelled("Capture start was cancelled")

    def _resolve_decklink_device_name(
        self, config: AppConfig, ffmpeg_path: str
    ) -> str:
        sources = self.refresh_ffmpeg_sources(ffmpeg_path)
        if config.device_name:
            for source in sources:
                if source.casefold() == config.device_name.casefold():
                    return source
        if sources:
            chosen = sources[0]
            self._status(f"Using FFmpeg DeckLink device: {chosen}")
            return chosen
        if config.device_name:
            return config.device_name
        raise RuntimeError("FFmpeg reports DeckLink support but no input source was found")

    def _resolve_com_device(
        self, config: AppConfig, device_index: int | None
    ) -> DeviceInfo:
        index = device_index
        if index is None and config.device_name:
            with self._lock:
                index = self._device_indexes.get(config.device_name)
        if index is not None:
            device = find_device_by_index(index)
            if device is not None:
                return device
        devices = self.refresh_devices()
        if config.device_name:
            for device in devices:
                if config.device_name in (device.display_name, device.model_name):
                    return device
        if not devices:
            raise RuntimeError(
                "No DeckLink capture devices found. Install Blackmagic Desktop Video "
                "and connect a DeckLink device."
            )
        self._status(f"Using device: {devices[0].display_name}")
        return devices[0]

    @staticmethod
    def _validate_artifact_directories(artifacts: OutputArtifacts) -> None:
        directories = {
            artifacts.final_path.parent.resolve(),
            artifacts.input_log.parent.resolve(),
            artifacts.options_log.parent.resolve(),
            *(path.resolve() for path in artifacts.staging_directories()),
        }
        for directory in directories:
            directory.mkdir(parents=True, exist_ok=True)
            try:
                with tempfile.NamedTemporaryFile(
                    prefix=".vrecord-write-test-", dir=directory, delete=True
                ):
                    pass
            except OSError as exc:
                raise RuntimeError(f"Directory is not writable: {directory}: {exc}") from exc

    def _start_direct_record(
        self,
        config: AppConfig,
        device_name: str,
        prepared: PreparedCapture,
        generation: int,
    ) -> None:
        plan = prepared.plan
        artifacts = prepared.artifacts
        capture_plan = with_output_path(plan, artifacts.master_partial)
        self._capture_backend = "decklink"

        player_cmd = self._build_player_command(
            config,
            config.recording_view,
            plan=plan,
            window_title=f"vrecord record - {plan.output_path.name}",
        )
        stream_consumers: list[StreamConsumerSpec] = []
        if (
            config.qctools_mode is QCToolsMode.CONCURRENT
            and self._toolchain is not None
            and self._toolchain.qcli
            and artifacts.qctools_report_partial is not None
        ):
            self._effective_qctools_mode = QCToolsMode.CONCURRENT
            stream_consumers.append(
                StreamConsumerSpec(
                    name="qcli",
                    cmd=tuple(
                        build_qctools_command(
                            self._toolchain.qcli,
                            "-",
                            artifacts.qctools_report_partial,
                            audio_track=1,
                        )
                    ),
                )
            )
        else:
            self._effective_qctools_mode = config.qctools_mode

        simultaneous_access = bool(
            config.access_mp4
            and self._capture_capabilities is not None
            and getattr(self._capture_capabilities, "supports_access_mp4", False)
        )
        self._effective_access_mode = (
            "simultaneous"
            if simultaneous_access
            else ("after" if config.access_mp4 else "off")
        )
        self._write_options_log(config, artifacts.options_log)
        cmd, backend = build_record_command(
            ffmpeg_path=config.ffmpeg_path,
            plan=capture_plan,
            device_name=device_name,
            display_mode=config.display_mode,
            bit_depth=config.bit_depth,
            video_connection=config.video_connection,
            audio_connection=config.audio_connection,
            live_preview=bool(player_cmd or stream_consumers),
            # Capability probing selected this path already. Avoid a second,
            # potentially slow `ffmpeg -devices` probe during startup.
            prefer_decklink=True,
            access_mp4_partial=(
                artifacts.access_mp4_partial if simultaneous_access else None
            ),
            timecode_log_partial=(
                artifacts.timecode_log_partial if config.timecode_vtt else None
            ),
        )
        self._capture_backend = backend
        recorder = DirectFFmpegRecorder(
            cmd,
            player_cmd=player_cmd,
            log_path=artifacts.input_log,
            on_terminal=self._on_recorder_terminal,
            on_diagnostics=self._on_recorder_diagnostics,
            stream_consumers=stream_consumers,
            on_consumer_result=lambda result: self._on_stream_consumer_result(
                generation, result
            ),
            # Isolate every monitor process from the archival pipe, including
            # the ordinary unfiltered view.  A crashed ffplay must never feed
            # an EPIPE back into the preservation encode; a clean close is
            # handled by the consumer callback as a normal stop request.
            fanout_player=player_cmd is not None,
            generation=generation,
        )
        with self._lock:
            self._recorder = recorder
            self._stats = replace(
                self._stats,
                backend=backend,
                preview_external=player_cmd is not None,
                frame_size=f"{plan.width}x{plan.height}",
                pixel_format=plan.pix_fmt,
                signal=SignalStatus.UNKNOWN,
                monitor_status=("running" if player_cmd else "off"),
                effective_qctools_mode=(
                    self._effective_qctools_mode.value
                    if isinstance(self._effective_qctools_mode, QCToolsMode)
                    else str(self._effective_qctools_mode)
                ),
                effective_access_mode=self._effective_access_mode,
            )
        self._check_cancelled(generation)
        try:
            recorder.start()
        finally:
            self._input_log_owned = bool(getattr(recorder, "log_owned", False))
        self._check_cancelled(generation)
        self._set_state(SessionState.RECORDING)
        if player_cmd:
            self._status(
                f"Recording via DeckLink; video is in {Path(player_cmd[0]).name}, "
                f"not the in-app preview → {plan.output_path}"
            )
        else:
            self._status(
                f"Recording via DeckLink without live player → {plan.output_path}"
            )

    @staticmethod
    def _playback_value(value: PlaybackView | str) -> str:
        return value.value if isinstance(value, PlaybackView) else str(value)

    def _playback_context(
        self,
        config: AppConfig,
        *,
        plan: EncodePlan | None = None,
        audio_track_channels: tuple[int, ...] | None = None,
    ) -> PlaybackViewContext:
        mode = DISPLAY_MODES[config.display_mode]
        return PlaybackViewContext(
            width=plan.width if plan else mode.width,
            height=plan.height if plan else mode.height,
            fps=plan.fps if plan else mode.fps,
            field_order=mode.field_order,
            aspect_ratio=config.aspect_ratio,
            bit_depth=config.bit_depth,
            audio_track_channels=(
                audio_track_channels
                or (plan.audio_track_channels if plan else (2,))
            ),
            audio_mapping=config.audio_mapping,
            monitor_audio=config.monitor_audio,
            scope_signal_range=(
                config.scope_signal_range.value
                if hasattr(config.scope_signal_range, "value")
                else str(config.scope_signal_range)
            ),
            waveform_scale=(
                config.waveform_scale.value
                if hasattr(config.waveform_scale, "value")
                else str(config.waveform_scale)
            ),
        )

    def _build_player_command(
        self,
        config: AppConfig,
        view: PlaybackView | str,
        *,
        plan: EncodePlan | None = None,
        window_title: str,
        audio_track_channels: tuple[int, ...] | None = None,
    ) -> list[str] | None:
        selected = self._playback_value(view)
        if selected == PlaybackView.OFF.value:
            return None
        ffplay_path = resolve_ffplay_path(config.ffmpeg_path)
        if not ffplay_path:
            warning = f"{selected} playback unavailable: ffplay was not found"
            self._monitor_warnings.append(warning)
            self._status(f"Warning: {warning}; capture will continue without a player")
            return None
        context = self._playback_context(
            config,
            plan=plan,
            audio_track_channels=audio_track_channels,
        )
        if selected != PlaybackView.UNFILTERED.value:
            capabilities = probe_ffplay_filter_capabilities(ffplay_path)
            availability = playback_view_availability(
                capabilities, context
            )[selected]
            if not availability.available:
                warning = f"{selected} playback unavailable: {availability.reason}"
                self._monitor_warnings.append(warning)
                self._status(f"Warning: {warning}; capture will continue without a player")
                return None
        return build_ffplay_playback_command(
            ffplay_path,
            selected,
            context,
            window_title=window_title,
        )

    def _start_com_record(
        self,
        config: AppConfig,
        device_info: DeviceInfo,
        prepared: PreparedCapture,
        generation: int,
    ) -> None:
        plan = prepared.plan
        artifacts = prepared.artifacts
        self._capture_backend = "com+raw-pcm"
        self._effective_access_mode = "after" if getattr(config, "access_mp4", False) else "off"
        requested_qctools = getattr(config, "qctools_mode", QCToolsMode.OFF)
        self._effective_qctools_mode = (
            QCToolsMode.AFTER_RECORDING
            if requested_qctools is QCToolsMode.CONCURRENT
            else requested_qctools
        )
        self._write_options_log(config, artifacts.options_log)

        device = DeckLinkInputDevice(device_info)
        device.set_frame_callback(
            lambda frame, owner=device: self._on_frame(
                frame, generation=generation, device=owner
            )
        )
        device.set_status_callback(self._status)
        self._device = device
        audio_enabled = device.prepare_input(
            display_mode_label=config.display_mode,
            bit_depth=config.bit_depth,
            video_connection=config.video_connection,
            audio_connection=config.audio_connection,
            enable_format_detection=config.enable_format_detection,
            require_audio=True,
        )
        required_channels = self._required_input_channels(config.audio_mapping)
        if device.audio_channel_count < required_channels:
            raise RuntimeError(
                f"Selected audio mapping requires {required_channels} input channels, "
                f"but DeckLink enabled only {device.audio_channel_count}"
            )
        self._check_cancelled(generation)

        spool = AsyncPCMSpool(
            artifacts.audio_pcm,
            channels=device.audio_channel_count,
            sample_bytes=device.audio_sample_bytes,
        )
        self._audio_spool = spool
        spool.start()

        if config.timecode_vtt and artifacts.timecode_log_partial is not None:
            timecode_spool = AsyncTimecodeSpool(artifacts.timecode_log_partial)
            timecode_spool.start()
            self._timecode_spool = timecode_spool

        video_plan = build_video_only_plan(
            plan,
            artifacts.video_temp,
            frame_md5_path=artifacts.frame_md5,
        )
        encoder = FFmpegEncoder(
            ffmpeg_path=config.ffmpeg_path,
            plan=video_plan,
            audio_pipe_path=None,
            log_path=artifacts.input_log,
            apply_audio_filter=False,
            on_failed=lambda reason, stderr: self._on_encoder_failed(
                generation, reason, stderr
            ),
            on_ended=lambda code: self._on_encoder_ended(generation, code),
        )
        self._encoder = encoder
        try:
            encoder.start()
        finally:
            self._input_log_owned = bool(getattr(encoder, "log_owned", False))
        self._check_cancelled(generation)
        device.set_freeze_format(True)
        with self._lock:
            self._stats = replace(
                self._stats,
                backend=self._capture_backend,
                preview_external=False,
                frame_size=f"{plan.width}x{plan.height}",
                pixel_format=plan.pix_fmt,
                signal=SignalStatus.UNKNOWN,
                effective_qctools_mode=(
                    self._effective_qctools_mode.value
                    if isinstance(self._effective_qctools_mode, QCToolsMode)
                    else str(self._effective_qctools_mode)
                ),
                effective_access_mode=self._effective_access_mode,
            )
        self._set_state(SessionState.RECORDING)
        if audio_enabled is not None:
            self._start_com_monitor(
                config,
                generation=generation,
                plan=plan,
                audio_channels=(device.audio_channel_count if audio_enabled else 0),
                audio_sample_bytes=device.audio_sample_bytes,
                view=config.recording_view,
                window_title=f"vrecord record - {plan.output_path.name}",
            )
        # StartStreams may synchronously deliver the first callback.  All
        # queues and the accepting state must be ready before entering it.
        device.begin_streams()
        self._check_cancelled(generation)
        self._status(f"Recording via COM + raw PCM → {plan.output_path}")
        if config.duration_seconds > 0:
            timer = threading.Timer(
                config.duration_seconds,
                lambda: self._on_duration_elapsed(generation),
            )
            timer.daemon = True
            self._duration_timer = timer
            timer.start()

    def _start_com_passthrough(
        self, config: AppConfig, device_info: DeviceInfo, generation: int
    ) -> None:
        device = DeckLinkInputDevice(device_info)
        device.set_frame_callback(
            lambda frame, owner=device: self._on_frame(
                frame, generation=generation, device=owner
            )
        )
        device.set_status_callback(self._status)
        self._device = device
        audio_enabled = device.prepare_input(
            display_mode_label=config.display_mode,
            bit_depth=config.bit_depth,
            video_connection=config.video_connection,
            audio_connection=config.audio_connection,
            enable_format_detection=config.enable_format_detection,
            require_audio=False,
        )
        self._check_cancelled(generation)
        device.set_freeze_format(False)
        with self._lock:
            self._stats = replace(
                self._stats,
                backend="com-preview",
                preview_external=False,
                signal=SignalStatus.UNKNOWN,
            )
        self._set_state(SessionState.PASSTHROUGH)
        self._start_com_monitor(
            config,
            generation=generation,
            plan=None,
            audio_channels=(device.audio_channel_count if audio_enabled else 0),
            audio_sample_bytes=device.audio_sample_bytes,
            view=config.passthrough_view,
            window_title="vrecord passthrough",
        )
        # Preview callbacks can arrive synchronously from StartStreams.
        device.begin_streams()
        self._check_cancelled(generation)
        self._status("Passthrough preview is running")

    def _start_com_monitor(
        self,
        config: AppConfig,
        *,
        generation: int,
        plan: EncodePlan | None,
        audio_channels: int,
        audio_sample_bytes: int,
        view: PlaybackView | str,
        window_title: str,
    ) -> None:
        selected: PlaybackView | str = view
        if (
            audio_channels <= 0
            and self._playback_value(selected) == PlaybackView.AUDIO_VIDEO.value
        ):
            selected = PlaybackView.VISUAL
            warning = "Audio + Video monitoring was reduced to Visual because DeckLink audio is unavailable"
            self._monitor_warnings.append(warning)
            self._status(f"Warning: {warning}")
        track_channels = (
            plan.audio_track_channels
            if plan is not None
            else audio_layout_for_mapping(config.audio_mapping).track_channels
        )
        player_cmd = self._build_player_command(
            config,
            selected,
            plan=plan,
            window_title=window_title,
            audio_track_channels=track_channels,
        )
        if player_cmd is None:
            return
        mode = DISPLAY_MODES[config.display_mode]
        bridge = COMMonitorBridge(
            ffmpeg_path=config.ffmpeg_path,
            player_cmd=player_cmd,
            width=plan.width if plan else mode.width,
            height=plan.height if plan else mode.height,
            fps=plan.fps if plan else mode.fps,
            pix_fmt=(plan.pix_fmt if plan else (
                "v210" if config.bit_depth.startswith("10") else "uyvy422"
            )),
            audio_channels_in=audio_channels,
            audio_sample_fmt=("s16le" if audio_sample_bytes == 2 else "s32le"),
            audio_mapping=config.audio_mapping,
            aspect_ratio=config.aspect_ratio,
            on_player_exit=lambda code, tail: self._on_com_player_exit(
                generation, code, tail
            ),
            on_monitor_failure=lambda message: self._on_com_monitor_failure(
                generation, message
            ),
        )
        try:
            bridge.start()
        except Exception as exc:  # noqa: BLE001 - monitoring is non-archival
            warning = f"Could not start external playback monitor: {exc}"
            self._monitor_warnings.append(warning)
            self._status(f"Warning: {warning}; capture continues")
            return
        self._monitor_bridge = bridge
        with self._lock:
            self._stats = replace(
                self._stats,
                preview_external=True,
                monitor_status="running",
            )

    def _on_com_player_exit(
        self, generation: int, signed_code: int | None, stderr_tail: str
    ) -> None:
        with self._lock:
            if generation != self._generation or self._state not in {
                SessionState.PASSTHROUGH,
                SessionState.RECORDING,
            }:
                return
        if signed_code == 0:
            self._status("Playback window closed; stopping capture normallyâ€¦")
            self.stop_async(reason="player_exit")
            return
        tail = [line for line in stderr_tail.splitlines() if line.strip()]
        detail = tail[-1] if tail else f"exit {signed_code}"
        warning = f"Playback monitor crashed ({detail}); capture continues"
        self._monitor_warnings.append(warning)
        self._status(f"Warning: {warning}")

    def _on_com_monitor_failure(self, generation: int, message: str) -> None:
        with self._lock:
            if generation != self._generation or not self._state.active:
                return
        warning = f"{message}; capture continues without external monitoring"
        self._monitor_warnings.append(warning)
        self._status(f"Warning: {warning}")

    def _on_duration_elapsed(self, generation: int) -> None:
        """Stop only the recording that installed this duration timer."""

        with self._lock:
            if (
                generation != self._generation
                or generation in self._completed_generations
                or self._state is not SessionState.RECORDING
            ):
                return
            # Keep the generation check and transition to STOPPING atomic with
            # respect to a new start.  The lock is re-entrant.
            self.stop_async(reason="duration")

    @staticmethod
    def _required_input_channels(mapping: str) -> int:
        if "8 Channel" in mapping:
            return 8
        if mapping.startswith("2 Stereo") or "Channels 3 & 4" in mapping:
            return 4
        return 2

    def _on_stream_consumer_result(
        self, generation: int, result: StreamConsumerResult
    ) -> None:
        with self._lock:
            if (
                generation != self._generation
                or generation in self._completed_generations
            ):
                return
            active = self._state in {
                SessionState.STARTING,
                SessionState.RECORDING,
            }
        if result.name == "ffplay":
            with self._lock:
                self._stats = replace(
                    self._stats,
                    monitor_status=("closed" if result.succeeded else "warning"),
                    monitor_dropped_bytes=(
                        self._stats.monitor_dropped_bytes + result.dropped_bytes
                    ),
                )
            if not result.started:
                detail = result.start_error or "unknown process start error"
                warning = (
                    f"Playback monitor could not start ({detail}); recording continues"
                )
                self._monitor_warnings.append(warning)
                self._status(f"Warning: {warning}")
                return
            if result.ended_early and result.signed_exit_code == 0 and active:
                self._status("Playback window closed; stopping capture normallyâ€¦")
                self.stop_async(reason="player_exit")
                return
            if result.ended_early and active:
                detail = result.start_error or (
                    f"exit {result.signed_exit_code}"
                )
                warning = f"Playback monitor stopped ({detail}); recording continues"
                self._monitor_warnings.append(warning)
                self._status(f"Warning: {warning}")
            return

        if result.name == "qcli" and (
            not result.succeeded or result.ended_early or result.queue_overrun
        ):
            detail = result.start_error or (
                "queue overrun" if result.queue_overrun else f"exit {result.signed_exit_code}"
            )
            warning = (
                f"Concurrent QCTools stopped ({detail}); analysis will be retried "
                "from the validated master"
            )
            self._monitor_warnings.append(warning)
            self._status(f"Warning: {warning}")

    def _on_recorder_diagnostics(self, event: RecorderDiagnosticsEvent) -> None:
        with self._lock:
            recorder = self._recorder
            if (
                recorder is None
                or event.generation != self._generation
                or event.recorder_id != recorder.recorder_id
                or self._generation in self._completed_generations
            ):
                return
            diagnostic = event.diagnostics
            if diagnostic.signal_present is None:
                signal = (
                    SignalStatus.OK
                    if diagnostic.frame_count > 0
                    else SignalStatus.UNKNOWN
                )
            else:
                signal = (
                    SignalStatus.OK
                    if diagnostic.signal_present
                    else SignalStatus.NO_INPUT
                )
            self._stats = replace(
                self._stats,
                frames=diagnostic.frame_count,
                fps=diagnostic.fps,
                speed=(f"{diagnostic.speed:.2f}x" if diagnostic.speed is not None else ""),
                duplicate_frames=diagnostic.duplicated_frames,
                dropped_frames=(
                    diagnostic.dropped_output_frames
                    + diagnostic.decklink_frames_dropped
                ),
                input_buffer_overruns=diagnostic.buffer_overruns,
                signal=signal,
            )

    def _on_recorder_terminal(self, info: RecorderTerminalInfo) -> None:
        try:
            with self._lock:
                # _finalize_direct acquires this same lock before it can enter
                # FINALIZING.  Store the Future while still holding it so a
                # concurrent Stop/window-close can always link to the real
                # finalization instead of observing FINALIZING with no Future.
                future = self._control.submit(self._finalize_direct, info)
                if self._stop_future is None:
                    self._stop_future = future
        except RuntimeError:
            pass

    def _on_encoder_failed(self, generation: int, reason: str, stderr: str) -> None:
        tail = stderr.strip().splitlines()
        detail = tail[-1] if tail else ""
        with self._lock:
            if generation != self._generation:
                return
            self._encoder_failure = reason + (f" | {detail}" if detail else "")
        self._status(f"FFmpeg video encoder stopped: {self._encoder_failure}")

    def _on_encoder_ended(self, generation: int, code: int) -> None:
        with self._lock:
            if (
                generation != self._generation
                or generation in self._completed_generations
                or self._state not in (SessionState.STARTING, SessionState.RECORDING)
                or self._stop_requested
            ):
                return
        reason = "encoder_exit" if code == 0 else "encoder_failure"
        self.stop_async(reason=reason)

    def stop_async(self, *, reason: str = "user_stop") -> Future[SessionResult | None]:
        with self._lock:
            if self._closed:
                future: Future[SessionResult | None] = Future()
                future.set_result(self._last_result)
                return future
            if self._state is SessionState.IDLE:
                future = Future()
                future.set_result(self._last_result)
                return future
            if self._state is SessionState.FINALIZING:
                self._aux_cancel.set()
                if self._stop_future is not None:
                    self._status("Cancelling auxiliary finalizationâ€¦")
                    return self._stop_future
                future = Future()
                future.set_result(self._last_result)
                return future
            if self._stop_future is not None and not self._stop_future.done():
                return self._stop_future
            self._stop_requested = True
            self._stop_reason = reason
            generation = self._generation
            self._state = SessionState.STOPPING
            self._stats = replace(self._stats, state=SessionState.STOPPING)
            future = self._control.submit(self._stop_worker, generation, reason)
            self._stop_future = future
        self._status("Stopping capture…")
        return future

    def stop(self, *, reason: str = "user_stop") -> SessionResult | None:
        return self.stop_async(reason=reason).result()

    def _stop_worker(
        self, generation: int, reason: str
    ) -> SessionResult | None:
        with self._lock:
            if generation in self._completed_generations:
                return self._last_result
            kind = self._session_kind
            recorder = self._recorder

        self._cancel_duration_timer()
        if kind is SessionMode.PASSTHROUGH:
            self._release_device()
            self._stop_monitor_bridge()
            with self._lock:
                self._completed_generations.add(generation)
                self._session_kind = SessionMode.IDLE
                self._state = SessionState.IDLE
                self._stats = replace(
                    self._stats, state=SessionState.IDLE, signal=SignalStatus.UNKNOWN
                )
            self._status("Passthrough stopped")
            return None

        if recorder is not None:
            recorder.stop(reason=reason)
            info = recorder.terminal_info
            if info is None:
                info = recorder.wait(timeout=2)
            if info is None:
                result = SessionResult(
                    outcome=SessionOutcome.FAILURE,
                    message="Recording failed: FFmpeg did not return a terminal result",
                    output_path=self._artifact_path("final_path"),
                    input_log_path=self._owned_input_log_path(),
                    options_log_path=self._owned_options_log_path(),
                )
                return self._complete_result(generation, result)
            return self._finalize_direct(info)

        return self._finalize_com(generation, reason)

    def _finalize_direct(self, info: RecorderTerminalInfo) -> SessionResult | None:
        generation = int(info.generation) if isinstance(info.generation, int) else -1
        with self._lock:
            recorder = self._recorder
            if (
                generation != self._generation
                or generation in self._completed_generations
                or (recorder is not None and recorder.recorder_id != info.recorder_id)
            ):
                return self._last_result
        self._set_state(SessionState.FINALIZING)
        self._status("Finalizing and validating recording…")

        diagnostic = info.diagnostics
        warnings = self._diagnostic_warnings(diagnostic)
        artifacts = self._prepared.artifacts if self._prepared else None
        validation = self._validate_output(
            artifacts.master_partial if artifacts is not None else None
        )
        frame_report, frame_errors, frame_warnings, gaps, non_monotonic = (
            self._validate_frame_md5()
        )
        warnings.extend(validation.warnings)
        warnings.extend(frame_warnings)
        errors = list(validation.errors) + frame_errors
        if info.failed:
            errors.insert(0, info.failure_reason or "FFmpeg recording failed")

        master_published = False
        if not errors and artifacts is not None:
            try:
                publish_no_replace(artifacts.master_partial, artifacts.final_path)
                master_published = True
            except (FileExistsError, OSError) as exc:
                errors.append(f"Preservation master publication failed: {exc}")

        self._append_pre_embedding_capture_snapshot(
            raw_exit_code=info.raw_exit_code,
            signed_exit_code=info.signed_exit_code,
            output_size=validation.size,
            frames=diagnostic.frame_count,
            duplicate_frames=diagnostic.duplicated_frames,
            dropped_frames=(
                diagnostic.dropped_output_frames + diagnostic.decklink_frames_dropped
            ),
            input_buffer_overruns=diagnostic.buffer_overruns,
            frame_md5_gaps=gaps,
            frame_md5_non_monotonic=non_monotonic,
            validation_ok=validation.valid,
        )

        auxiliary = _AuxiliaryPipelineResult()
        ffplay_result = None
        if recorder is not None:
            ffplay_result = next(
                (
                    result
                    for result in getattr(recorder, "consumer_results", ())
                    if result.name == "ffplay"
                ),
                None,
            )
        if not errors:
            qcli_result = None
            if recorder is not None:
                qcli_result = next(
                    (
                        result
                        for result in getattr(recorder, "consumer_results", ())
                        if result.name == "qcli"
                    ),
                    None,
                )
            auxiliary = self._run_auxiliary_pipeline(
                concurrent_qcli=qcli_result
            )
            warnings.extend(auxiliary.warnings)
            errors.extend(auxiliary.errors)

        if errors:
            outcome = SessionOutcome.FAILURE
            message = f"Recording failed: {errors[0]}"
        elif warnings:
            outcome = SessionOutcome.WARNING
            message = f"Recording completed with warnings: {warnings[0]}"
        else:
            outcome = SessionOutcome.SUCCESS
            message = "Recording completed and validated"

        result = SessionResult(
            outcome=outcome,
            message=message,
            output_path=(
                artifacts.final_path
                if artifacts is not None and master_published
                else None
            ),
            input_log_path=self._owned_input_log_path(),
            options_log_path=self._owned_options_log_path(),
            frame_md5_path=artifacts.frame_md5 if artifacts else None,
            access_mp4_path=(
                artifacts.access_mp4
                if artifacts and artifacts.access_mp4 and artifacts.access_mp4.exists()
                else None
            ),
            qctools_report_path=(
                artifacts.qctools_report
                if artifacts and artifacts.qctools_report and artifacts.qctools_report.exists()
                else None
            ),
            qctools_xml_path=(
                artifacts.qctools_xml
                if artifacts and artifacts.qctools_xml and artifacts.qctools_xml.exists()
                else None
            ),
            qctools_graph_path=(
                artifacts.qctools_graph
                if artifacts
                and artifacts.qctools_graph
                and artifacts.qctools_graph.exists()
                else None
            ),
            timecode_log_path=(
                artifacts.timecode_log
                if artifacts and artifacts.timecode_log and artifacts.timecode_log.exists()
                else None
            ),
            timecode_vtt_path=(
                artifacts.timecode_vtt
                if artifacts and artifacts.timecode_vtt and artifacts.timecode_vtt.exists()
                else None
            ),
            logs_embedded=auxiliary.logs_embedded,
            effective_qctools_mode=(
                self._effective_qctools_mode.value
                if isinstance(self._effective_qctools_mode, QCToolsMode)
                else str(self._effective_qctools_mode)
            ),
            effective_access_mode=self._effective_access_mode,
            signed_exit_code=info.signed_exit_code,
            raw_exit_code=info.raw_exit_code,
            player_signed_exit_code=info.player_signed_exit_code,
            player_raw_exit_code=info.player_raw_exit_code,
            output_size=validation.size,
            frames=diagnostic.frame_count,
            duplicate_frames=diagnostic.duplicated_frames,
            dropped_frames=(
                diagnostic.dropped_output_frames + diagnostic.decklink_frames_dropped
            ),
            input_buffer_overruns=diagnostic.buffer_overruns,
            frame_md5_gaps=gaps,
            frame_md5_non_monotonic=non_monotonic,
            timecode_discontinuities=auxiliary.timecode_discontinuities,
            monitor_dropped_bytes=(
                ffplay_result.dropped_bytes if ffplay_result is not None else 0
            ),
            monitor_stderr_tail=(
                ffplay_result.stderr_tail if ffplay_result is not None else ""
            ),
            errors=tuple(errors),
            warnings=tuple(warnings),
            recovery_paths=(self._recovery_paths() if errors or auxiliary.warnings else ()),
            postprocess_results=auxiliary.stages,
        )
        del frame_report  # report is summarized into the immutable result/log
        return self._complete_result(generation, result)

    def _finalize_com(
        self, generation: int, reason: str
    ) -> SessionResult | None:
        self._set_state(SessionState.FINALIZING)
        self._status("Finalizing COM capture and remuxing raw audio…")
        self._release_device()
        self._stop_monitor_bridge()

        timecode_result = TimecodeSpoolResult(())
        timecode_spool = self._timecode_spool
        self._timecode_spool = None
        if timecode_spool is not None:
            timecode_result = timecode_spool.stop()

        spool_result = PCMSpoolResult(0, 0, 0, 0)
        spool = self._audio_spool
        self._audio_spool = None
        if spool is not None:
            spool_result = spool.stop()

        encoder = self._encoder
        self._encoder = None
        encoder_code = 0
        video_drops = 0
        if encoder is not None:
            video_drops = encoder.dropped_video_frames
            encoder.close_stdin(drain_timeout=2.0)
            encoder_code = encoder.wait_process(timeout=15.0)
        signed_code = normalize_windows_returncode(encoder_code) or 0

        errors: list[str] = []
        warnings: list[str] = []
        if self._encoder_failure:
            errors.append(self._encoder_failure)
        elif signed_code != 0:
            errors.append(f"FFmpeg video encoder exited with code {signed_code}")
        if spool_result.error:
            errors.append(f"Raw PCM spool failed: {spool_result.error}")
        if spool_result.sample_frames <= 0:
            errors.append("DeckLink produced no audio samples")
        if video_drops:
            warnings.append(f"COM video queue dropped {video_drops} frame(s)")
        if spool_result.dropped_packets:
            warnings.append(
                f"COM audio queue dropped {spool_result.dropped_packets} packet(s) "
                f"({spool_result.dropped_sample_frames} sample frames)"
            )
        if reason in {"encoder_exit", "encoder_failure"} and not errors:
            errors.append("Video encoder ended before capture was stopped")

        remux_result: RemuxResult | None = None
        if not errors:
            try:
                remux_result = self._remux_raw_pcm(spool)
                if not remux_result.succeeded:
                    detail = remux_result.error or (
                        f"FFmpeg exit {remux_result.signed_exit_code}"
                    )
                    errors.append(f"Remux failed: {detail}")
            except Exception as exc:  # noqa: BLE001 - preserve recovery artifacts
                logger.exception("COM fallback remux failed")
                remux_result = RemuxResult(None, None, str(exc))
                errors.append(f"Remux failed: {exc}")

        result_signed_code = signed_code
        result_raw_code: int | None = encoder_code
        if remux_result is not None and not remux_result.succeeded:
            # The remux is the process that failed.  Do not report the earlier
            # successful video-only encoder status as the terminal exit code.
            result_signed_code = remux_result.signed_exit_code
            result_raw_code = remux_result.raw_exit_code

        validation = self._validate_output() if not errors else ValidationResult(False, (), ())
        errors.extend(validation.errors)
        warnings.extend(validation.warnings)
        _, frame_errors, frame_warnings, gaps, non_monotonic = self._validate_frame_md5()
        errors.extend(frame_errors)
        warnings.extend(frame_warnings)

        with self._lock:
            capture_stats = self._stats
        self._append_pre_embedding_capture_snapshot(
            raw_exit_code=result_raw_code,
            signed_exit_code=result_signed_code,
            output_size=validation.size,
            frames=capture_stats.frames,
            duplicate_frames=capture_stats.duplicate_frames,
            dropped_frames=capture_stats.dropped_frames,
            input_buffer_overruns=capture_stats.input_buffer_overruns,
            video_queue_overruns=video_drops,
            audio_queue_overruns=spool_result.dropped_packets,
            frame_md5_gaps=gaps,
            frame_md5_non_monotonic=non_monotonic,
            validation_ok=validation.valid,
            remux_raw_exit_code=(remux_result.raw_exit_code if remux_result else None),
            remux_signed_exit_code=(
                remux_result.signed_exit_code if remux_result else None
            ),
        )

        auxiliary = _AuxiliaryPipelineResult()
        if not errors:
            auxiliary = self._run_auxiliary_pipeline(
                com_timecode=timecode_result
            )
            warnings.extend(auxiliary.warnings)
            errors.extend(auxiliary.errors)

        cleanup_warnings: list[str] = []
        if not errors:
            cleanup_warnings = self._cleanup_com_intermediates()
            warnings.extend(cleanup_warnings)

        if errors:
            outcome = SessionOutcome.FAILURE
            message = f"Recording failed; recovery files retained: {errors[0]}"
        elif warnings:
            outcome = SessionOutcome.WARNING
            message = f"Recording completed with warnings: {warnings[0]}"
        else:
            outcome = SessionOutcome.SUCCESS
            message = "Recording completed and validated"

        artifacts = self._prepared.artifacts if self._prepared else None
        with self._lock:
            stats = self._stats
            self._stats = replace(
                stats,
                video_queue_overruns=video_drops,
                audio_queue_overruns=spool_result.dropped_packets,
            )
        result = SessionResult(
            outcome=outcome,
            message=message,
            output_path=artifacts.final_path if artifacts else None,
            input_log_path=self._owned_input_log_path(),
            options_log_path=self._owned_options_log_path(),
            frame_md5_path=artifacts.frame_md5 if artifacts else None,
            access_mp4_path=(
                artifacts.access_mp4
                if artifacts and artifacts.access_mp4 and artifacts.access_mp4.exists()
                else None
            ),
            qctools_report_path=(
                artifacts.qctools_report
                if artifacts and artifacts.qctools_report and artifacts.qctools_report.exists()
                else None
            ),
            qctools_xml_path=(
                artifacts.qctools_xml
                if artifacts and artifacts.qctools_xml and artifacts.qctools_xml.exists()
                else None
            ),
            qctools_graph_path=(
                artifacts.qctools_graph
                if artifacts
                and artifacts.qctools_graph
                and artifacts.qctools_graph.exists()
                else None
            ),
            timecode_log_path=(
                artifacts.timecode_log
                if artifacts and artifacts.timecode_log and artifacts.timecode_log.exists()
                else None
            ),
            timecode_vtt_path=(
                artifacts.timecode_vtt
                if artifacts and artifacts.timecode_vtt and artifacts.timecode_vtt.exists()
                else None
            ),
            logs_embedded=auxiliary.logs_embedded,
            effective_qctools_mode=(
                self._effective_qctools_mode.value
                if isinstance(self._effective_qctools_mode, QCToolsMode)
                else str(self._effective_qctools_mode)
            ),
            effective_access_mode=self._effective_access_mode,
            signed_exit_code=result_signed_code,
            raw_exit_code=result_raw_code,
            output_size=validation.size,
            frames=stats.frames,
            dropped_frames=stats.dropped_frames,
            video_queue_overruns=video_drops,
            audio_queue_overruns=spool_result.dropped_packets,
            audio_sample_format=(spool.sample_format if spool else ""),
            audio_sample_rate=(spool.sample_rate if spool else 0),
            audio_input_channels=(spool.channels if spool else 0),
            audio_sample_frames=spool_result.sample_frames,
            frame_md5_gaps=gaps,
            frame_md5_non_monotonic=non_monotonic,
            timecode_discontinuities=auxiliary.timecode_discontinuities,
            monitor_video_drops=(
                self._monitor_result.video_queue_drops if self._monitor_result else 0
            ),
            monitor_audio_drops=(
                self._monitor_result.audio_queue_drops if self._monitor_result else 0
            ),
            monitor_stderr_tail=(
                self._monitor_result.stderr_tail if self._monitor_result else ""
            ),
            monitor_dropped_bytes=0,
            errors=tuple(errors),
            warnings=tuple(warnings),
            recovery_paths=(
                self._recovery_paths()
                if errors or auxiliary.warnings or cleanup_warnings
                else ()
            ),
            remux_signed_exit_code=(
                remux_result.signed_exit_code if remux_result else None
            ),
            remux_raw_exit_code=(remux_result.raw_exit_code if remux_result else None),
            postprocess_results=auxiliary.stages,
        )
        return self._complete_result(generation, result)

    def _remux_raw_pcm(self, spool: AsyncPCMSpool | None) -> RemuxResult:
        if spool is None or self._prepared is None or self._plan is None:
            raise RuntimeError("Raw PCM remux resources are unavailable")
        artifacts = self._prepared.artifacts
        plan = self._plan
        cmd = [
            self._ffmpeg_path,
            "-hide_banner",
            "-n",
            "-i",
            str(artifacts.video_temp),
            "-f",
            spool.sample_format,
            "-ar",
            str(spool.sample_rate),
            "-ac",
            str(spool.channels),
            "-i",
            str(artifacts.audio_pcm),
        ]
        if plan.audio_filter_complex:
            graph = plan.audio_filter_complex.replace("0:a:0", "1:a:0")
            cmd += ["-filter_complex", graph, "-map", "0:v:0"]
            for label in plan.audio_map_labels:
                cmd += ["-map", label]
        else:
            cmd += ["-map", "0:v:0", "-map", "1:a:0"]
        cmd += ["-c:v", "copy"]
        cmd += self._remux_audio_args(plan.audio_codec_args)
        cmd += ["-shortest"]
        if plan.mux_format == "mov":
            cmd += ["-movflags", "write_colr"]
        cmd += ["-f", plan.mux_format, str(artifacts.final_path)]

        self._append_input_log("\nRemux command:\n" + " ".join(cmd) + "\n\n")
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True)
        except OSError as exc:
            self._append_input_log(f"[remux start failure]\n{exc}\n")
            return RemuxResult(None, None, str(exc))
        if proc.stdout:
            self._append_input_log("[remux stdout]\n" + proc.stdout)
        if proc.stderr:
            self._append_input_log("[remux stderr]\n" + proc.stderr)
        signed = normalize_windows_returncode(proc.returncode)
        if signed != 0:
            tail = [line for line in (proc.stderr or "").splitlines() if line.strip()]
            detail = tail[-1] if tail else f"FFmpeg exit {signed}"
            return RemuxResult(proc.returncode, signed, detail)
        return RemuxResult(proc.returncode, signed)

    @staticmethod
    def _remux_audio_args(args: tuple[str, ...]) -> list[str]:
        result: list[str] = []
        index = 0
        while index < len(args):
            if args[index] == "-rf64":
                index += 2
                continue
            result.append(args[index])
            index += 1
        return result or ["-c:a", "pcm_s24le"]

    def _validate_output(self, path: Path | None = None) -> ValidationResult:
        if self._prepared is None or self._plan is None or self._config is None:
            return ValidationResult(False, ("Capture validation context is missing",), ())
        probe = resolve_ffprobe_path(self._ffmpeg_path)
        if not probe:
            return ValidationResult(False, ("ffprobe-ma/ffprobe is unavailable",), ())
        mode = DISPLAY_MODES[self._config.display_mode]
        expected_field = {
            "tt": "tff",
            "bb": "bff",
            "progressive": "progressive",
        }[mode.field_order]
        expected_height = self._plan.height
        if self._config.display_mode == "NTSC" and self._config.video_codec == "h264":
            expected_height = 480
        return verify_output(
            probe,
            path or self._prepared.artifacts.final_path,
            video_codec=self._config.video_codec,
            bit_depth=self._config.bit_depth,
            audio_codec=self._config.audio_codec,
            width=self._plan.width,
            height=expected_height,
            frame_rate=self._plan.fps,
            display_aspect_ratio=self._config.aspect_ratio,
            field_order=expected_field,
            color_primaries=mode.color_primaries,
            color_transfer=mode.color_trc,
            color_space=mode.colorspace,
            color_range="tv",
            expected_audio_channels=self._plan.audio_track_channels,
        )

    def _validate_frame_md5(
        self,
    ) -> tuple[FrameMD5Report | None, list[str], list[str], int, int]:
        if self._config is None or not self._config.frame_md5:
            return None, [], [], 0, 0
        path = self._artifact_path("frame_md5")
        if path is None or not path.is_file() or path.stat().st_size <= 0:
            return None, ["FrameMD5 sidecar is missing or empty"], [], 0, 0
        try:
            report = parse_framemd5_file(path)
        except (OSError, ValueError) as exc:
            return None, [f"FrameMD5 validation failed: {exc}"], [], 0, 0
        if not report.entries:
            return report, ["FrameMD5 contains no frame entries"], [], 0, 0
        discontinuities = report.discontinuities
        non_monotonic = 0
        for item in discontinuities:
            if item.actual_pts <= item.previous_pts:
                non_monotonic += 1
        gaps = len(discontinuities) - non_monotonic
        warnings: list[str] = []
        if gaps:
            warnings.append(f"FrameMD5 reports {gaps} timestamp gap(s)")
        if non_monotonic:
            warnings.append(
                f"FrameMD5 reports {non_monotonic} non-monotonic timestamp(s)"
            )
        return report, [], warnings, gaps, non_monotonic

    def _set_postprocess_status(
        self, stage: PostProcessStage, progress: str
    ) -> None:
        with self._lock:
            self._stats = replace(
                self._stats,
                postprocess_stage=stage.value,
                postprocess_progress=progress,
                effective_qctools_mode=(
                    self._effective_qctools_mode.value
                    if isinstance(self._effective_qctools_mode, QCToolsMode)
                    else str(self._effective_qctools_mode)
                ),
                effective_access_mode=self._effective_access_mode,
            )
        self._status(progress)

    def _run_aux_command(
        self,
        command: list[str],
        *,
        stage: PostProcessStage,
        timeout: float | None = None,
    ):
        self._append_input_log(
            f"\n[{stage.value}] command:\n" + " ".join(command) + "\n"
        )
        result = run_cancellable(
            command,
            cancel_event=self._aux_cancel,
            timeout=timeout,
        )
        if result.stdout:
            self._append_input_log(f"[{stage.value} stdout]\n{result.stdout}\n")
        if result.stderr:
            self._append_input_log(f"[{stage.value} stderr]\n{result.stderr}\n")
        return result

    @staticmethod
    def _stderr_tail(text: str, *, chars: int = 65_536) -> str:
        return (text or "")[-chars:]

    def _finalize_timecode_stage(
        self,
        supplied_entries: tuple[TimecodeEntry, ...] | None = None,
        *,
        spool_error: str = "",
        spool_drops: int = 0,
    ) -> tuple[PostProcessStageResult, list[str], int]:
        assert self._config is not None and self._prepared is not None
        artifacts = self._prepared.artifacts
        final_log = artifacts.timecode_log
        partial_log = artifacts.timecode_log_partial
        final_vtt = artifacts.timecode_vtt
        partial_vtt = artifacts.timecode_vtt_partial
        started = time.monotonic()
        self._set_postprocess_status(
            PostProcessStage.TIMECODE, "Finalizing frame timecode sidecarsâ€¦"
        )
        warnings: list[str] = []
        if spool_error:
            message = f"Timecode writer failed: {spool_error}"
            return (
                PostProcessStageResult(
                    PostProcessStage.TIMECODE,
                    PostProcessStatus.WARNING,
                    message,
                    output_paths=tuple(
                        path for path in (partial_log, partial_vtt) if path and path.exists()
                    ),
                    duration_seconds=time.monotonic() - started,
                ),
                [message],
                0,
            )
        try:
            if supplied_entries is None:
                if partial_log is None or not partial_log.is_file():
                    entries: tuple[TimecodeEntry, ...] = ()
                    parse_issues = 0
                else:
                    report = parse_ffmpeg_timecode_log_file(partial_log)
                    entries = tuple(report.timecode_entries)
                    parse_issues = len(report.issues)
            else:
                entries = tuple(entry for entry in supplied_entries if entry.timecodes)
                parse_issues = 0
        except Exception as exc:  # noqa: BLE001 - preserve raw partial for recovery
            message = f"Timecode sidecar parsing failed: {exc}"
            return (
                PostProcessStageResult(
                    PostProcessStage.TIMECODE,
                    PostProcessStatus.WARNING,
                    message,
                    output_paths=tuple(
                        path for path in (partial_log, partial_vtt) if path and path.exists()
                    ),
                    duration_seconds=time.monotonic() - started,
                ),
                [message],
                0,
            )

        if not entries:
            for path in (partial_log, partial_vtt):
                if path is not None:
                    try:
                        path.unlink(missing_ok=True)
                    except OSError:
                        pass
            message = "No DeckLink timecode was present; no empty sidecars were published"
            return (
                PostProcessStageResult(
                    PostProcessStage.TIMECODE,
                    PostProcessStatus.WARNING,
                    message,
                    duration_seconds=time.monotonic() - started,
                ),
                [message],
                0,
            )

        try:
            assert (
                final_log is not None
                and partial_log is not None
                and final_vtt is not None
                and partial_vtt is not None
            )
            write_timecode_log(partial_log, entries)
            published_vtt = write_fadgi_timecode_vtt(
                partial_vtt,
                entries,
                frame_rate=self._plan.fps if self._plan else DISPLAY_MODES[self._config.display_mode].fps,
                media_identifier=self._config.identifier or artifacts.final_path.stem,
                originating_file=artifacts.final_path,
                technician=self._config.technician or "vrecord-windows",
                video_input=self._config.video_connection,
                audio_input=self._config.audio_connection,
            )
            if not published_vtt:
                raise ValueError("WebVTT generator found no usable timecode")
            if self._aux_cancel.is_set():
                message = "Timecode sidecar finalization was cancelled; partial files were retained"
                return (
                    PostProcessStageResult(
                        PostProcessStage.TIMECODE,
                        PostProcessStatus.CANCELLED,
                        message,
                        output_paths=tuple(
                            path for path in (partial_log, partial_vtt) if path.exists()
                        ),
                        duration_seconds=time.monotonic() - started,
                    ),
                    [message],
                    0,
                )
            publish_no_replace(partial_log, final_log)
            if self._aux_cancel.is_set():
                message = "Timecode WebVTT publication was cancelled; generated files were retained"
                return (
                    PostProcessStageResult(
                        PostProcessStage.TIMECODE,
                        PostProcessStatus.CANCELLED,
                        message,
                        output_paths=tuple(
                            path
                            for path in (final_log, partial_vtt)
                            if path.exists()
                        ),
                        duration_seconds=time.monotonic() - started,
                    ),
                    [message],
                    0,
                )
            publish_no_replace(partial_vtt, final_vtt)
        except Exception as exc:  # noqa: BLE001 - retain partials on publication error
            message = f"Timecode sidecar publication failed: {exc}"
            return (
                PostProcessStageResult(
                    PostProcessStage.TIMECODE,
                    PostProcessStatus.WARNING,
                    message,
                    output_paths=tuple(
                        path
                        for path in (final_log, partial_log, final_vtt, partial_vtt)
                        if path is not None and path.exists()
                    ),
                    duration_seconds=time.monotonic() - started,
                ),
                [message],
                0,
            )

        discontinuities = find_timecode_discontinuities(
            entries,
            frame_rate=self._plan.fps if self._plan else DISPLAY_MODES[self._config.display_mode].fps,
        )
        if parse_issues:
            warnings.append(
                f"Timecode metadata contained {parse_issues} unrecognized line(s)"
            )
        if spool_drops:
            warnings.append(f"Timecode writer dropped {spool_drops} frame record(s)")
        if discontinuities:
            warnings.append(
                f"Tape timecode contains {len(discontinuities)} discontinuity/discontinuities"
            )
        message = f"Published {len(entries)} frame timecode record(s) and WebVTT"
        return (
            PostProcessStageResult(
                PostProcessStage.TIMECODE,
                PostProcessStatus.SUCCESS,
                message,
                output_paths=(final_log, final_vtt),
                duration_seconds=time.monotonic() - started,
            ),
            warnings,
            len(discontinuities),
        )

    def _finalize_qctools_stage(
        self,
        concurrent_result: StreamConsumerResult | None,
    ) -> tuple[PostProcessStageResult, list[str]]:
        assert self._config is not None and self._prepared is not None
        artifacts = self._prepared.artifacts
        report = artifacts.qctools_report
        partial = artifacts.qctools_report_partial
        xml = artifacts.qctools_xml
        xml_partial = artifacts.qctools_xml_partial
        graph = artifacts.qctools_graph
        graph_partial = artifacts.qctools_graph_partial
        toolchain = self._toolchain
        started = time.monotonic()
        self._set_postprocess_status(
            PostProcessStage.QCTOOLS, "Validating or generating QCTools reportâ€¦"
        )
        if (
            report is None
            or partial is None
            or xml is None
            or xml_partial is None
            or graph is None
            or graph_partial is None
            or toolchain is None
            or not toolchain.qcli
        ):
            message = "QCTools processing context is unavailable"
            return (
                PostProcessStageResult(
                    PostProcessStage.QCTOOLS,
                    PostProcessStatus.WARNING,
                    message,
                    duration_seconds=time.monotonic() - started,
                ),
                [message],
            )

        ffprobe = toolchain.processing_ffprobe or resolve_ffprobe_path(self._ffmpeg_path)
        validation = validate_qctools_report(partial, ffprobe_path=ffprobe) if partial.exists() else None
        concurrent_valid = bool(
            concurrent_result is not None
            and concurrent_result.succeeded
            and not concurrent_result.ended_early
            and validation is not None
            and validation.valid
        )
        command: list[str] = []
        process_result = None
        if not concurrent_valid:
            if self._config.qctools_mode is QCToolsMode.CONCURRENT:
                self._effective_qctools_mode = QCToolsMode.AFTER_RECORDING
                with self._lock:
                    self._stats = replace(
                        self._stats,
                        effective_qctools_mode=QCToolsMode.AFTER_RECORDING.value,
                    )
            if partial.exists():
                concurrent_owned = bool(
                    concurrent_result is not None and concurrent_result.started
                )
                if not concurrent_owned:
                    message = (
                        "QCTools staging path appeared after preflight; refusing "
                        f"to overwrite: {partial}"
                    )
                    return (
                        PostProcessStageResult(
                            PostProcessStage.QCTOOLS,
                            PostProcessStatus.WARNING,
                            message,
                            output_paths=(partial,),
                            duration_seconds=time.monotonic() - started,
                        ),
                        [message],
                    )
                try:
                    partial.unlink()
                except OSError as exc:
                    message = f"Could not clear invalid concurrent QCTools report: {exc}"
                    return (
                        PostProcessStageResult(
                            PostProcessStage.QCTOOLS,
                            PostProcessStatus.WARNING,
                            message,
                            output_paths=(partial,),
                            duration_seconds=time.monotonic() - started,
                        ),
                        [message],
                    )
            command = build_qctools_command(
                toolchain.qcli,
                artifacts.final_path,
                partial,
                audio_track=1,
            )
            process_result = self._run_aux_command(
                command,
                stage=PostProcessStage.QCTOOLS,
            )
            if process_result.cancelled:
                message = "QCTools analysis was cancelled; partial diagnostics were retained"
                return (
                    PostProcessStageResult(
                        PostProcessStage.QCTOOLS,
                        PostProcessStatus.CANCELLED,
                        message,
                        output_paths=((partial,) if partial.exists() else ()),
                        command=tuple(command),
                        raw_exit_code=process_result.raw_exit_code,
                        signed_exit_code=process_result.signed_exit_code,
                        stderr_tail=self._stderr_tail(process_result.stderr),
                        duration_seconds=process_result.duration_seconds,
                    ),
                    [message],
                )
            if not process_result.succeeded:
                detail = process_result.stderr.strip().splitlines()
                message = "QCTools analysis failed" + (f": {detail[-1]}" if detail else "")
                return (
                    PostProcessStageResult(
                        PostProcessStage.QCTOOLS,
                        PostProcessStatus.WARNING,
                        message,
                        output_paths=((partial,) if partial.exists() else ()),
                        command=tuple(command),
                        raw_exit_code=process_result.raw_exit_code,
                        signed_exit_code=process_result.signed_exit_code,
                        stderr_tail=self._stderr_tail(process_result.stderr),
                        duration_seconds=process_result.duration_seconds,
                    ),
                    [message],
                )
            validation = validate_qctools_report(partial, ffprobe_path=ffprobe)

        if validation is None or not validation.valid:
            detail = validation.errors[0] if validation and validation.errors else "invalid report"
            message = f"QCTools report validation failed: {detail}"
            return (
                PostProcessStageResult(
                    PostProcessStage.QCTOOLS,
                    PostProcessStatus.WARNING,
                    message,
                    output_paths=((partial,) if partial.exists() else ()),
                    command=tuple(command),
                    raw_exit_code=(process_result.raw_exit_code if process_result else None),
                    signed_exit_code=(process_result.signed_exit_code if process_result else None),
                    stderr_tail=self._stderr_tail(process_result.stderr if process_result else ""),
                    duration_seconds=time.monotonic() - started,
                ),
                [message],
            )

        if self._aux_cancel.is_set():
            message = "QCTools finalization was cancelled; partial report was retained"
            return (
                PostProcessStageResult(
                    PostProcessStage.QCTOOLS,
                    PostProcessStatus.CANCELLED,
                    message,
                    output_paths=((partial,) if partial.exists() else ()),
                    command=tuple(command),
                    duration_seconds=time.monotonic() - started,
                ),
                [message],
            )
        try:
            publish_no_replace(partial, report)
        except (FileExistsError, OSError) as exc:
            message = f"QCTools report publication failed: {exc}"
            return (
                PostProcessStageResult(
                    PostProcessStage.QCTOOLS,
                    PostProcessStatus.WARNING,
                    message,
                    output_paths=tuple(
                        path for path in (partial, report) if path.exists()
                    ),
                    command=tuple(command),
                    duration_seconds=time.monotonic() - started,
                ),
                [message],
            )
        if self._aux_cancel.is_set():
            message = "QCTools XML extraction was cancelled; validated report was retained"
            return (
                PostProcessStageResult(
                    PostProcessStage.QCTOOLS,
                    PostProcessStatus.CANCELLED,
                    message,
                    output_paths=(report,),
                    command=tuple(command),
                    duration_seconds=time.monotonic() - started,
                ),
                [message],
            )
        extract_command = build_qctools_xml_extract_command(
            self._ffmpeg_path, report, xml_partial
        )
        extract = self._run_aux_command(
            extract_command,
            stage=PostProcessStage.QCTOOLS,
            timeout=60,
        )
        if extract.cancelled:
            message = "QCTools XML extraction was cancelled; partial diagnostics were retained"
            return (
                PostProcessStageResult(
                    PostProcessStage.QCTOOLS,
                    PostProcessStatus.CANCELLED,
                    message,
                    output_paths=tuple(
                        path for path in (report, xml_partial) if path.exists()
                    ),
                    command=tuple(extract_command),
                    raw_exit_code=extract.raw_exit_code,
                    signed_exit_code=extract.signed_exit_code,
                    stderr_tail=self._stderr_tail(extract.stderr),
                    duration_seconds=time.monotonic() - started,
                ),
                [message],
            )
        if not extract.succeeded:
            message = "QCTools XML attachment extraction failed"
            return (
                PostProcessStageResult(
                    PostProcessStage.QCTOOLS,
                    PostProcessStatus.WARNING,
                    message,
                    output_paths=tuple(
                        path for path in (report, xml_partial) if path.exists()
                    ),
                    command=tuple(extract_command),
                    raw_exit_code=extract.raw_exit_code,
                    signed_exit_code=extract.signed_exit_code,
                    stderr_tail=self._stderr_tail(extract.stderr),
                    duration_seconds=time.monotonic() - started,
                ),
                [message],
            )
        xml_validation = validate_qctools_xml(
            xml_partial, bit_depth=self._config.bit_depth
        )
        if not xml_validation.valid:
            message = f"QCTools XML validation failed: {xml_validation.errors[0]}"
            return (
                PostProcessStageResult(
                    PostProcessStage.QCTOOLS,
                    PostProcessStatus.WARNING,
                    message,
                    output_paths=(report, xml_partial),
                    duration_seconds=time.monotonic() - started,
                ),
                [message],
            )
        if self._aux_cancel.is_set():
            message = "QCTools XML publication was cancelled; partial XML was retained"
            return (
                PostProcessStageResult(
                    PostProcessStage.QCTOOLS,
                    PostProcessStatus.CANCELLED,
                    message,
                    output_paths=(report, xml_partial),
                    duration_seconds=time.monotonic() - started,
                ),
                [message],
            )
        try:
            publish_no_replace(xml_partial, xml)
        except (FileExistsError, OSError) as exc:
            message = f"QCTools XML publication failed: {exc}"
            return (
                PostProcessStageResult(
                    PostProcessStage.QCTOOLS,
                    PostProcessStatus.WARNING,
                    message,
                    output_paths=tuple(
                        path for path in (report, xml_partial, xml) if path.exists()
                    ),
                    duration_seconds=time.monotonic() - started,
                ),
                [message],
            )
        self._set_postprocess_status(
            PostProcessStage.QCTOOLS,
            "Generating QCTools QC graph image…",
        )
        graph_started = time.monotonic()
        try:
            graph_result = generate_qctools_graph_image(
                xml,
                graph_partial,
                title=artifacts.final_path.stem,
                fallback_bit_depth=self._config.bit_depth,
                cancel_event=self._aux_cancel,
            )
        except QCToolsGraphCancelled:
            message = (
                "QCTools graph generation was cancelled; validated report and "
                "compressed XML were retained"
            )
            return (
                PostProcessStageResult(
                    PostProcessStage.QCTOOLS,
                    PostProcessStatus.CANCELLED,
                    message,
                    output_paths=tuple(
                        path for path in (report, xml, graph_partial) if path.exists()
                    ),
                    duration_seconds=time.monotonic() - started,
                ),
                [message],
            )
        except Exception as exc:  # noqa: BLE001 - optional graph boundary
            message = f"QCTools QC graph generation failed: {exc}"
            return (
                PostProcessStageResult(
                    PostProcessStage.QCTOOLS,
                    PostProcessStatus.WARNING,
                    message,
                    output_paths=tuple(
                        path for path in (report, xml, graph_partial) if path.exists()
                    ),
                    duration_seconds=time.monotonic() - started,
                ),
                [message],
            )
        graph_duration = time.monotonic() - graph_started
        if self._aux_cancel.is_set():
            message = (
                "QCTools graph publication was cancelled; validated report, "
                "compressed XML, and staged JPEG were retained"
            )
            return (
                PostProcessStageResult(
                    PostProcessStage.QCTOOLS,
                    PostProcessStatus.CANCELLED,
                    message,
                    output_paths=(report, xml, graph_partial),
                    duration_seconds=time.monotonic() - started,
                ),
                [message],
            )
        try:
            publish_no_replace(graph_partial, graph)
        except (FileExistsError, OSError) as exc:
            message = f"QCTools QC graph publication failed: {exc}"
            return (
                PostProcessStageResult(
                    PostProcessStage.QCTOOLS,
                    PostProcessStatus.WARNING,
                    message,
                    output_paths=tuple(
                        path for path in (report, xml, graph_partial, graph) if path.exists()
                    ),
                    duration_seconds=time.monotonic() - started,
                ),
                [message],
            )
        mode = "concurrent" if concurrent_valid else "after recording"
        message = (
            "QCTools report, compressed XML, and QC graph JPEG validated "
            f"({mode}; first delivery audio stream; graph render "
            f"{graph_duration:.3f}s; {graph_result.source_points} metric samples)"
        )
        return (
            PostProcessStageResult(
                PostProcessStage.QCTOOLS,
                PostProcessStatus.SUCCESS,
                message,
                output_paths=(report, xml, graph),
                command=tuple(command),
                raw_exit_code=(process_result.raw_exit_code if process_result else concurrent_result.raw_exit_code if concurrent_result else None),
                signed_exit_code=(process_result.signed_exit_code if process_result else concurrent_result.signed_exit_code if concurrent_result else None),
                stderr_tail=self._stderr_tail(process_result.stderr if process_result else concurrent_result.stderr_tail if concurrent_result else ""),
                duration_seconds=time.monotonic() - started,
            ),
            list(xml_validation.warnings) + list(graph_result.warnings),
        )

    def _finalize_access_stage(
        self,
    ) -> tuple[PostProcessStageResult, list[str]]:
        assert self._config is not None and self._prepared is not None and self._plan is not None
        artifacts = self._prepared.artifacts
        final_path = artifacts.access_mp4
        partial = artifacts.access_mp4_partial
        started = time.monotonic()
        self._set_postprocess_status(
            PostProcessStage.ACCESS_MP4, "Validating or generating Access MP4â€¦"
        )
        if final_path is None or partial is None:
            message = "Access MP4 artifact paths are unavailable"
            return (
                PostProcessStageResult(
                    PostProcessStage.ACCESS_MP4,
                    PostProcessStatus.WARNING,
                    message,
                    duration_seconds=time.monotonic() - started,
                ),
                [message],
            )

        capture_probe = resolve_ffprobe_path(self._ffmpeg_path)
        simultaneous_validation = None
        if self._effective_access_mode == "simultaneous" and partial.exists() and capture_probe:
            simultaneous_validation = verify_access_mp4(
                capture_probe,
                partial,
                display_mode=self._config.display_mode,
                aspect_ratio=self._config.aspect_ratio,
                expected_audio_channels=self._plan.audio_track_channels,
            )
        if simultaneous_validation is not None and simultaneous_validation.valid:
            if self._aux_cancel.is_set():
                message = "Access MP4 publication was cancelled; validated partial was retained"
                return (
                    PostProcessStageResult(
                        PostProcessStage.ACCESS_MP4,
                        PostProcessStatus.CANCELLED,
                        message,
                        output_paths=(partial,),
                        duration_seconds=time.monotonic() - started,
                    ),
                    [message],
                )
            try:
                publish_no_replace(partial, final_path)
            except (FileExistsError, OSError) as exc:
                message = f"Access MP4 publication failed: {exc}"
                return (
                    PostProcessStageResult(
                        PostProcessStage.ACCESS_MP4,
                        PostProcessStatus.WARNING,
                        message,
                        output_paths=tuple(
                            path for path in (partial, final_path) if path.exists()
                        ),
                        duration_seconds=time.monotonic() - started,
                    ),
                    [message],
                )
            message = "Simultaneous Access MP4 validated and published"
            return (
                PostProcessStageResult(
                    PostProcessStage.ACCESS_MP4,
                    PostProcessStatus.SUCCESS,
                    message,
                    output_paths=(final_path,),
                    duration_seconds=time.monotonic() - started,
                ),
                list(simultaneous_validation.warnings),
            )

        # The isolated onfail=ignore tee can leave no or an invalid partial.
        # Retry once from the already-validated master using a suitable stock
        # build; COM fallback always enters this adaptive path.
        retrying_simultaneous = self._effective_access_mode == "simultaneous"
        self._effective_access_mode = "after"
        with self._lock:
            self._stats = replace(self._stats, effective_access_mode="after")
        if partial.exists():
            if not retrying_simultaneous:
                message = (
                    "Access MP4 staging path appeared after preflight; refusing "
                    f"to overwrite: {partial}"
                )
                return (
                    PostProcessStageResult(
                        PostProcessStage.ACCESS_MP4,
                        PostProcessStatus.WARNING,
                        message,
                        output_paths=(partial,),
                        duration_seconds=time.monotonic() - started,
                    ),
                    [message],
                )
            try:
                partial.unlink()
            except OSError as exc:
                message = f"Could not clear invalid simultaneous Access MP4: {exc}"
                return (
                    PostProcessStageResult(
                        PostProcessStage.ACCESS_MP4,
                        PostProcessStatus.WARNING,
                        message,
                        output_paths=(partial,),
                        duration_seconds=time.monotonic() - started,
                    ),
                    [message],
                )
        processing_ffmpeg = (
            self._toolchain.processing_ffmpeg
            if self._toolchain and self._toolchain.processing_ffmpeg
            else self._ffmpeg_path
            if self._capture_capabilities is not None
            and getattr(self._capture_capabilities, "supports_access_mp4", False)
            else None
        )
        processing_probe = (
            self._toolchain.processing_ffprobe
            if self._toolchain and self._toolchain.processing_ffprobe
            else resolve_ffprobe_path(processing_ffmpeg)
            if processing_ffmpeg
            else None
        )
        if not processing_ffmpeg or not processing_probe:
            message = "No suitable stock FFmpeg/ffprobe is available for adaptive Access MP4 generation"
            return (
                PostProcessStageResult(
                    PostProcessStage.ACCESS_MP4,
                    PostProcessStatus.WARNING,
                    message,
                    duration_seconds=time.monotonic() - started,
                ),
                [message],
            )
        command = build_post_capture_access_command(
            ffmpeg_path=processing_ffmpeg,
            source_path=artifacts.final_path,
            output_partial=partial,
            display_mode=self._config.display_mode,
            aspect_ratio=self._config.aspect_ratio,
            audio_track_channels=self._plan.audio_track_channels,
            source_video_codec=self._config.video_codec,
        )
        process = self._run_aux_command(
            command,
            stage=PostProcessStage.ACCESS_MP4,
        )
        if process.cancelled:
            message = "Access MP4 generation was cancelled; partial output was retained"
            return (
                PostProcessStageResult(
                    PostProcessStage.ACCESS_MP4,
                    PostProcessStatus.CANCELLED,
                    message,
                    output_paths=((partial,) if partial.exists() else ()),
                    command=tuple(command),
                    raw_exit_code=process.raw_exit_code,
                    signed_exit_code=process.signed_exit_code,
                    stderr_tail=self._stderr_tail(process.stderr),
                    duration_seconds=process.duration_seconds,
                ),
                [message],
            )
        if not process.succeeded:
            tail = [line for line in process.stderr.splitlines() if line.strip()]
            message = "Access MP4 generation failed" + (f": {tail[-1]}" if tail else "")
            return (
                PostProcessStageResult(
                    PostProcessStage.ACCESS_MP4,
                    PostProcessStatus.WARNING,
                    message,
                    output_paths=((partial,) if partial.exists() else ()),
                    command=tuple(command),
                    raw_exit_code=process.raw_exit_code,
                    signed_exit_code=process.signed_exit_code,
                    stderr_tail=self._stderr_tail(process.stderr),
                    duration_seconds=process.duration_seconds,
                ),
                [message],
            )
        validation = verify_access_mp4(
            processing_probe,
            partial,
            display_mode=self._config.display_mode,
            aspect_ratio=self._config.aspect_ratio,
            expected_audio_channels=self._plan.audio_track_channels,
        )
        if not validation.valid:
            message = f"Access MP4 validation failed: {validation.errors[0]}"
            return (
                PostProcessStageResult(
                    PostProcessStage.ACCESS_MP4,
                    PostProcessStatus.WARNING,
                    message,
                    output_paths=((partial,) if partial.exists() else ()),
                    command=tuple(command),
                    raw_exit_code=process.raw_exit_code,
                    signed_exit_code=process.signed_exit_code,
                    stderr_tail=self._stderr_tail(process.stderr),
                    duration_seconds=time.monotonic() - started,
                ),
                [message],
            )
        if self._aux_cancel.is_set():
            message = "Access MP4 publication was cancelled; validated partial was retained"
            return (
                PostProcessStageResult(
                    PostProcessStage.ACCESS_MP4,
                    PostProcessStatus.CANCELLED,
                    message,
                    output_paths=(partial,),
                    command=tuple(command),
                    raw_exit_code=process.raw_exit_code,
                    signed_exit_code=process.signed_exit_code,
                    stderr_tail=self._stderr_tail(process.stderr),
                    duration_seconds=time.monotonic() - started,
                ),
                [message],
            )
        try:
            publish_no_replace(partial, final_path)
        except (FileExistsError, OSError) as exc:
            message = f"Access MP4 publication failed: {exc}"
            return (
                PostProcessStageResult(
                    PostProcessStage.ACCESS_MP4,
                    PostProcessStatus.WARNING,
                    message,
                    output_paths=tuple(
                        path for path in (partial, final_path) if path.exists()
                    ),
                    command=tuple(command),
                    raw_exit_code=process.raw_exit_code,
                    signed_exit_code=process.signed_exit_code,
                    stderr_tail=self._stderr_tail(process.stderr),
                    duration_seconds=time.monotonic() - started,
                ),
                [message],
            )
        message = "Post-capture Access MP4 validated and published"
        return (
            PostProcessStageResult(
                PostProcessStage.ACCESS_MP4,
                PostProcessStatus.SUCCESS,
                message,
                output_paths=(final_path,),
                command=tuple(command),
                raw_exit_code=process.raw_exit_code,
                signed_exit_code=process.signed_exit_code,
                stderr_tail=self._stderr_tail(process.stderr),
                duration_seconds=time.monotonic() - started,
            ),
            list(validation.warnings),
        )

    def _append_auxiliary_stage_summary(
        self,
        stages: list[PostProcessStageResult],
        *,
        warnings: list[str] | None = None,
        timecode_discontinuities: int = 0,
    ) -> None:
        path = self._owned_options_log_path()
        if path is None or not path.exists():
            return
        lines = [
            "",
            "auxiliary_stage_summary_before_embedding=true",
            (
                "effective_qctools_mode="
                + (
                    self._effective_qctools_mode.value
                    if isinstance(self._effective_qctools_mode, QCToolsMode)
                    else str(self._effective_qctools_mode)
                )
            ),
            f"effective_access_mode={self._effective_access_mode}",
            f"timecode_discontinuities={timecode_discontinuities}",
        ]
        for result in stages:
            prefix = f"stage_{result.stage.value}"
            lines.extend(
                (
                    f"{prefix}_status={result.status.value}",
                    f"{prefix}_message={result.message}",
                    f"{prefix}_raw_exit_code={result.raw_exit_code}",
                    f"{prefix}_signed_exit_code={result.signed_exit_code}",
                    f"{prefix}_duration_seconds={result.duration_seconds:.3f}",
                )
            )
            lines.extend(f"{prefix}_artifact={item}" for item in result.output_paths)
        lines.extend(
            f"pre_embedding_warning={warning}"
            for warning in dict.fromkeys(warnings or ())
        )
        try:
            with path.open("a", encoding="utf-8", newline="\n") as stream:
                stream.write("\n".join(lines) + "\n")
        except OSError:
            logger.exception("Could not append auxiliary stage summary")

    def _append_pre_embedding_capture_snapshot(
        self,
        *,
        raw_exit_code: int | None,
        signed_exit_code: int | None,
        output_size: int,
        frames: int,
        duplicate_frames: int,
        dropped_frames: int,
        input_buffer_overruns: int,
        frame_md5_gaps: int,
        frame_md5_non_monotonic: int,
        validation_ok: bool,
        video_queue_overruns: int = 0,
        audio_queue_overruns: int = 0,
        remux_raw_exit_code: int | None = None,
        remux_signed_exit_code: int | None = None,
    ) -> None:
        """Persist capture facts before the options log can be attached.

        The final result log is still appended after embedding, but an
        embedded snapshot must include every capture/validation fact already
        known at that point rather than only the initial settings.
        """

        path = self._owned_options_log_path()
        if path is None or not path.exists():
            return
        lines = (
            "",
            f"capture_end_time={datetime.now().isoformat()}",
            f"capture_raw_exit_code={raw_exit_code}",
            f"capture_signed_exit_code={signed_exit_code}",
            f"remux_raw_exit_code={remux_raw_exit_code}",
            f"remux_signed_exit_code={remux_signed_exit_code}",
            f"master_validation_ok={validation_ok}",
            f"output_size={output_size}",
            f"frames={frames}",
            f"duplicate_frames={duplicate_frames}",
            f"dropped_frames={dropped_frames}",
            f"input_buffer_overruns={input_buffer_overruns}",
            f"video_queue_overruns={video_queue_overruns}",
            f"audio_queue_overruns={audio_queue_overruns}",
            f"framemd5_gaps={frame_md5_gaps}",
            f"framemd5_non_monotonic={frame_md5_non_monotonic}",
        )
        try:
            with path.open("a", encoding="utf-8", newline="\n") as stream:
                stream.write("\n".join(lines) + "\n")
        except OSError:
            logger.exception("Could not append pre-embedding capture snapshot")

    def _embed_logs_stage(
        self,
    ) -> tuple[PostProcessStageResult, list[str], list[str], bool]:
        assert self._prepared is not None
        artifacts = self._prepared.artifacts
        toolchain = self._toolchain
        started = time.monotonic()
        self._set_postprocess_status(
            PostProcessStage.EMBED_LOGS, "Embedding capture logs in Matroskaâ€¦"
        )
        if (
            toolchain is None
            or not toolchain.mkvpropedit
            or not toolchain.mkvmerge
        ):
            message = "MKVToolNix is unavailable for capture-log embedding"
            return (
                PostProcessStageResult(
                    PostProcessStage.EMBED_LOGS,
                    PostProcessStatus.WARNING,
                    message,
                    duration_seconds=time.monotonic() - started,
                ),
                [message],
                [],
                False,
            )
        attachments = capture_log_attachments(
            artifacts.input_log,
            artifacts.options_log,
        )
        command = build_mkvpropedit_attachment_command(
            toolchain.mkvpropedit,
            artifacts.final_path,
            attachments,
        )
        result = self._run_aux_command(
            command,
            stage=PostProcessStage.EMBED_LOGS,
        )
        errors: list[str] = []
        warnings: list[str] = []
        inventory_valid = False
        cancelled = result.cancelled
        if result.succeeded:
            inventory_command = build_mkvmerge_inventory_command(
                toolchain.mkvmerge, artifacts.final_path
            )
            inventory_result = self._run_aux_command(
                inventory_command,
                stage=PostProcessStage.EMBED_LOGS,
                timeout=60,
            )
            cancelled = cancelled or inventory_result.cancelled
            if inventory_result.succeeded:
                try:
                    inventory = parse_mkvmerge_inventory(inventory_result.stdout)
                    inventory_valid = validate_attachment_inventory(
                        inventory, attachments
                    ).valid
                except ValueError:
                    inventory_valid = False
        master_validation = self._validate_output()
        if not master_validation.valid:
            errors.append(
                "Matroska log embedding left the preservation master invalid: "
                + (master_validation.errors[0] if master_validation.errors else "validation failed")
            )
        elif cancelled:
            warnings.append(
                "Capture-log embedding was cancelled; the master remains valid"
            )
        elif not result.succeeded or not inventory_valid:
            warnings.append(
                "Capture-log embedding or attachment verification failed; the master remains valid"
            )
        status = (
            PostProcessStatus.FAILURE
            if errors
            else PostProcessStatus.CANCELLED
            if cancelled
            else PostProcessStatus.WARNING
            if warnings
            else PostProcessStatus.SUCCESS
        )
        message = errors[0] if errors else warnings[0] if warnings else "Capture logs embedded and verified"
        return (
            PostProcessStageResult(
                PostProcessStage.EMBED_LOGS,
                status,
                message,
                output_paths=(artifacts.final_path,),
                command=tuple(command),
                raw_exit_code=result.raw_exit_code,
                signed_exit_code=result.signed_exit_code,
                stderr_tail=self._stderr_tail(result.stderr),
                duration_seconds=time.monotonic() - started,
            ),
            warnings,
            errors,
            status is PostProcessStatus.SUCCESS,
        )

    def _run_auxiliary_pipeline(
        self,
        *,
        com_timecode: TimecodeSpoolResult | None = None,
        concurrent_qcli: StreamConsumerResult | None = None,
    ) -> _AuxiliaryPipelineResult:
        if self._config is None:
            return _AuxiliaryPipelineResult()
        stages: list[PostProcessStageResult] = []
        warnings: list[str] = list(self._monitor_warnings)
        errors: list[str] = []
        discontinuities = 0
        logs_embedded = False

        if self._config.timecode_vtt and not self._aux_cancel.is_set():
            try:
                stage, stage_warnings, discontinuities = self._finalize_timecode_stage(
                    com_timecode.entries if com_timecode is not None else None,
                    spool_error=(com_timecode.error if com_timecode else ""),
                    spool_drops=(com_timecode.dropped_entries if com_timecode else 0),
                )
            except Exception as exc:  # noqa: BLE001 - finalization boundary
                logger.exception("Unexpected timecode finalization failure")
                message = f"Timecode finalization failed unexpectedly: {exc}"
                stage = PostProcessStageResult(
                    PostProcessStage.TIMECODE,
                    PostProcessStatus.WARNING,
                    message,
                    output_paths=self._recovery_paths(),
                )
                stage_warnings = [message]
            stages.append(stage)
            warnings.extend(stage_warnings)

        if self._config.access_mp4 and not self._aux_cancel.is_set():
            try:
                stage, stage_warnings = self._finalize_access_stage()
            except Exception as exc:  # noqa: BLE001 - finalization boundary
                logger.exception("Unexpected Access MP4 finalization failure")
                message = f"Access MP4 finalization failed unexpectedly: {exc}"
                stage = PostProcessStageResult(
                    PostProcessStage.ACCESS_MP4,
                    PostProcessStatus.WARNING,
                    message,
                    output_paths=self._recovery_paths(),
                )
                stage_warnings = [message]
            stages.append(stage)
            warnings.extend(stage_warnings)

        if self._config.qctools_mode is not QCToolsMode.OFF and not self._aux_cancel.is_set():
            try:
                stage, stage_warnings = self._finalize_qctools_stage(concurrent_qcli)
            except Exception as exc:  # noqa: BLE001 - finalization boundary
                logger.exception("Unexpected QCTools finalization failure")
                message = f"QCTools finalization failed unexpectedly: {exc}"
                stage = PostProcessStageResult(
                    PostProcessStage.QCTOOLS,
                    PostProcessStatus.WARNING,
                    message,
                    output_paths=self._recovery_paths(),
                )
                stage_warnings = [message]
            stages.append(stage)
            warnings.extend(stage_warnings)

        self._append_auxiliary_stage_summary(
            stages,
            warnings=warnings,
            timecode_discontinuities=discontinuities,
        )
        if self._config.embed_logs and not self._aux_cancel.is_set():
            try:
                stage, stage_warnings, stage_errors, logs_embedded = self._embed_logs_stage()
            except Exception as exc:  # noqa: BLE001 - in-place mutation boundary
                logger.exception("Unexpected Matroska embedding failure")
                validation = self._validate_output()
                message = f"Capture-log embedding failed unexpectedly: {exc}"
                if validation.valid:
                    stage_warnings = [message + "; the master still validates"]
                    stage_errors = []
                    status = PostProcessStatus.WARNING
                else:
                    stage_warnings = []
                    stage_errors = [
                        message + "; the preservation master no longer validates"
                    ]
                    status = PostProcessStatus.FAILURE
                stage = PostProcessStageResult(
                    PostProcessStage.EMBED_LOGS,
                    status,
                    (stage_errors or stage_warnings)[0],
                    output_paths=self._recovery_paths(),
                )
                logs_embedded = False
            stages.append(stage)
            warnings.extend(stage_warnings)
            errors.extend(stage_errors)
        elif self._aux_cancel.is_set():
            message = "Auxiliary finalization was cancelled; validated master and partial diagnostics were retained"
            warnings.append(message)

        self._postprocess_results = stages
        return _AuxiliaryPipelineResult(
            tuple(stages),
            tuple(dict.fromkeys(warnings)),
            tuple(dict.fromkeys(errors)),
            discontinuities,
            logs_embedded,
        )

    @staticmethod
    def _diagnostic_warnings(diagnostic: FFmpegDiagnostics) -> list[str]:
        warnings: list[str] = []
        if diagnostic.signal_loss_events:
            warnings.append(
                f"DeckLink reported {diagnostic.signal_loss_events} signal-loss event(s)"
            )
        if diagnostic.decklink_frames_dropped:
            warnings.append(
                f"DeckLink reported {diagnostic.decklink_frames_dropped} dropped frame(s)"
            )
        if diagnostic.dropped_output_frames:
            warnings.append(
                f"FFmpeg reported {diagnostic.dropped_output_frames} output drop(s)"
            )
        if diagnostic.duplicated_frames:
            warnings.append(
                f"FFmpeg reported {diagnostic.duplicated_frames} duplicate frame(s)"
            )
        if diagnostic.buffer_overruns:
            warnings.append(
                f"DeckLink input buffer overran {diagnostic.buffer_overruns} time(s)"
            )
        return warnings

    def _complete_start_failure(
        self, generation: int, exc: Exception, *, cancelled: bool
    ) -> SessionResult:
        artifacts = self._prepared.artifacts if self._prepared else None
        recorder_info = self._recorder.terminal_info if self._recorder else None
        outcome = SessionOutcome.CANCELLED if cancelled else SessionOutcome.FAILURE
        prefix = "Recording cancelled" if cancelled else "Could not start capture"
        result = SessionResult(
            outcome=outcome,
            message=f"{prefix}: {exc}",
            output_path=artifacts.final_path if artifacts else None,
            input_log_path=self._owned_input_log_path(),
            options_log_path=self._owned_options_log_path(),
            frame_md5_path=artifacts.frame_md5 if artifacts else None,
            signed_exit_code=(recorder_info.signed_exit_code if recorder_info else None),
            raw_exit_code=(recorder_info.raw_exit_code if recorder_info else None),
            errors=(str(exc),),
            recovery_paths=self._recovery_paths(),
        )
        return self._complete_result(generation, result)

    def _complete_result(
        self, generation: int, result: SessionResult
    ) -> SessionResult:
        with self._lock:
            if generation in self._completed_generations:
                return self._last_result or result
            self._completed_generations.add(generation)
        self._append_result_log(result)
        self._cleanup_empty_staging_directories()
        with self._lock:
            self._last_result = result
            self._recorder = None
            self._encoder = None
            self._audio_spool = None
            self._device = None
            self._session_kind = SessionMode.IDLE
            self._state = SessionState.IDLE
            self._stats = replace(
                self._stats,
                state=SessionState.IDLE,
                signal=SignalStatus.UNKNOWN,
                postprocess_stage="",
                postprocess_progress="",
            )
            self._encode_dead = False
            self._encoder_failure = ""
        self._status(result.message)
        callback = self._result_cb
        if callback:
            try:
                callback(result)
            except Exception:
                logger.debug("Result callback failed", exc_info=True)
        return result

    def _rollback_resources(self, reason: str) -> None:
        self._cancel_duration_timer()
        self._release_device()
        self._stop_monitor_bridge()
        recorder = self._recorder
        if recorder is not None:
            try:
                recorder.stop(timeout=3, reason=reason)
            except Exception:
                logger.debug("Recorder rollback failed", exc_info=True)
        encoder = self._encoder
        if encoder is not None:
            try:
                encoder.stop(timeout=3)
            except Exception:
                logger.debug("Encoder rollback failed", exc_info=True)
        spool = self._audio_spool
        if spool is not None:
            try:
                spool.stop()
            except Exception:
                logger.debug("PCM rollback failed", exc_info=True)
        timecode_spool = self._timecode_spool
        self._timecode_spool = None
        if timecode_spool is not None:
            try:
                timecode_spool.stop()
            except Exception:
                logger.debug("Timecode rollback failed", exc_info=True)

    def _stop_monitor_bridge(self) -> MonitorBridgeResult | None:
        bridge = self._monitor_bridge
        self._monitor_bridge = None
        if bridge is None:
            return self._monitor_result
        try:
            result = bridge.stop()
        except Exception as exc:  # noqa: BLE001 - monitoring is non-archival
            warning = f"Playback monitor teardown failed: {exc}"
            self._monitor_warnings.append(warning)
            logger.debug(warning, exc_info=True)
            return None
        self._monitor_result = result
        with self._lock:
            self._stats = replace(
                self._stats,
                monitor_video_drops=result.video_queue_drops,
                monitor_audio_drops=result.audio_queue_drops,
                monitor_status=("stopped" if result.succeeded else "warning"),
            )
        if result.video_queue_drops:
            self._monitor_warnings.append(
                f"Playback monitor dropped {result.video_queue_drops} video frame(s)"
            )
        if result.audio_queue_drops:
            self._monitor_warnings.append(
                f"Playback monitor dropped {result.audio_queue_drops} audio packet(s)"
            )
        return result

    def _release_device(self) -> None:
        device = self._device
        self._device = None
        if device is not None:
            try:
                device.stop_capture()
            except Exception:
                logger.debug("DeckLink release failed", exc_info=True)

    def _cancel_duration_timer(self) -> None:
        timer = self._duration_timer
        self._duration_timer = None
        if timer is not None:
            timer.cancel()

    def _cleanup_com_intermediates(self) -> list[str]:
        if self._prepared is None:
            return []
        warnings: list[str] = []
        for path in (
            self._prepared.artifacts.video_temp,
            self._prepared.artifacts.audio_pcm,
        ):
            try:
                path.unlink(missing_ok=True)
            except OSError as exc:
                logger.warning("Could not remove successful-capture intermediate %s", path)
                warnings.append(
                    f"Could not remove successful-capture intermediate {path}: {exc}"
                )
        return warnings

    def _cleanup_empty_staging_directories(self) -> None:
        if self._prepared is None:
            return
        for directory in reversed(self._prepared.artifacts.staging_directories()):
            try:
                directory.rmdir()
            except FileNotFoundError:
                pass
            except OSError:
                # A failed/cancelled stage intentionally retains its private
                # directory together with recoverable partial artifacts.
                pass

    def _recovery_paths(self) -> tuple[Path, ...]:
        if self._prepared is None:
            return ()
        candidates = (
            self._prepared.artifacts.final_path,
            self._prepared.artifacts.master_partial,
            self._prepared.artifacts.video_temp,
            self._prepared.artifacts.audio_pcm,
            self._prepared.artifacts.frame_md5,
            self._owned_input_log_path(),
            self._owned_options_log_path(),
            self._prepared.artifacts.access_mp4,
            self._prepared.artifacts.access_mp4_partial,
            self._prepared.artifacts.qctools_report,
            self._prepared.artifacts.qctools_report_partial,
            self._prepared.artifacts.qctools_xml,
            self._prepared.artifacts.qctools_xml_partial,
            self._prepared.artifacts.qctools_graph,
            self._prepared.artifacts.qctools_graph_partial,
            self._prepared.artifacts.timecode_log,
            self._prepared.artifacts.timecode_log_partial,
            self._prepared.artifacts.timecode_vtt,
            self._prepared.artifacts.timecode_vtt_partial,
        )
        return tuple(path for path in candidates if path is not None and path.exists())

    def _owned_input_log_path(self) -> Path | None:
        if self._prepared is None or not self._input_log_owned:
            return None
        return self._prepared.artifacts.input_log

    def _owned_options_log_path(self) -> Path | None:
        if self._prepared is None or not self._options_log_owned:
            return None
        return self._prepared.artifacts.options_log

    def _artifact_path(self, name: str) -> Path | None:
        if self._prepared is None:
            return None
        return getattr(self._prepared.artifacts, name)

    def _write_options_log(self, config: AppConfig, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        lines = [
            f"start_time={datetime.now().isoformat()}",
            f"device={config.device_name}",
            f"video_connection={config.video_connection}",
            f"audio_connection={config.audio_connection}",
            f"display_mode={config.display_mode}",
            f"bit_depth={config.bit_depth}",
            f"container={config.container}",
            f"video_codec={config.video_codec}",
            f"audio_codec={config.audio_codec}",
            f"audio_mapping={config.audio_mapping}",
            f"expected_audio_tracks={self._plan.audio_track_channels if self._plan else ()}",
            f"aspect_ratio={config.aspect_ratio}",
            f"duration_seconds={config.duration_seconds}",
            f"frame_md5={config.frame_md5}",
            f"qctools_mode={config.qctools_mode.value if isinstance(config.qctools_mode, QCToolsMode) else config.qctools_mode}",
            f"effective_qctools_mode={self._effective_qctools_mode.value if isinstance(self._effective_qctools_mode, QCToolsMode) else self._effective_qctools_mode}",
            f"qctools_audio_scope=first delivery audio stream (-audio 1)",
            f"access_mp4={config.access_mp4}",
            f"effective_access_mode={self._effective_access_mode}",
            f"timecode_vtt={config.timecode_vtt}",
            f"embed_logs={config.embed_logs}",
            f"technician={config.technician}",
            f"recording_view={self._playback_value(config.recording_view)}",
            f"passthrough_view={self._playback_value(config.passthrough_view)}",
            f"monitor_audio={config.monitor_audio}",
            f"scope_signal_range={getattr(config.scope_signal_range, 'value', config.scope_signal_range)}",
            f"waveform_scale={getattr(config.waveform_scale, 'value', config.waveform_scale)}",
            f"identifier={config.identifier}",
            f"prefix={config.prefix}",
            f"output_dir={config.output_dir}",
            f"log_dir={config.resolved_log_dir()}",
            f"ffmpeg_path={config.ffmpeg_path}",
            f"capture_backend={self._capture_backend}",
        ]
        if self._prepared:
            lines += [
                f"output_file={self._prepared.artifacts.final_path}",
                f"capture_staging_file={self._prepared.artifacts.master_partial}",
                f"input_log={self._prepared.artifacts.input_log}",
                f"frame_md5_file={self._prepared.artifacts.frame_md5 or ''}",
                f"access_mp4_file={self._prepared.artifacts.access_mp4 or ''}",
                f"qctools_report_file={self._prepared.artifacts.qctools_report or ''}",
                f"qctools_xml_file={self._prepared.artifacts.qctools_xml or ''}",
                f"qctools_graph_file={self._prepared.artifacts.qctools_graph or ''}",
                f"timecode_log_file={self._prepared.artifacts.timecode_log or ''}",
                f"timecode_vtt_file={self._prepared.artifacts.timecode_vtt or ''}",
                f"fallback_video={self._prepared.artifacts.video_temp}",
                f"fallback_pcm={self._prepared.artifacts.audio_pcm}",
            ]
        with path.open("x", encoding="utf-8", newline="\n") as stream:
            stream.write("\n".join(lines) + "\n")
        self._options_log_owned = True

    def _append_result_log(self, result: SessionResult) -> None:
        if not self._options_log_owned:
            return
        path = result.options_log_path
        if path is None or not path.exists():
            return
        lines = [
            "",
            f"end_time={datetime.now().isoformat()}",
            f"outcome={result.outcome.value}",
            f"message={result.message}",
            f"raw_exit_code={result.raw_exit_code}",
            f"signed_exit_code={result.signed_exit_code}",
            f"player_raw_exit_code={result.player_raw_exit_code}",
            f"player_signed_exit_code={result.player_signed_exit_code}",
            f"remux_raw_exit_code={result.remux_raw_exit_code}",
            f"remux_signed_exit_code={result.remux_signed_exit_code}",
            f"output_size={result.output_size}",
            f"frames={result.frames}",
            f"duplicate_frames={result.duplicate_frames}",
            f"dropped_frames={result.dropped_frames}",
            f"input_buffer_overruns={result.input_buffer_overruns}",
            f"video_queue_overruns={result.video_queue_overruns}",
            f"audio_queue_overruns={result.audio_queue_overruns}",
            f"audio_sample_format={result.audio_sample_format}",
            f"audio_sample_rate={result.audio_sample_rate}",
            f"audio_input_channels={result.audio_input_channels}",
            f"audio_sample_frames={result.audio_sample_frames}",
            f"framemd5_gaps={result.frame_md5_gaps}",
            f"framemd5_non_monotonic={result.frame_md5_non_monotonic}",
            f"timecode_discontinuities={result.timecode_discontinuities}",
            f"effective_qctools_mode={result.effective_qctools_mode}",
            f"effective_access_mode={result.effective_access_mode}",
            f"logs_embedded={result.logs_embedded}",
            f"access_mp4_file={result.access_mp4_path or ''}",
            f"qctools_report_file={result.qctools_report_path or ''}",
            f"qctools_xml_file={result.qctools_xml_path or ''}",
            f"qctools_graph_file={result.qctools_graph_path or ''}",
            f"timecode_log_file={result.timecode_log_path or ''}",
            f"timecode_vtt_file={result.timecode_vtt_path or ''}",
            f"monitor_video_drops={result.monitor_video_drops}",
            f"monitor_audio_drops={result.monitor_audio_drops}",
            f"monitor_dropped_bytes={result.monitor_dropped_bytes}",
        ]
        for stage in result.postprocess_results:
            prefix = f"postprocess_{stage.stage.value}"
            lines.extend(
                (
                    f"{prefix}_status={stage.status.value}",
                    f"{prefix}_message={stage.message}",
                    f"{prefix}_raw_exit_code={stage.raw_exit_code}",
                    f"{prefix}_signed_exit_code={stage.signed_exit_code}",
                    f"{prefix}_duration_seconds={stage.duration_seconds:.3f}",
                )
            )
            lines.extend(f"{prefix}_artifact={item}" for item in stage.output_paths)
        lines.extend(f"warning={warning}" for warning in result.warnings)
        lines.extend(f"error={error}" for error in result.errors)
        lines.extend(f"recovery_file={path}" for path in result.recovery_paths)
        try:
            with path.open("a", encoding="utf-8", newline="\n") as stream:
                stream.write("\n".join(lines) + "\n")
        except OSError:
            logger.exception("Could not append capture result log")

    def _append_input_log(self, text: str) -> None:
        path = self._owned_input_log_path()
        if path is None:
            return
        try:
            with path.open("a", encoding="utf-8", errors="replace", newline="") as stream:
                stream.write(text)
        except OSError:
            logger.exception("Could not append FFmpeg input log")

    def _on_frame(
        self,
        frame: CapturedFrame,
        *,
        generation: int | None = None,
        device: DeckLinkInputDevice | None = None,
    ) -> None:
        has_video = frame.has_video
        with self._lock:
            if generation is not None and (
                generation != self._generation or device is not self._device
            ):
                return
            state = self._state
            stats = self._stats
            frame_count = stats.frames
            if has_video:
                frame_count += 1
                signal = SignalStatus.OK if frame.has_signal else SignalStatus.NO_INPUT
                self._stats = replace(
                    stats,
                    frames=frame_count,
                    signal=signal,
                    frame_size=f"{frame.width}x{frame.height}",
                    pixel_format=f"0x{frame.pixel_format:08x}",
                )
            encoder = self._encoder
            spool = self._audio_spool
            timecode_spool = getattr(self, "_timecode_spool", None)
            monitor = getattr(self, "_monitor_bridge", None)
            plan = self._plan
            encode_dead = self._encode_dead

        # DeckLink may invoke its combined callback with audio but no video.
        # Queue that PCM independently so those samples are not silently lost.
        if (
            state is SessionState.RECORDING
            and spool is not None
            and frame.audio_bytes
        ):
            spool.write(frame.audio_bytes)

        if (
            state in (SessionState.RECORDING, SessionState.PASSTHROUGH)
            and monitor is not None
            and frame.audio_bytes
        ):
            monitor.write_audio(frame.audio_bytes)

        if (
            state is SessionState.RECORDING
            and timecode_spool is not None
            and has_video
            and frame.has_timecode
        ):
            timecode_spool.write_frame(frame, max(0, frame_count - 1))

        packed = b""

        if (
            state is SessionState.RECORDING
            and encoder is not None
            and not encode_dead
            and plan is not None
            and has_video
        ):
            if frame.width != plan.width or frame.height != plan.height:
                message = (
                    "Capture frame geometry "
                    f"{frame.width}x{frame.height} does not match prepared encoder "
                    f"geometry {plan.width}x{plan.height}"
                )
                with self._lock:
                    self._encode_dead = True
                    self._encoder_failure = message
                self._status(self._encoder_failure)
                self.stop_async(reason="frame_geometry_failure")
                packed = b""
            else:
                try:
                    packed = pack_frame_for_ffmpeg(frame, plan.pix_fmt)
                except (UnsupportedFramePixelFormat, ValueError) as exc:
                    with self._lock:
                        self._encode_dead = True
                        self._encoder_failure = f"Unsupported capture frame: {exc}"
                    self._status(self._encoder_failure)
                    self.stop_async(reason="frame_format_failure")
                    packed = b""
            if packed and not encoder.write_video(packed):
                with self._lock:
                    self._encode_dead = True
                    if not self._encoder_failure:
                        self._encoder_failure = "FFmpeg stopped accepting video frames"
                self.stop_async(reason="encoder_failure")

        if (
            state in (SessionState.RECORDING, SessionState.PASSTHROUGH)
            and monitor is not None
            and has_video
        ):
            monitor_frame = packed
            if not monitor_frame:
                try:
                    monitor_frame = pack_frame_for_ffmpeg(frame, monitor.pix_fmt)
                except (UnsupportedFramePixelFormat, ValueError) as exc:
                    warning = f"External monitor rejected capture frame: {exc}"
                    if warning not in self._monitor_warnings:
                        self._monitor_warnings.append(warning)
                        self._status(f"Warning: {warning}; capture continues")
                    with self._lock:
                        if self._monitor_bridge is monitor:
                            self._monitor_bridge = None
                    threading.Thread(
                        target=monitor.stop,
                        name="monitor-format-stop",
                        daemon=True,
                    ).start()
                    monitor_frame = b""
            if monitor_frame:
                monitor.write_video(monitor_frame)

        if state is SessionState.RECORDING and (encoder is not None or spool is not None):
            with self._lock:
                self._stats = replace(
                    self._stats,
                    video_queue_overruns=(
                        encoder.dropped_video_frames if encoder is not None else 0
                    ),
                    audio_queue_overruns=(spool.dropped_packets if spool else 0),
                )

        every = 6 if state is SessionState.RECORDING else self._preview_every
        callback = self._preview_cb
        if has_video and callback and frame_count % every == 0:
            try:
                callback(frame)
            except Exception:
                logger.debug("Preview callback failed", exc_info=True)

    def shutdown(self, *, wait: bool = True) -> None:
        with self._lock:
            if self._closed:
                return
        if self.state.active:
            try:
                self.stop_async(reason="application_close").result(timeout=45)
            except Exception:
                logger.exception("Capture shutdown failed")
        with self._lock:
            self._closed = True
        try:
            self._control.submit(_uninitialize_control_thread).result(timeout=5)
        except Exception:
            pass
        self._control.shutdown(wait=wait, cancel_futures=False)
