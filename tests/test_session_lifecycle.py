from __future__ import annotations

import threading
import time
from concurrent.futures import Future
from pathlib import Path
from types import SimpleNamespace

import app.session as session_module
from app.config import AppConfig
from app.ffmpeg.artifacts import prepare_capture
from app.ffmpeg.capabilities import FFmpegCapabilities, PreflightResult
from app.ffmpeg.audio_pcm import PCMSpoolResult
from app.ffmpeg.encoder import FFmpegEncoder
from app.ffmpeg.recorder_diagnostics import (
    FFmpegDiagnostics,
    RecorderTerminalInfo,
)
from app.session import CaptureSession, SessionMode
from app.session_types import SessionOutcome, SessionResult, SessionState, SessionStats


def _config(tmp_path: Path) -> AppConfig:
    return AppConfig(
        device_name="DeckLink Studio 4K",
        video_connection="Component",
        audio_connection="Analog",
        display_mode="PAL",
        bit_depth="8 bit",
        aspect_ratio="4/3",
        container="Matroska",
        video_codec="FFV1 version 3",
        audio_codec="24-bit PCM",
        audio_mapping="2 Stereo Tracks (Channels 1 & 2 + 3 & 4)",
        output_dir=str(tmp_path),
        log_dir=str(tmp_path),
        identifier="instant",
        ffmpeg_path="fake-ffmpeg",
        frame_md5=True,
    )


def test_instant_minus_22_cannot_leave_session_recording(
    tmp_path: Path, monkeypatch
) -> None:
    config = _config(tmp_path)
    monkeypatch.setattr(session_module, "resolve_ffmpeg_path", lambda _path: "fake-ffmpeg")
    monkeypatch.setattr(CaptureSession, "_is_runnable", staticmethod(lambda _path: True))
    monkeypatch.setattr(
        session_module,
        "probe_ffmpeg_capabilities",
        lambda _path: FFmpegCapabilities(
            "fake-ffmpeg",
            frozenset({"ffv1", "pcm_s24le"}),
            frozenset({"matroska"}),
            frozenset({"decklink"}),
        ),
    )
    monkeypatch.setattr(
        session_module,
        "preflight_encode_combination",
        lambda *_args, **_kwargs: PreflightResult(True),
    )
    monkeypatch.setattr(session_module, "resolve_ffplay_path", lambda _path: None)

    class InstantFailRecorder:
        recorder_id = 404

        def __init__(self, _cmd, **kwargs):
            self.generation = kwargs["generation"]
            self._on_terminal = kwargs["on_terminal"]
            self.log_path = kwargs["log_path"]
            self.terminal_info = None

        def start(self):
            info = RecorderTerminalInfo(
                recorder_id=self.recorder_id,
                generation=self.generation,
                raw_exit_code=4294967274,
                signed_exit_code=-22,
                stop_reason="ffmpeg_failure",
                log_path=self.log_path,
                diagnostics=FFmpegDiagnostics(),
                stderr_tail="Invalid argument\n",
                failed=True,
                failure_reason="FFmpeg exited with code -22",
            )
            self.terminal_info = info
            # Deliberately fire before start() returns to reproduce the old race.
            self._on_terminal(info)

        def stop(self, **_kwargs):
            return -22

        def wait(self, _timeout=None):
            return self.terminal_info

    monkeypatch.setattr(session_module, "DirectFFmpegRecorder", InstantFailRecorder)

    session = CaptureSession()
    session.cache_ffmpeg_sources("fake-ffmpeg", [config.device_name])
    completed = threading.Event()
    results = []
    session.set_result_callback(lambda result: (results.append(result), completed.set()))
    try:
        assert session.start_record_async(config).result(timeout=5)
        assert completed.wait(5)
        assert session.state is SessionState.IDLE
        assert results[-1].outcome is SessionOutcome.FAILURE
        assert results[-1].signed_exit_code == -22
        assert "-22" in results[-1].message
    finally:
        session.shutdown()


def test_repeated_stop_releases_passthrough_device_once() -> None:
    class Device:
        calls = 0

        def stop_capture(self):
            self.calls += 1
            time.sleep(0.05)

    session = CaptureSession()
    device = Device()
    session._generation = 1
    session._device = device
    session._session_kind = SessionMode.PASSTHROUGH
    session._set_state(SessionState.PASSTHROUGH)
    try:
        first = session.stop_async()
        second = session.stop_async()
        assert first.result(timeout=5) is None
        assert second.result(timeout=5) is None
        assert device.calls == 1
        assert session.state is SessionState.IDLE
    finally:
        session.shutdown()


def test_completion_clears_stale_postprocess_progress() -> None:
    session = CaptureSession()
    session._generation = 1
    session._stats = SessionStats(
        state=SessionState.FINALIZING,
        postprocess_stage="embed_logs",
        postprocess_progress="Embedding capture logs in Matroska…",
    )
    try:
        result = session._complete_result(
            1,
            SessionResult(
                outcome=SessionOutcome.SUCCESS,
                message="Recording completed and validated",
            ),
        )
        assert result.outcome is SessionOutcome.SUCCESS
        assert session.stats.state is SessionState.IDLE
        assert session.stats.postprocess_stage == ""
        assert session.stats.postprocess_progress == ""
    finally:
        session.shutdown()


def test_com_remux_failure_retains_video_pcm_and_logs(
    tmp_path: Path, monkeypatch
) -> None:
    config = _config(tmp_path)
    config.frame_md5 = False
    prepared = prepare_capture(
        output_dir=tmp_path,
        log_dir=tmp_path,
        identifier="recovery",
        prefix="",
        container=config.container,
        video_codec=config.video_codec,
        audio_codec=config.audio_codec,
        bit_depth=config.bit_depth,
        display_mode=config.display_mode,
        audio_mapping=config.audio_mapping,
        aspect_ratio=config.aspect_ratio,
        frame_md5=False,
    )
    prepared.artifacts.video_temp.write_bytes(b"recoverable video")
    prepared.artifacts.audio_pcm.write_bytes(b"recoverable pcm")
    prepared.artifacts.input_log.write_text("encoder log\n", encoding="utf-8")
    prepared.artifacts.options_log.write_text("options\n", encoding="utf-8")

    class Spool:
        sample_format = "s32le"
        sample_rate = 48000
        channels = 8

        def stop(self):
            return PCMSpoolResult(4800, 4800 * 32, 0, 0)

    session = CaptureSession()
    session._generation = 1
    session._session_kind = SessionMode.RECORD
    session._prepared = prepared
    session._plan = prepared.plan
    session._config = config
    session._input_log_owned = True
    session._options_log_owned = True
    session._audio_spool = Spool()
    session._set_state(SessionState.STOPPING)
    monkeypatch.setattr(
        session,
        "_remux_raw_pcm",
        lambda _spool: (_ for _ in ()).throw(RuntimeError("forced remux failure")),
    )
    try:
        result = session._finalize_com(1, "user_stop")
        assert result is not None
        assert result.outcome is SessionOutcome.FAILURE
        assert prepared.artifacts.video_temp.exists()
        assert prepared.artifacts.audio_pcm.exists()
        assert prepared.artifacts.input_log.exists()
        assert prepared.artifacts.options_log.exists()
        assert prepared.artifacts.video_temp in result.recovery_paths
        assert prepared.artifacts.audio_pcm in result.recovery_paths
    finally:
        session.shutdown()


def test_com_duration_timer_requests_serialized_stop(tmp_path: Path, monkeypatch) -> None:
    config = _config(tmp_path)
    config.duration_seconds = 3
    config.frame_md5 = False
    prepared = prepare_capture(
        output_dir=tmp_path,
        log_dir=tmp_path,
        identifier="duration",
        prefix="",
        container=config.container,
        video_codec=config.video_codec,
        audio_codec=config.audio_codec,
        bit_depth=config.bit_depth,
        display_mode=config.display_mode,
        audio_mapping=config.audio_mapping,
        aspect_ratio=config.aspect_ratio,
        frame_md5=False,
    )

    class Device:
        audio_channel_count = 8
        audio_sample_bytes = 4

        def __init__(self, _info):
            pass

        def set_frame_callback(self, _callback):
            pass

        def set_status_callback(self, _callback):
            pass

        def prepare_input(self, **kwargs):
            assert kwargs["require_audio"] is True

        def set_freeze_format(self, _freeze):
            pass

        def begin_streams(self):
            pass

        def stop_capture(self):
            pass

    class Spool:
        dropped_packets = 0

        def __init__(self, *_args, **_kwargs):
            pass

        def start(self):
            pass

        def stop(self):
            return PCMSpoolResult(1, 32, 0, 0)

    class Encoder:
        dropped_video_frames = 0

        def __init__(self, **_kwargs):
            pass

        def start(self):
            pass

    timers = []

    class Timer:
        def __init__(self, interval, callback):
            self.interval = interval
            self.callback = callback
            self.daemon = False
            self.cancelled = False
            timers.append(self)

        def start(self):
            pass

        def cancel(self):
            self.cancelled = True

    monkeypatch.setattr(session_module, "DeckLinkInputDevice", Device)
    monkeypatch.setattr(session_module, "AsyncPCMSpool", Spool)
    monkeypatch.setattr(session_module, "FFmpegEncoder", Encoder)
    monkeypatch.setattr(session_module.threading, "Timer", Timer)

    session = CaptureSession()
    session._generation = 1
    session._session_kind = SessionMode.RECORD
    session._prepared = prepared
    session._plan = prepared.plan
    session._config = config
    monkeypatch.setattr(session, "_write_options_log", lambda *_args: None)
    reasons = []

    def finalize(generation, reason):
        reasons.append((generation, reason))
        session._completed_generations.add(generation)
        session._set_state(SessionState.IDLE)
        return None

    monkeypatch.setattr(session, "_finalize_com", finalize)
    try:
        session._start_com_record(config, object(), prepared, 1)
        assert timers and timers[0].interval == 3
        timers[0].callback()
        assert session._stop_future is not None
        session._stop_future.result(timeout=5)
        assert reasons == [(1, "duration")]
        assert timers[0].cancelled
    finally:
        session.shutdown()


def test_com_encoder_close_drains_every_accepted_video_frame() -> None:
    encoder = FFmpegEncoder(
        ffmpeg_path="ffmpeg",
        plan=SimpleNamespace(),
        audio_pipe_path=None,
    )
    written = []
    encoder._proc = SimpleNamespace(poll=lambda: None, stdin=None)
    encoder._write_stdin = lambda data: (written.append(data) or True)
    encoder._writer_thread = threading.Thread(target=encoder._write_loop)
    encoder._writer_thread.start()
    for number in range(8):
        encoder._video_q.put(bytes([number]))

    encoder.close_stdin(drain_timeout=2)

    assert written == [bytes([number]) for number in range(8)]
    assert encoder.dropped_video_frames == 0


def test_terminal_future_is_submitted_while_session_lock_is_held() -> None:
    session = CaptureSession()
    real_control = session._control
    lock_observations: list[bool] = []

    class InspectingControl:
        def submit(self, _callable, *_args):
            lock_observations.append(session._lock._is_owned())
            future: Future[None] = Future()
            future.set_result(None)
            return future

    session._control = InspectingControl()
    info = RecorderTerminalInfo(
        recorder_id=1,
        generation=1,
        raw_exit_code=0,
        signed_exit_code=0,
        stop_reason="completed",
        log_path=None,
        diagnostics=FFmpegDiagnostics(),
        stderr_tail="",
    )
    try:
        session._on_recorder_terminal(info)
        assert lock_observations == [True]
        assert session._stop_future is not None
    finally:
        session._control = real_control
        session.shutdown()
