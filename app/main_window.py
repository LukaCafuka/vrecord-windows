"""Responsive PySide6 window for the DeckLink-only Windows port."""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QUrl, Qt, QTimer, Signal, Slot
from PySide6.QtGui import (
    QAction,
    QCloseEvent,
    QDesktopServices,
    QImage,
    QKeySequence,
    QPixmap,
)
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QStatusBar,
    QVBoxLayout,
    QWidget,
)

from app.config import (
    AppConfig,
    MAX_TECHNICIAN_LENGTH,
    PlaybackView,
    QCToolsMode,
    ScopeSignalRange,
    WaveformScale,
    load_config,
    save_config,
)
from app.decklink.connections import (
    audio_connections_for_mask,
    video_connections_for_mask,
)
from app.decklink.constants import AUDIO_MAPPINGS, DISPLAY_MODES
from app.decklink.discovery import DeviceInfo, list_devices
from app.decklink.input_device import CapturedFrame
from app.decklink.preview import PreviewWorker
from app.ffmpeg.capabilities import (
    FFmpegCapabilities,
    probe_ffmpeg_capabilities,
    required_encoders,
)
from app.ffmpeg.command_builder import (
    AUDIO_CODECS,
    CONTAINERS,
    VIDEO_CODECS,
    audio_layout_for_mapping,
)
from app.ffmpeg.playback_views import (
    PLAYBACK_VIEW_OPTIONS,
    SCOPE_SIGNAL_RANGE_OPTIONS,
    WAVEFORM_SCALE_OPTIONS,
    PlaybackFilterCapabilities,
    PlaybackViewContext,
    phase_panels_for_context,
    playback_view_availability,
    probe_ffplay_filter_capabilities,
)
from app.ffmpeg.resolve import (
    ffmpeg_capture_label,
    resolve_ffmpeg_path,
    resolve_ffplay_path,
)
from app.ffmpeg.toolchain import ToolchainPaths, discover_toolchain
from app.ffmpeg.vrecord_capture import list_decklink_sources
from app.session import CaptureSession
from app.session_types import (
    SessionOutcome,
    SessionResult,
    SessionState,
    SignalStatus,
)
from app.storage import GIB, assess_storage

logger = logging.getLogger(__name__)


def _initialize_discovery_thread() -> None:
    try:
        import comtypes

        comtypes.CoInitialize()
    except Exception:
        pass


def _uninitialize_discovery_thread() -> None:
    try:
        import comtypes

        comtypes.CoUninitialize()
    except Exception:
        pass


@dataclass(frozen=True)
class DiscoveryResult:
    ffmpeg_path: str
    capabilities: FFmpegCapabilities
    ffmpeg_sources: tuple[str, ...]
    com_devices: tuple[DeviceInfo, ...]
    error: str = ""
    tools: ToolchainPaths | None = None
    playback_capabilities: PlaybackFilterCapabilities | None = None


def requires_high_load_confirmation(
    config: AppConfig,
    capabilities: FFmpegCapabilities | None,
) -> bool:
    """Return whether all three live high-cost branches are selected.

    Access is only simultaneous when the capture build itself supports the
    required H.264/AAC/filter stack.  A stock-FFmpeg post-capture derivative
    therefore does not contribute to capture-time load.
    """

    view = (
        config.recording_view.value
        if isinstance(config.recording_view, PlaybackView)
        else str(config.recording_view)
    )
    return bool(
        config.qctools_mode is QCToolsMode.CONCURRENT
        and config.access_mp4
        and capabilities is not None
        and capabilities.supports_access_mp4
        and view not in {PlaybackView.OFF.value, PlaybackView.UNFILTERED.value}
    )


class MainWindow(QMainWindow):
    image_ready = Signal(object, bool)  # QImage | None, has_signal
    status_message = Signal(str)
    session_result_ready = Signal(object)
    discovery_ready = Signal(int, object)
    close_ready = Signal()

    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("vrecord for Windows (DeckLink)")
        self.resize(1200, 760)

        self.config = load_config()
        if self.config.ffmpeg_path in ("", "ffmpeg", "ffmpeg.exe"):
            self.config.ffmpeg_path = resolve_ffmpeg_path(self.config.ffmpeg_path)

        self.session = CaptureSession()
        self.session.set_preview_callback(self._on_preview_frame)
        self.session.set_status_callback(lambda message: self.status_message.emit(message))
        self.session.set_result_callback(
            lambda result: self.session_result_ready.emit(result)
        )

        self._preview_worker = PreviewWorker(
            self._on_preview_converted,
            max_width=480,
            presentation_aspect=self.config.aspect_ratio,
        )
        self._discovery_generation = 0
        self._discovering = False
        self._com_devices: dict[int, DeviceInfo] = {}
        self._capabilities: FFmpegCapabilities | None = None
        self._toolchain: ToolchainPaths | None = None
        self._playback_filter_capabilities: PlaybackFilterCapabilities | None = None
        self._last_log_path: Path | None = None
        self._closing = False
        self._shutdown_done = False
        self._preview_notice = ""

        self._build_menu()
        self._build_ui()
        self._apply_config_to_ui()

        self.image_ready.connect(self._apply_preview_image)
        self.status_message.connect(self._on_status)
        self.session_result_ready.connect(self._on_session_result)
        self.discovery_ready.connect(self._apply_discovery)
        self.close_ready.connect(self.close)

        self.ffmpeg_path.editingFinished.connect(self._on_ffmpeg_path_edited)
        self.device_combo.currentIndexChanged.connect(self._refresh_connections)
        self.aspect.currentTextChanged.connect(self._preview_worker.set_presentation_aspect)
        self.bit_depth.currentTextChanged.connect(self._apply_capability_choices)
        self.container.currentTextChanged.connect(self._apply_tool_capability_choices)
        self.audio_map.currentTextChanged.connect(
            lambda _mapping: self._apply_playback_capability_choices()
        )

        self._stats_timer = QTimer(self)
        self._stats_timer.setInterval(300)
        self._stats_timer.timeout.connect(self._tick_stats)
        self._stats_timer.start()

        self._refresh_devices()

    def _build_menu(self) -> None:
        file_menu = self.menuBar().addMenu("&File")
        self.act_save = QAction("Save Settings", self)
        self.act_save.triggered.connect(self._save_settings)
        file_menu.addAction(self.act_save)

        self.act_reset = QAction("Reset Settings", self)
        self.act_reset.triggered.connect(self._reset_settings)
        file_menu.addAction(self.act_reset)

        file_menu.addSeparator()
        self.act_ffmpeg = QAction("Choose FFmpeg…", self)
        self.act_ffmpeg.triggered.connect(self._choose_ffmpeg)
        file_menu.addAction(self.act_ffmpeg)

        self.act_open_log = QAction("Open Last Capture Log", self)
        self.act_open_log.setEnabled(False)
        self.act_open_log.triggered.connect(self._open_last_log)
        file_menu.addAction(self.act_open_log)

        file_menu.addSeparator()
        act_quit = QAction("Quit", self)
        act_quit.setShortcut(QKeySequence.StandardKey.Quit)
        act_quit.triggered.connect(self.close)
        file_menu.addAction(act_quit)

        help_menu = self.menuBar().addMenu("&Help")
        act_about = QAction("About", self)
        act_about.triggered.connect(self._about)
        help_menu.addAction(act_about)

    def _build_ui(self) -> None:
        root = QWidget()
        self.setCentralWidget(root)
        layout = QHBoxLayout(root)

        left = QVBoxLayout()
        layout.addLayout(left, stretch=0)

        self.settings_scroll = QScrollArea()
        self.settings_scroll.setWidgetResizable(True)
        self.settings_scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self.settings_scroll.setMinimumWidth(455)
        settings_widget = QWidget()
        settings = QVBoxLayout(settings_widget)
        self.settings_scroll.setWidget(settings_widget)
        left.addWidget(self.settings_scroll, stretch=1)

        self.device_box = QGroupBox("DeckLink Input")
        device_form = QFormLayout(self.device_box)
        self.device_combo = QComboBox()
        self.refresh_btn = QPushButton("Refresh")
        self.refresh_btn.clicked.connect(self._refresh_devices)
        row = QHBoxLayout()
        row.addWidget(self.device_combo, stretch=1)
        row.addWidget(self.refresh_btn)
        device_form.addRow("Device", row)

        self.video_conn = QComboBox()
        self.audio_conn = QComboBox()
        self.mode_combo = QComboBox()
        self.mode_combo.addItems(list(DISPLAY_MODES))
        self.bit_depth = QComboBox()
        self.bit_depth.addItems(["8 bit", "10 bit"])
        self.aspect = QComboBox()
        self.aspect.addItems(["4/3", "16/9"])
        self.auto_detect = QCheckBox("Enable input format detection")
        device_form.addRow("Video input", self.video_conn)
        device_form.addRow("Audio input", self.audio_conn)
        device_form.addRow("Standard / mode", self.mode_combo)
        device_form.addRow("Bit depth", self.bit_depth)
        device_form.addRow("Presentation", self.aspect)
        device_form.addRow("", self.auto_detect)
        settings.addWidget(self.device_box)

        self.output_box = QGroupBox("Output")
        out_form = QFormLayout(self.output_box)
        self.container = QComboBox()
        self.container.addItems(list(CONTAINERS))
        self.video_codec = QComboBox()
        self.video_codec.addItems(VIDEO_CODECS)
        self.audio_codec = QComboBox()
        self.audio_codec.addItems(AUDIO_CODECS)
        self.audio_map = QComboBox()
        self.audio_map.addItems(AUDIO_MAPPINGS)
        self.output_dir = QLineEdit()
        self.output_browse = QPushButton("Browse…")
        self.output_browse.clicked.connect(self._browse_output)
        output_row = QHBoxLayout()
        output_row.addWidget(self.output_dir)
        output_row.addWidget(self.output_browse)
        self.log_dir = QLineEdit()
        self.log_dir.setPlaceholderText("blank = output folder")
        self.log_browse = QPushButton("Browse…")
        self.log_browse.clicked.connect(self._browse_log)
        log_row = QHBoxLayout()
        log_row.addWidget(self.log_dir)
        log_row.addWidget(self.log_browse)
        self.ffmpeg_path = QLineEdit()
        out_form.addRow("Container", self.container)
        out_form.addRow("Video codec", self.video_codec)
        out_form.addRow("Audio codec", self.audio_codec)
        out_form.addRow("Audio mapping", self.audio_map)
        out_form.addRow("Output folder", output_row)
        out_form.addRow("Log folder", log_row)
        out_form.addRow("FFmpeg", self.ffmpeg_path)
        settings.addWidget(self.output_box)

        self.playback_box = QGroupBox("Playback")
        playback_form = QFormLayout(self.playback_box)
        self.recording_view = QComboBox()
        self.recording_view.addItems(PLAYBACK_VIEW_OPTIONS)
        self.passthrough_view = QComboBox()
        self.passthrough_view.addItems(PLAYBACK_VIEW_OPTIONS)
        self.monitor_audio = QCheckBox("Monitor audio in the external player")
        self.scope_signal_range = QComboBox()
        self.scope_signal_range.addItems(SCOPE_SIGNAL_RANGE_OPTIONS)
        self.waveform_scale = QComboBox()
        self.waveform_scale.addItems(WAVEFORM_SCALE_OPTIONS)
        playback_form.addRow("View (recording)", self.recording_view)
        playback_form.addRow("View (passthrough)", self.passthrough_view)
        playback_form.addRow("", self.monitor_audio)
        playback_form.addRow("Video scale", self.scope_signal_range)
        playback_form.addRow("Waveform scale", self.waveform_scale)
        settings.addWidget(self.playback_box)

        self.sidecars_box = QGroupBox("Sidecars & QC")
        sidecar_form = QFormLayout(self.sidecars_box)
        self.frame_md5 = QCheckBox("Write raw-video FrameMD5 sidecar")
        self.qctools_mode = QComboBox()
        self.qctools_mode.addItem("No", QCToolsMode.OFF.value)
        self.qctools_mode.addItem(
            "Yes, concurrent with recording", QCToolsMode.CONCURRENT.value
        )
        self.qctools_mode.addItem(
            "Yes, after recording (recommended)", QCToolsMode.AFTER_RECORDING.value
        )
        self.access_mp4 = QCheckBox("Create Access MP4")
        self.timecode_vtt = QCheckBox("Create frame timecode text + VTT")
        self.embed_logs = QCheckBox("Embed digitization logs (Matroska only)")
        self.tool_status_label = QLabel("Optional tool capabilities: checking…")
        self.tool_status_label.setWordWrap(True)
        sidecar_form.addRow("", self.frame_md5)
        sidecar_form.addRow("QCTools report + QC graph", self.qctools_mode)
        sidecar_form.addRow("", self.access_mp4)
        sidecar_form.addRow("", self.timecode_vtt)
        sidecar_form.addRow("", self.embed_logs)
        sidecar_form.addRow("", self.tool_status_label)
        settings.addWidget(self.sidecars_box)

        self.metadata_box = QGroupBox("Recording Metadata")
        metadata_form = QFormLayout(self.metadata_box)
        self.identifier = QLineEdit()
        self.identifier.setPlaceholderText("blank = timestamp")
        self.prefix = QLineEdit()
        self.technician = QLineEdit()
        self.technician.setMaxLength(MAX_TECHNICIAN_LENGTH)
        self.technician.setPlaceholderText("optional operator name")
        self.duration = QDoubleSpinBox()
        self.duration.setRange(0, 86400)
        self.duration.setSuffix(" s (0 = unlimited)")
        metadata_form.addRow("Identifier", self.identifier)
        metadata_form.addRow("Prefix", self.prefix)
        metadata_form.addRow("Technician", self.technician)
        metadata_form.addRow("Duration", self.duration)
        settings.addWidget(self.metadata_box)
        settings.addStretch(1)

        button_row = QHBoxLayout()
        self.pass_btn = QPushButton("Passthrough")
        self.record_btn = QPushButton("Record")
        self.stop_btn = QPushButton("Stop")
        self.open_log_btn = QPushButton("Open Log")
        self.stop_btn.setEnabled(False)
        self.open_log_btn.setEnabled(False)
        self.pass_btn.clicked.connect(self._start_passthrough)
        self.record_btn.clicked.connect(self._start_record)
        self.stop_btn.clicked.connect(self._stop)
        self.open_log_btn.clicked.connect(self._open_last_log)
        button_row.addWidget(self.pass_btn)
        button_row.addWidget(self.record_btn)
        button_row.addWidget(self.stop_btn)
        button_row.addWidget(self.open_log_btn)
        left.addLayout(button_row)
        right = QVBoxLayout()
        layout.addLayout(right, stretch=1)
        self.preview = QLabel("Preview")
        self.preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.preview.setMinimumSize(640, 360)
        self.preview.setStyleSheet("background:#111; color:#aaa;")
        self.preview.setScaledContents(False)
        right.addWidget(self.preview, stretch=1)
        self.signal_label = QLabel("Signal: —")
        self.frames_label = QLabel("Frames: 0")
        self.format_label = QLabel("Format: —")
        self.integrity_label = QLabel("Integrity: dup 0 · drops 0 · overruns 0")
        self.output_label = QLabel("Output: —")
        self.auxiliary_label = QLabel("Auxiliary: —")
        right.addWidget(self.signal_label)
        right.addWidget(self.frames_label)
        right.addWidget(self.format_label)
        right.addWidget(self.integrity_label)
        right.addWidget(self.output_label)
        right.addWidget(self.auxiliary_label)

        self.setStatusBar(QStatusBar())
        self.statusBar().showMessage("Discovering DeckLink and FFmpeg capabilities…")

    def _apply_config_to_ui(self) -> None:
        config = self.config
        self._set_combo(self.mode_combo, config.display_mode)
        self._set_combo(self.bit_depth, config.bit_depth)
        self._set_combo(self.aspect, config.aspect_ratio)
        self._set_combo(self.container, config.container)
        self._set_combo(self.video_codec, config.video_codec)
        self._set_combo(self.audio_codec, config.audio_codec)
        self._set_combo(self.audio_map, config.audio_mapping)
        self.identifier.setText(config.identifier)
        self.prefix.setText(config.prefix)
        self.duration.setValue(config.duration_seconds)
        self.output_dir.setText(config.output_dir)
        self.log_dir.setText(config.log_dir)
        self.ffmpeg_path.setText(config.ffmpeg_path)
        self.auto_detect.setChecked(config.enable_format_detection)
        self.frame_md5.setChecked(config.frame_md5)
        self._set_combo_data(
            self.qctools_mode,
            self._enum_value(getattr(config, "qctools_mode", QCToolsMode.OFF)),
        )
        self.access_mp4.setChecked(bool(getattr(config, "access_mp4", False)))
        self.timecode_vtt.setChecked(bool(getattr(config, "timecode_vtt", False)))
        self.embed_logs.setChecked(bool(getattr(config, "embed_logs", False)))
        self.technician.setText(str(getattr(config, "technician", "")))
        self._set_combo(
            self.recording_view,
            self._enum_value(
                getattr(config, "recording_view", PlaybackView.UNFILTERED)
            ),
        )
        self._set_combo(
            self.passthrough_view,
            self._enum_value(
                getattr(config, "passthrough_view", PlaybackView.UNFILTERED)
            ),
        )
        self.monitor_audio.setChecked(bool(getattr(config, "monitor_audio", True)))
        self._set_combo(
            self.scope_signal_range,
            self._enum_value(
                getattr(
                    config,
                    "scope_signal_range",
                    ScopeSignalRange.BROADCAST,
                )
            ),
        )
        self._set_combo(
            self.waveform_scale,
            self._enum_value(
                getattr(config, "waveform_scale", WaveformScale.DIGITAL)
            ),
        )
        self._apply_playback_capability_choices()
        self._apply_tool_capability_choices()

    def _ui_to_config(self) -> AppConfig:
        config = self.config
        config.device_name = self.device_combo.currentText()
        config.video_connection = self.video_conn.currentText()
        config.audio_connection = self.audio_conn.currentText()
        config.display_mode = self.mode_combo.currentText()
        config.bit_depth = self.bit_depth.currentText()
        config.aspect_ratio = self.aspect.currentText()
        config.container = self.container.currentText()
        config.video_codec = self.video_codec.currentText()
        config.audio_codec = self.audio_codec.currentText()
        config.audio_mapping = self.audio_map.currentText()
        config.identifier = self.identifier.text().strip()
        config.prefix = self.prefix.text()
        config.duration_seconds = float(self.duration.value())
        config.output_dir = self.output_dir.text().strip() or str(
            Path.home() / "Videos" / "vrecord"
        )
        config.log_dir = self.log_dir.text().strip()
        config.ffmpeg_path = resolve_ffmpeg_path(
            self.ffmpeg_path.text().strip() or "ffmpeg"
        )
        config.enable_format_detection = self.auto_detect.isChecked()
        config.frame_md5 = self.frame_md5.isChecked()
        config.qctools_mode = QCToolsMode(self.qctools_mode.currentData())
        config.access_mp4 = self.access_mp4.isChecked()
        config.timecode_vtt = self.timecode_vtt.isChecked()
        config.embed_logs = self.embed_logs.isChecked()
        config.technician = self.technician.text().strip()
        config.recording_view = PlaybackView(self.recording_view.currentText())
        config.passthrough_view = PlaybackView(self.passthrough_view.currentText())
        config.monitor_audio = self.monitor_audio.isChecked()
        config.scope_signal_range = ScopeSignalRange(
            self.scope_signal_range.currentText()
        )
        config.waveform_scale = WaveformScale(self.waveform_scale.currentText())
        return config

    @staticmethod
    def _set_combo(combo: QComboBox, value: str) -> None:
        index = combo.findText(value)
        if index >= 0:
            combo.setCurrentIndex(index)

    @staticmethod
    def _set_combo_data(combo: QComboBox, value: object) -> None:
        index = combo.findData(value)
        if index >= 0:
            combo.setCurrentIndex(index)

    @staticmethod
    def _enum_value(value: object) -> str:
        enum_value = getattr(value, "value", value)
        return str(enum_value)

    def _save_settings(self, *, announce: bool = True) -> None:
        try:
            self.config = self._ui_to_config()
            self.ffmpeg_path.setText(self.config.ffmpeg_path)
            save_config(self.config)
        except Exception as exc:  # noqa: BLE001
            QMessageBox.critical(self, "Could not save settings", str(exc))
            raise
        if announce:
            self.statusBar().showMessage("Settings saved")

    def _reset_settings(self) -> None:
        self.config = AppConfig()
        self.config.ffmpeg_path = resolve_ffmpeg_path("ffmpeg")
        self._apply_config_to_ui()
        save_config(self.config)
        self._refresh_devices()

    def _refresh_devices(self) -> None:
        if self.session.state.active:
            return
        self._discovery_generation += 1
        generation = self._discovery_generation
        self._discovering = True
        path = resolve_ffmpeg_path(
            self.ffmpeg_path.text().strip() or self.config.ffmpeg_path
        )
        self.ffmpeg_path.setText(path)
        self.refresh_btn.setEnabled(False)
        self._set_session_ui(self.session.state)
        self.statusBar().showMessage("Discovering devices and FFmpeg capabilities…")
        def discover() -> None:
            _initialize_discovery_thread()
            try:
                result = self._discover_worker(path)
            except Exception as exc:  # noqa: BLE001
                result = DiscoveryResult(
                    ffmpeg_path=path,
                    capabilities=FFmpegCapabilities(path, frozenset(), frozenset(), frozenset()),
                    ffmpeg_sources=(),
                    com_devices=(),
                    error=str(exc),
                )
            finally:
                _uninitialize_discovery_thread()
            self.discovery_ready.emit(generation, result)

        threading.Thread(
            target=discover,
            name=f"vrecord-discovery-{generation}",
            daemon=True,
        ).start()

    @staticmethod
    def _discover_worker(ffmpeg_path: str) -> DiscoveryResult:
        errors: list[str] = []
        capabilities = probe_ffmpeg_capabilities(ffmpeg_path)
        errors.extend(capabilities.probe_errors)
        sources: list[str] = []
        if capabilities.has_decklink:
            sources = list_decklink_sources(ffmpeg_path)
        try:
            devices = list_devices()
        except Exception as exc:  # noqa: BLE001
            devices = []
            errors.append(f"DeckLink COM discovery: {exc}")
        tools: ToolchainPaths | None = None
        try:
            tools = discover_toolchain(capture_ffmpeg_path=ffmpeg_path)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"Optional tool discovery: {exc}")
        playback_capabilities: PlaybackFilterCapabilities | None = None
        try:
            playback_capabilities = probe_ffplay_filter_capabilities(
                resolve_ffplay_path(ffmpeg_path) or ""
            )
        except Exception as exc:  # noqa: BLE001
            errors.append(f"ffplay filter discovery: {exc}")
        return DiscoveryResult(
            ffmpeg_path=ffmpeg_path,
            capabilities=capabilities,
            ffmpeg_sources=tuple(sources),
            com_devices=tuple(devices),
            error="; ".join(errors),
            tools=tools,
            playback_capabilities=playback_capabilities,
        )

    @Slot(int, object)
    def _apply_discovery(self, generation: int, payload: object) -> None:
        if generation != self._discovery_generation:
            return
        assert isinstance(payload, DiscoveryResult)
        self._capabilities = payload.capabilities
        self._toolchain = payload.tools
        self._playback_filter_capabilities = payload.playback_capabilities
        self._discovering = False
        self._com_devices = {device.index: device for device in payload.com_devices}
        self.session.cache_devices(list(payload.com_devices))
        self.session.cache_ffmpeg_sources(payload.ffmpeg_path, list(payload.ffmpeg_sources))

        self.device_combo.blockSignals(True)
        self.device_combo.clear()
        if payload.ffmpeg_sources:
            for source_position, source in enumerate(payload.ffmpeg_sources):
                device_index = self._matching_device_index(source, payload.com_devices)
                if (
                    device_index is None
                    and len(payload.ffmpeg_sources) == len(payload.com_devices)
                ):
                    device_index = payload.com_devices[source_position].index
                self.device_combo.addItem(source, device_index)
        else:
            for device in payload.com_devices:
                self.device_combo.addItem(device.display_name, device.index)
        if self.config.device_name:
            self._set_combo(self.device_combo, self.config.device_name)
        self.device_combo.blockSignals(False)
        self._refresh_connections()
        self._apply_capability_choices()
        self._apply_playback_capability_choices()
        self._apply_tool_capability_choices()
        self._set_session_ui(self.session.state)

        label = ffmpeg_capture_label(
            payload.ffmpeg_path,
            has_decklink=payload.capabilities.has_decklink,
        )
        count = len(payload.ffmpeg_sources or payload.com_devices)
        detail = f"{count} capture device(s)"
        if payload.error:
            detail += f" · {payload.error}"
        self.statusBar().showMessage(f"{label} · {detail}")
        if not count:
            self.preview.setText(
                "No DeckLink capture device found.\n"
                "Install Blackmagic Desktop Video and connect a card."
            )

    @staticmethod
    def _matching_device_index(
        source: str, devices: tuple[DeviceInfo, ...]
    ) -> int | None:
        for device in devices:
            if source.casefold() in {
                device.display_name.casefold(),
                device.model_name.casefold(),
            }:
                return device.index
        if len(devices) == 1:
            return devices[0].index
        return None

    def _refresh_connections(self) -> None:
        index = self.device_combo.currentData()
        device = self._com_devices.get(index) if isinstance(index, int) else None
        video_mask = device.available_video_connections if device else 0
        audio_mask = device.available_audio_connections if device else 0
        current_video = self.video_conn.currentText() or self.config.video_connection
        current_audio = self.audio_conn.currentText() or self.config.audio_connection
        self.video_conn.clear()
        for label, _ in video_connections_for_mask(video_mask):
            self.video_conn.addItem(label)
        self.audio_conn.clear()
        for label, _ in audio_connections_for_mask(audio_mask):
            self.audio_conn.addItem(label)
        self._set_combo(self.video_conn, current_video)
        self._set_combo(self.audio_conn, current_audio)

    def _apply_capability_choices(self) -> None:
        capabilities = self._capabilities
        if capabilities is None:
            return
        bit_depth = self.bit_depth.currentText() or "8 bit"
        for index in range(self.video_codec.count()):
            codec = self.video_codec.itemText(index)
            try:
                encoder, _ = required_encoders(codec, "24-bit PCM", bit_depth)
                enabled = encoder in capabilities.encoders
            except ValueError:
                enabled = False
            item = self.video_codec.model().item(index)
            if item is not None:
                item.setEnabled(enabled)
                item.setToolTip("" if enabled else f"{encoder} is unavailable")
        for index in range(self.audio_codec.count()):
            codec = self.audio_codec.itemText(index)
            try:
                _, encoder = required_encoders("FFV1 version 3", codec, bit_depth)
                enabled = encoder in capabilities.encoders
            except ValueError:
                enabled = False
            item = self.audio_codec.model().item(index)
            if item is not None:
                item.setEnabled(enabled)
                item.setToolTip("" if enabled else f"{encoder} is unavailable")
        for index in range(self.container.count()):
            container = self.container.itemText(index)
            muxer = CONTAINERS[container][1]
            item = self.container.model().item(index)
            if item is not None:
                enabled = muxer in capabilities.muxers
                item.setEnabled(enabled)
                item.setToolTip("" if enabled else f"{muxer} muxer is unavailable")
        self._apply_playback_capability_choices()
        self._apply_tool_capability_choices()

    def _playback_choice_context(self) -> PlaybackViewContext:
        """Build the audio portion of player context used by UI capability gates."""

        try:
            track_channels = audio_layout_for_mapping(
                self.audio_map.currentText()
            ).track_channels
        except ValueError:
            # Keep the settings window usable with an as-yet-unmigrated label.
            track_channels = (2,)
        return PlaybackViewContext(
            audio_track_channels=track_channels,
            audio_mapping=self.audio_map.currentText(),
            monitor_audio=self.monitor_audio.isChecked(),
        )

    @staticmethod
    def _phase_panel_tooltip(context: PlaybackViewContext) -> str:
        panels = phase_panels_for_context(context)
        available = tuple(panel.label for panel in panels if panel.available)
        if available:
            return (
                "Audio + Video includes separate phase-correlation and audio "
                "vectorscope panels for " + ", ".join(available) + "."
            )
        return (
            "Audio + Video keeps the audio vectorscope, but its separate phase "
            "panel will show 'Phase unavailable (mono)' for this mono layout."
        )

    def _apply_playback_capability_choices(self) -> None:
        context = self._playback_choice_context()
        phase_tooltip = self._phase_panel_tooltip(context)
        capabilities = self._playback_filter_capabilities
        if capabilities is None:
            for combo in (self.recording_view, self.passthrough_view):
                for index in range(combo.count()):
                    item = combo.model().item(index)
                    if item is not None:
                        item.setEnabled(True)
                        pending = "Player filter capabilities not checked yet"
                        if combo.itemText(index) == "Audio + Video":
                            pending += ". " + phase_tooltip
                        item.setToolTip(pending)
                combo.setToolTip("Player filter capabilities not checked yet")
            return

        availability = playback_view_availability(capabilities, context)
        for combo in (self.recording_view, self.passthrough_view):
            selected_reason = ""
            selected_note = ""
            for index in range(combo.count()):
                view = combo.itemText(index)
                state = availability[view]
                item = combo.model().item(index)
                if item is not None:
                    item.setEnabled(state.available)
                    item.setToolTip(
                        phase_tooltip
                        if view == "Audio + Video" and state.available
                        else state.reason
                    )
                if index == combo.currentIndex() and not state.available:
                    selected_reason = state.reason
                elif index == combo.currentIndex() and view == "Audio + Video":
                    selected_note = phase_tooltip
            if selected_reason:
                combo.setToolTip(selected_reason)
            elif selected_note:
                combo.setToolTip(selected_note)
            elif capabilities.ffplay_path:
                combo.setToolTip(f"Playback filters checked with {capabilities.ffplay_path}")
            else:
                combo.setToolTip(capabilities.error or "ffplay is unavailable")

    def _apply_tool_capability_choices(self) -> None:
        tools = self._toolchain
        matroska = self.container.currentText() == "Matroska"
        if tools is None:
            for index in range(self.qctools_mode.count()):
                item = self.qctools_mode.model().item(index)
                if item is not None:
                    item.setEnabled(True)
                    item.setToolTip("Optional tool capabilities not checked yet")
            self.access_mp4.setEnabled(True)
            self.timecode_vtt.setEnabled(True)
            self.embed_logs.setEnabled(matroska)
            pending = "Optional tool capabilities not checked yet"
            self.access_mp4.setToolTip(pending)
            self.timecode_vtt.setToolTip(pending)
            self.embed_logs.setToolTip(
                pending if matroska else "Log embedding is available for Matroska only"
            )
            self.tool_status_label.setText(pending)
            return

        qctools_available = tools.has_qctools
        if not tools.qcli:
            qctools_reason = "qcli was not found"
        elif not tools.qctools_graph_jpeg:
            qctools_reason = "Qt JPEG writing is unavailable for the QC graph image"
        else:
            qctools_reason = (
                f"QCTools CLI: {tools.qcli}; creates the report, compressed XML, "
                "and QC graph JPEG"
            )
        for index in range(self.qctools_mode.count()):
            item = self.qctools_mode.model().item(index)
            if item is None:
                continue
            enabled = index == 0 or qctools_available
            item.setEnabled(enabled)
            item.setToolTip(
                qctools_reason
                if index
                else "Do not create QCTools report, XML, or QC graph JPEG"
            )

        simultaneous_access = bool(
            self._capabilities is not None
            and self._capabilities.supports_access_mp4
        )
        access_container_ok = self.container.currentText() != "MP4"
        access_available = access_container_ok and (
            tools.has_access_encoder or simultaneous_access
        )
        self.access_mp4.setEnabled(access_available)
        if not access_container_ok:
            access_tooltip = "Access MP4 is unavailable when the preservation output is MP4"
        elif simultaneous_access:
            access_tooltip = "The selected DeckLink FFmpeg can create Access MP4 during capture"
        elif tools.has_access_encoder:
            access_tooltip = (
                f"Post-capture FFmpeg/ffprobe: {tools.processing_ffmpeg} / "
                f"{tools.processing_ffprobe}"
            )
        else:
            access_tooltip = (
                "A processing FFmpeg with libx264, AAC, MP4, bwdif and format "
                "filters plus a matching ffprobe is required"
            )
        self.access_mp4.setToolTip(access_tooltip)

        self.timecode_vtt.setEnabled(True)
        self.timecode_vtt.setToolTip(
            "Generated by vrecord's built-in DeckLink timecode parser"
        )

        embed_available = matroska and tools.has_matroska_tools
        self.embed_logs.setEnabled(embed_available)
        if not matroska:
            embed_reason = "Log embedding is available for Matroska only"
        elif not tools.has_matroska_tools:
            embed_reason = "mkvpropedit and mkvmerge are required to embed logs"
        else:
            embed_reason = (
                f"Matroska tools: {tools.mkvpropedit}; {tools.mkvmerge}"
            )
        self.embed_logs.setToolTip(embed_reason)

        self.tool_status_label.setText(
            "QCTools: "
            + (
                "available (report + XML + graph)"
                if qctools_available
                else "unavailable"
            )
            + " Â· Access MP4: "
            + ("available" if access_available else "unavailable")
            + " Â· Matroska tools: "
            + ("available" if tools.has_matroska_tools else "unavailable")
        )

    def _browse_output(self) -> None:
        path = QFileDialog.getExistingDirectory(
            self, "Output folder", self.output_dir.text()
        )
        if path:
            self.output_dir.setText(path)

    def _browse_log(self) -> None:
        start = self.log_dir.text() or self.output_dir.text()
        path = QFileDialog.getExistingDirectory(self, "Log folder", start)
        if path:
            self.log_dir.setText(path)

    def _choose_ffmpeg(self) -> None:
        start = self.ffmpeg_path.text().strip()
        if not start or not Path(start).is_file():
            start = str(Path.home())
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Select ffmpeg-ma.exe or ffmpeg.exe",
            start,
            "FFmpeg (ffmpeg-ma.exe ffmpeg.exe);;Executable (*.exe);;All (*.*)",
        )
        if path:
            self.ffmpeg_path.setText(path)
            self._on_ffmpeg_path_edited()

    def _on_ffmpeg_path_edited(self) -> None:
        self.config.ffmpeg_path = resolve_ffmpeg_path(
            self.ffmpeg_path.text().strip() or "ffmpeg"
        )
        self.ffmpeg_path.setText(self.config.ffmpeg_path)
        self._refresh_devices()

    def _selected_device_index(self) -> int | None:
        value = self.device_combo.currentData()
        return value if isinstance(value, int) else None

    def _start_passthrough(self) -> None:
        try:
            self._save_settings(announce=False)
            self._preview_worker.set_presentation_aspect(self.config.aspect_ratio)
            self.session.start_passthrough_async(
                self.config,
                device_index=self._selected_device_index(),
            )
        except Exception as exc:  # noqa: BLE001
            QMessageBox.critical(self, "Passthrough failed", str(exc))
            return
        self._set_session_ui(SessionState.STARTING)

    def _start_record(self) -> None:
        try:
            self._save_settings(announce=False)
            assessment = assess_storage(
                Path(self.config.output_dir),
                display_mode=self.config.display_mode,
                bit_depth=self.config.bit_depth,
                video_codec=self.config.video_codec,
                duration_seconds=self.config.duration_seconds,
                access_mp4=self.config.access_mp4,
                qctools=self.config.qctools_mode is not QCToolsMode.OFF,
                timecode_sidecars=self.config.timecode_vtt,
            )
        except Exception as exc:  # noqa: BLE001
            QMessageBox.critical(self, "Record preflight failed", str(exc))
            return
        if assessment.insufficient:
            required = (assessment.required_bytes or 0) / GIB
            free = assessment.free_bytes / GIB
            QMessageBox.critical(
                self,
                "Not enough disk space",
                f"This duration needs at least {required:.1f} GiB for uncompressed "
                f"capture, but only {free:.1f} GiB is free.",
            )
            return
        if assessment.warn_low_space:
            free = assessment.free_bytes / GIB
            auxiliary = assessment.auxiliary_bytes / GIB
            auxiliary_text = (
                f" Optional sidecars may use about {auxiliary:.1f} GiB."
                if auxiliary
                else ""
            )
            answer = QMessageBox.warning(
                self,
                "Low disk space",
                f"Only {free:.1f} GiB is free in the output volume."
                f"{auxiliary_text} Continue?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
        if requires_high_load_confirmation(self.config, self._capabilities):
            answer = QMessageBox.warning(
                self,
                "High capture load",
                "Concurrent QCTools, simultaneous Access MP4, and an analytical "
                "playback view are all enabled. This can substantially increase "
                "CPU and disk load during preservation capture. Continue?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
        try:
            self.session.start_record_async(
                self.config,
                device_index=self._selected_device_index(),
            )
        except Exception as exc:  # noqa: BLE001
            QMessageBox.critical(self, "Record failed", str(exc))
            return
        self.preview.setPixmap(QPixmap())
        self.preview.setText("Starting native/COM capture preflight…")
        self._set_session_ui(SessionState.STARTING)

    def _stop(self) -> None:
        self.session.stop_async(reason="user_stop")
        self._set_session_ui(SessionState.STOPPING)

    def _set_session_ui(self, state: SessionState) -> None:
        active = state.active
        self.device_box.setEnabled(not active)
        self.output_box.setEnabled(not active)
        self.playback_box.setEnabled(not active)
        self.sidecars_box.setEnabled(not active)
        self.metadata_box.setEnabled(not active)
        self.refresh_btn.setEnabled(not active and not self._discovering)
        self.pass_btn.setEnabled(not active and not self._discovering)
        self.record_btn.setEnabled(not active and not self._discovering)
        # Stop/Escape remains an idempotent cancellation request while an
        # auxiliary subprocess is running in FINALIZING.
        self.stop_btn.setEnabled(active)
        self.act_save.setEnabled(not active)
        self.act_reset.setEnabled(not active)
        self.act_ffmpeg.setEnabled(not active)

    def _on_preview_frame(self, frame: CapturedFrame) -> None:
        self._preview_worker.submit(frame)

    def _on_preview_converted(self, image: QImage | None, has_signal: bool) -> None:
        self.image_ready.emit(image, has_signal)

    @Slot(object, bool)
    def _apply_preview_image(self, image: object, has_signal: bool) -> None:
        if self.session.stats.backend == "decklink" and self.session.state.active:
            return
        if not has_signal or image is None:
            self.preview.setText("No input signal")
            self.preview.setPixmap(QPixmap())
            return
        assert isinstance(image, QImage)
        pixmap = QPixmap.fromImage(image)
        self.preview.setPixmap(
            pixmap.scaled(
                self.preview.size(),
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.FastTransformation,
            )
        )
        self.preview.setText("")

    @Slot(str)
    def _on_status(self, message: str) -> None:
        self.statusBar().showMessage(message)

    @Slot(object)
    def _on_session_result(self, payload: object) -> None:
        assert isinstance(payload, SessionResult)
        self._set_session_ui(SessionState.IDLE)
        self._last_log_path = payload.log_path
        has_log = bool(self._last_log_path and self._last_log_path.exists())
        self.open_log_btn.setEnabled(has_log)
        self.act_open_log.setEnabled(has_log)
        completion = payload.message
        if payload.qctools_graph_path is not None:
            completion += f" · QC graph: {payload.qctools_graph_path.name}"
        self.statusBar().showMessage(completion)
        if (
            not self._closing
            and payload.outcome in {SessionOutcome.FAILURE, SessionOutcome.WARNING}
        ):
            self._show_result_dialog(payload)

    def _show_result_dialog(self, result: SessionResult) -> None:
        box = QMessageBox(self)
        box.setWindowTitle(
            "Recording failed"
            if result.outcome is SessionOutcome.FAILURE
            else "Recording completed with warnings"
        )
        box.setIcon(
            QMessageBox.Icon.Critical
            if result.outcome is SessionOutcome.FAILURE
            else QMessageBox.Icon.Warning
        )
        details = [result.message]
        details.extend(
            error for error in result.errors if error not in result.message
        )
        details.extend(result.warnings)
        if result.signed_exit_code is not None:
            details.append(
                f"FFmpeg exit: {result.signed_exit_code} "
                f"(raw {result.raw_exit_code})"
            )
        if result.recovery_paths:
            details.append(
                "Recovery files retained:\n"
                + "\n".join(str(path) for path in result.recovery_paths)
            )
        box.setText("\n\n".join(details))
        open_button = None
        if result.log_path and result.log_path.exists():
            open_button = box.addButton("Open Log", QMessageBox.ButtonRole.ActionRole)
        box.addButton(QMessageBox.StandardButton.Close)
        box.exec()
        if open_button is not None and box.clickedButton() is open_button:
            self._open_path(result.log_path)

    def _tick_stats(self) -> None:
        stats = self.session.stats
        self._set_session_ui(stats.state)
        rate = ""
        if stats.fps is not None:
            rate = f" · {stats.fps:.1f} fps"
        if stats.speed:
            rate += f" · {stats.speed}"
        self.frames_label.setText(f"Frames: {stats.frames}{rate}")
        signal_text = {
            SignalStatus.UNKNOWN: "UNKNOWN",
            SignalStatus.OK: "OK",
            SignalStatus.NO_INPUT: "NO INPUT",
        }[stats.signal]
        self.signal_label.setText(f"Signal: {signal_text}")
        size = stats.frame_size or "—"
        pixel_format = stats.pixel_format or "—"
        backend = f" · {stats.backend}" if stats.backend else ""
        self.format_label.setText(f"Format: {size} {pixel_format}{backend}")
        overruns = (
            stats.input_buffer_overruns
            + stats.video_queue_overruns
            + stats.audio_queue_overruns
        )
        self.integrity_label.setText(
            f"Integrity: dup {stats.duplicate_frames} · drops {stats.dropped_frames} "
            f"· overruns {overruns}"
        )
        self.output_label.setText(f"Output: {stats.output_path or '—'}")
        selected_qc = self._enum_value(self.config.qctools_mode)
        selected_access = "requested" if self.config.access_mp4 else "off"
        effective_qc = stats.effective_qctools_mode or "off"
        effective_access = stats.effective_access_mode or "off"
        auxiliary = (
            f"QC {selected_qc} → {effective_qc} · "
            f"Access {selected_access} → {effective_access}"
        )
        if stats.monitor_status:
            auxiliary += f" · monitor {stats.monitor_status}"
        monitor_drops = stats.monitor_video_drops + stats.monitor_audio_drops
        if monitor_drops:
            auxiliary += f" ({monitor_drops} monitor drop(s))"
        if stats.monitor_dropped_bytes:
            auxiliary += f" ({stats.monitor_dropped_bytes} monitor byte(s) discarded)"
        if stats.postprocess_progress:
            auxiliary += f" · {stats.postprocess_progress}"
        self.auxiliary_label.setText(f"Auxiliary: {auxiliary}")

        notice = ""
        if stats.state in {
            SessionState.STARTING,
            SessionState.RECORDING,
            SessionState.STOPPING,
            SessionState.FINALIZING,
        } and stats.backend == "decklink":
            notice = (
                "Native FFmpeg owns the DeckLink input.\n"
                "Video is shown in ffplay; the in-app preview is intentionally blank."
                if stats.preview_external
                else "Native FFmpeg owns the DeckLink input.\nNo live player is available."
            )
        if notice != self._preview_notice:
            self.preview.setPixmap(QPixmap())
            if notice:
                self.preview.setText(notice)
            elif self._preview_notice:
                self.preview.setText("Preview stopped")
        self._preview_notice = notice

    def _open_last_log(self) -> None:
        self._open_path(self._last_log_path)

    @staticmethod
    def _open_path(path: Path | None) -> None:
        if path and path.exists():
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(path.resolve())))

    def _about(self) -> None:
        QMessageBox.information(
            self,
            "About",
            "vrecord for Windows (DeckLink-only)\n\n"
            "A native Windows rewrite of AMIA vrecord. Direct DeckLink recording "
            "uses FFmpeg; passthrough and the stock-FFmpeg fallback use the "
            "Blackmagic Desktop Video SDK.",
        )

    def keyPressEvent(self, event) -> None:  # noqa: N802
        if event.key() == Qt.Key.Key_Escape and self.session.state.active:
            self._stop()
            return
        super().keyPressEvent(event)

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802
        if self.session.state.active:
            if not self._closing:
                self._closing = True
                try:
                    self._save_settings(announce=False)
                except Exception:
                    pass
                future = self.session.stop_async(reason="application_close")
                future.add_done_callback(lambda _done: self.close_ready.emit())
            event.ignore()
            return
        if not self._shutdown_done:
            self._shutdown_done = True
            self._stats_timer.stop()
            try:
                self._preview_worker.stop()
            except Exception:
                pass
            self.session.shutdown(wait=False)
            if not self._closing:
                try:
                    self._save_settings(announce=False)
                except Exception:
                    pass
        event.accept()
