from __future__ import annotations

import os
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication

import app.main_window as window_module
from app.config import AppConfig
from app.decklink.constants import bmdAudioConnectionAnalog, bmdVideoConnectionComponent
from app.decklink.discovery import DeviceInfo
from app.ffmpeg.capabilities import FFmpegCapabilities
from app.main_window import DiscoveryResult, MainWindow
from app.session_types import (
    SessionOutcome,
    SessionResult,
    SessionState,
    SessionStats,
)


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


@pytest.fixture
def window(tmp_path: Path, monkeypatch, qapp):
    config = AppConfig(output_dir=str(tmp_path), frame_md5=True)
    monkeypatch.setattr(window_module, "load_config", lambda: config)
    monkeypatch.setattr(window_module, "resolve_ffmpeg_path", lambda path: path or "ffmpeg")
    monkeypatch.setattr(MainWindow, "_refresh_devices", lambda self: None)
    monkeypatch.setattr(MainWindow, "_save_settings", lambda self, **_kwargs: None)
    widget = MainWindow()
    yield widget
    widget._preview_worker.stop()
    widget.session.shutdown()
    widget.deleteLater()
    qapp.processEvents()


def test_every_capture_control_locks_for_all_active_states(window: MainWindow) -> None:
    for state in (
        SessionState.STARTING,
        SessionState.RECORDING,
        SessionState.STOPPING,
        SessionState.FINALIZING,
    ):
        window._set_session_ui(state)
        assert not window.device_box.isEnabled()
        assert not window.output_box.isEnabled()
        assert not window.refresh_btn.isEnabled()
        assert not window.act_save.isEnabled()
        assert not window.act_reset.isEnabled()
        assert not window.act_ffmpeg.isEnabled()
    window._set_session_ui(SessionState.IDLE)
    assert window.device_box.isEnabled()
    assert window.output_box.isEnabled()


def test_device_selection_rebuilds_video_and_audio_capability_choices(
    window: MainWindow,
) -> None:
    device = DeviceInfo(
        index=7,
        display_name="DeckLink Studio 4K",
        model_name="DeckLink Studio 4K",
        supports_format_detection=True,
        available_video_connections=bmdVideoConnectionComponent,
        deck_link=None,
        available_audio_connections=bmdAudioConnectionAnalog,
    )
    capabilities = FFmpegCapabilities(
        "ffmpeg-ma",
        frozenset({"ffv1", "pcm_s24le", "rawvideo", "v210", "flac", "aac"}),
        frozenset({"matroska", "mov", "avi", "mxf", "mp4"}),
        frozenset({"decklink"}),
    )
    window._discovery_generation = 1
    window._discovering = True
    window._apply_discovery(
        1,
        DiscoveryResult(
            ffmpeg_path="ffmpeg-ma",
            capabilities=capabilities,
            ffmpeg_sources=(device.display_name,),
            com_devices=(device,),
        ),
    )
    assert window.device_combo.currentData() == 7
    assert [window.video_conn.itemText(i) for i in range(window.video_conn.count())] == [
        "Component"
    ]
    assert [window.audio_conn.itemText(i) for i in range(window.audio_conn.count())] == [
        "Analog"
    ]


def test_default_framemd5_and_native_preview_notice_are_honest(
    window: MainWindow,
) -> None:
    assert window.frame_md5.isChecked()
    with window.session._lock:
        window.session._state = SessionState.RECORDING
        window.session._stats = SessionStats(
            state=SessionState.RECORDING,
            backend="decklink",
            preview_external=True,
            output_path="capture.mkv",
        )
    window._tick_stats()
    assert "ffplay" in window.preview.text()
    assert "intentionally blank" in window.preview.text()
    assert window.signal_label.text() == "Signal: UNKNOWN"
    window.session._set_state(SessionState.IDLE)
    window._tick_stats()
    assert window.preview.text() == "Preview stopped"


def test_completion_message_remains_visible_and_open_log_is_enabled(
    window: MainWindow, tmp_path: Path
) -> None:
    log_path = tmp_path / "capture_vrecord_input.log"
    log_path.write_text("log", encoding="utf-8")
    result = SessionResult(
        outcome=SessionOutcome.SUCCESS,
        message="Recording completed and validated",
        input_log_path=log_path,
    )
    window._on_session_result(result)
    window._tick_stats()
    assert window.statusBar().currentMessage() == "Recording completed and validated"
    assert window.open_log_btn.isEnabled()
    assert window.act_open_log.isEnabled()


def test_window_close_does_not_block_on_result_dialog(
    window: MainWindow, monkeypatch
) -> None:
    shown: list[SessionResult] = []
    monkeypatch.setattr(window, "_show_result_dialog", shown.append)
    window._closing = True
    result = SessionResult(
        outcome=SessionOutcome.FAILURE,
        message="Capture failed while closing",
        errors=("forced failure",),
    )
    window._on_session_result(result)
    assert shown == []
    assert window.statusBar().currentMessage() == result.message
    window._closing = False
