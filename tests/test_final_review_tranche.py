from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from app.config import AppConfig
from app.ffmpeg.capabilities import FFmpegCapabilities, PreflightResult
from app.main_window import MainWindow
from app.session import CaptureSession
from app.session_types import SessionState


class SessionPreflightMappingTests(unittest.TestCase):
    def test_session_passes_selected_audio_mapping_to_exact_preflight(self):
        with tempfile.TemporaryDirectory() as directory:
            config = AppConfig(
                output_dir=directory,
                log_dir=directory,
                identifier="mapping",
                ffmpeg_path="fake-ffmpeg",
                audio_mapping="2 Stereo Tracks (Channels 1 & 2 + 3 & 4)",
            )
            capabilities = FFmpegCapabilities(
                "fake-ffmpeg",
                encoders=frozenset({"ffv1", "pcm_s24le"}),
                muxers=frozenset({"matroska"}),
                devices=frozenset({"decklink"}),
            )
            session = CaptureSession()
            try:
                with patch(
                    "app.session.resolve_ffmpeg_path", return_value="fake-ffmpeg"
                ), patch.object(
                    CaptureSession, "_is_runnable", return_value=True
                ), patch(
                    "app.session.probe_ffmpeg_capabilities",
                    return_value=capabilities,
                ), patch(
                    "app.session.preflight_encode_combination",
                    return_value=PreflightResult(False, ("stop after preflight",)),
                ) as preflight:
                    started = session.start_record_async(config).result(timeout=5)
            finally:
                session.shutdown()

        self.assertFalse(started)
        self.assertEqual(
            preflight.call_args.kwargs["audio_mapping"], config.audio_mapping
        )


class DiscoveryRefreshGuardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        config = AppConfig(output_dir=self.temp_dir.name)
        with patch("app.main_window.load_config", return_value=config), patch(
            "app.main_window.resolve_ffmpeg_path", side_effect=lambda path: path or "ffmpeg"
        ), patch.object(MainWindow, "_refresh_devices", return_value=None):
            self.window = MainWindow()

    def tearDown(self):
        self.window._preview_worker.stop()
        self.window.session.shutdown()
        self.window.deleteLater()
        self.app.processEvents()
        self.temp_dir.cleanup()

    def test_refresh_stays_disabled_while_idle_discovery_is_running(self):
        self.window._discovering = True
        self.window.refresh_btn.setEnabled(False)

        self.window._set_session_ui(SessionState.IDLE)

        self.assertFalse(self.window.refresh_btn.isEnabled())
        self.assertFalse(self.window.pass_btn.isEnabled())
        self.assertFalse(self.window.record_btn.isEnabled())

        self.window._discovering = False
        self.window._set_session_ui(SessionState.IDLE)
        self.assertTrue(self.window.refresh_btn.isEnabled())


if __name__ == "__main__":
    unittest.main()
