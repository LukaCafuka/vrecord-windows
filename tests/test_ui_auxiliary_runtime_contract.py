from __future__ import annotations

import os
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication

import app.main_window as window_module
from app.config import AppConfig, PlaybackView, QCToolsMode
from app.ffmpeg.capabilities import FFmpegCapabilities
from app.ffmpeg.toolchain import ToolchainPaths
from app.main_window import MainWindow, requires_high_load_confirmation
from app.session_types import SessionOutcome, SessionResult, SessionState, SessionStats


def _capture_access_capabilities() -> FFmpegCapabilities:
    return FFmpegCapabilities(
        "decklink-ffmpeg",
        frozenset({"libx264", "aac"}),
        frozenset({"matroska", "mp4", "tee"}),
        frozenset({"decklink"}),
        filters=frozenset({"bwdif", "format"}),
    )


def test_high_load_confirmation_requires_three_live_branches() -> None:
    config = AppConfig(
        qctools_mode=QCToolsMode.CONCURRENT,
        access_mp4=True,
        recording_view=PlaybackView.VISUAL,
    )
    assert requires_high_load_confirmation(config, _capture_access_capabilities())
    config.recording_view = PlaybackView.UNFILTERED
    assert not requires_high_load_confirmation(config, _capture_access_capabilities())
    config.recording_view = PlaybackView.VISUAL
    config.qctools_mode = QCToolsMode.AFTER_RECORDING
    assert not requires_high_load_confirmation(config, _capture_access_capabilities())


def test_capture_ffmpeg_can_enable_access_and_stop_cancels_finalizing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(
        window_module,
        "load_config",
        lambda: AppConfig(output_dir=str(tmp_path)),
    )
    monkeypatch.setattr(window_module, "resolve_ffmpeg_path", lambda path: path)
    monkeypatch.setattr(MainWindow, "_refresh_devices", lambda self: None)
    window = MainWindow()
    try:
        assert window.technician.maxLength() == 200
        window._capabilities = _capture_access_capabilities()
        window._toolchain = ToolchainPaths(None, None, None, None, None, None)
        window._apply_tool_capability_choices()
        assert window.access_mp4.isEnabled()
        assert "during capture" in window.access_mp4.toolTip()

        window.container.setCurrentText("MP4")
        window._apply_tool_capability_choices()
        assert not window.access_mp4.isEnabled()
        assert "preservation output is MP4" in window.access_mp4.toolTip()
        window.container.setCurrentText("Matroska")

        window._set_session_ui(SessionState.FINALIZING)
        assert window.stop_btn.isEnabled()

        window.config.qctools_mode = QCToolsMode.CONCURRENT
        window.config.access_mp4 = True
        window.session._stats = SessionStats(
            state=SessionState.FINALIZING,
            postprocess_progress="Generating Access MP4…",
            effective_qctools_mode="after_recording",
            effective_access_mode="after",
        )
        window._tick_stats()
        assert "after_recording" in window.auxiliary_label.text()
        assert "Generating Access MP4" in window.auxiliary_label.text()
    finally:
        window._preview_worker.stop()
        window.session.shutdown()
        window.deleteLater()
        app.processEvents()


def test_completion_status_names_qctools_graph(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(
        window_module,
        "load_config",
        lambda: AppConfig(output_dir=str(tmp_path)),
    )
    monkeypatch.setattr(window_module, "resolve_ffmpeg_path", lambda path: path)
    monkeypatch.setattr(MainWindow, "_refresh_devices", lambda self: None)
    window = MainWindow()
    graph = tmp_path / "capture_QC_output_graphs.jpeg"
    graph.write_bytes(b"jpeg")
    try:
        window._on_session_result(
            SessionResult(
                SessionOutcome.SUCCESS,
                "Recording completed",
                qctools_graph_path=graph,
            )
        )
        assert "capture_QC_output_graphs.jpeg" in window.statusBar().currentMessage()
    finally:
        window._preview_worker.stop()
        window.session.shutdown()
        window.deleteLater()
        app.processEvents()
