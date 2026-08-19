from __future__ import annotations

from pathlib import Path

import app.session as session_module
from app.config import AppConfig, QCToolsMode
from app.ffmpeg.artifacts import prepare_capture
from app.ffmpeg.nut_fanout import StreamConsumerResult
from app.ffmpeg.qctools import CancellableProcessResult
from app.ffmpeg.recorder_diagnostics import FFmpegDiagnostics, RecorderTerminalInfo
from app.ffmpeg.toolchain import ToolchainPaths
from app.ffmpeg.validation import ValidationResult
from app.session import CaptureSession
from app.session_types import (
    PostProcessStage,
    PostProcessStatus,
    SessionOutcome,
    SessionResult,
    SessionState,
)


def _config(tmp_path: Path, identifier: str) -> AppConfig:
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
        identifier=identifier,
        frame_md5=True,
    )


def _prepared(config: AppConfig, **optional):
    return prepare_capture(
        output_dir=Path(config.output_dir),
        log_dir=Path(config.log_dir),
        identifier=config.identifier,
        prefix="",
        container=config.container,
        video_codec=config.video_codec,
        audio_codec=config.audio_codec,
        bit_depth=config.bit_depth,
        display_mode=config.display_mode,
        audio_mapping=config.audio_mapping,
        aspect_ratio=config.aspect_ratio,
        frame_md5=config.frame_md5,
        **optional,
    )


def test_result_log_records_published_qctools_graph(tmp_path: Path) -> None:
    config = _config(tmp_path, "result-graph")
    config.qctools_mode = QCToolsMode.AFTER_RECORDING
    prepared = _prepared(config, qctools_mode=config.qctools_mode)
    prepared.artifacts.options_log.write_text("initial_options=true\n", encoding="utf-8")
    assert prepared.artifacts.qctools_graph is not None
    prepared.artifacts.qctools_graph.write_bytes(b"jpeg")

    session = CaptureSession()
    session._prepared = prepared
    session._options_log_owned = True
    try:
        session._append_result_log(
            SessionResult(
                SessionOutcome.SUCCESS,
                "complete",
                options_log_path=prepared.artifacts.options_log,
                qctools_graph_path=prepared.artifacts.qctools_graph,
            )
        )
        options = prepared.artifacts.options_log.read_text(encoding="utf-8")
        assert f"qctools_graph_file={prepared.artifacts.qctools_graph}" in options
    finally:
        session.shutdown()


def test_fanout_ffplay_start_error_persists_monitor_warning_and_status(
    tmp_path: Path,
) -> None:
    session = CaptureSession()
    session._generation = 17
    session._config = _config(tmp_path, "monitor-start")
    session._set_state(SessionState.RECORDING)
    statuses: list[str] = []
    session.set_status_callback(statuses.append)
    result = StreamConsumerResult(
        name="ffplay",
        command=("missing-ffplay", "-"),
        started=False,
        dropped_bytes=4096,
        start_error="The system cannot find the file specified",
    )
    try:
        session._on_stream_consumer_result(17, result)

        assert session.stats.monitor_status == "warning"
        assert session.stats.monitor_dropped_bytes == 4096
        assert len(session._monitor_warnings) == 1
        assert "could not start" in session._monitor_warnings[0]
        assert "recording continues" in session._monitor_warnings[0]
        assert statuses[-1].startswith("Warning:")

        auxiliary = session._run_auxiliary_pipeline()
        assert auxiliary.warnings == tuple(session._monitor_warnings)
        assert "cannot find the file" in auxiliary.warnings[0]
        assert session.stats.monitor_status == "warning"
    finally:
        session.shutdown()


def test_clean_ffplay_close_during_starting_requests_capture_stop(
    tmp_path: Path,
    monkeypatch,
) -> None:
    session = CaptureSession()
    session._generation = 18
    session._config = _config(tmp_path, "monitor-close-during-start")
    session._set_state(SessionState.STARTING)
    requested: list[str] = []
    monkeypatch.setattr(
        session,
        "stop_async",
        lambda *, reason: requested.append(reason),
    )
    result = StreamConsumerResult(
        name="ffplay",
        command=("ffplay", "-"),
        started=True,
        raw_exit_code=0,
        signed_exit_code=0,
        source_ended=False,
    )
    try:
        session._on_stream_consumer_result(18, result)
        assert requested == ["player_exit"]
        assert session.stats.monitor_status == "closed"
    finally:
        session._set_state(SessionState.IDLE)
        session.shutdown()


def test_concurrent_qctools_failure_records_after_recording_fallback(
    tmp_path: Path,
    monkeypatch,
) -> None:
    config = _config(tmp_path, "qc-fallback")
    config.qctools_mode = QCToolsMode.CONCURRENT
    prepared = _prepared(config, qctools_mode=config.qctools_mode)
    prepared.artifacts.options_log.write_text("initial_options=true\n", encoding="utf-8")

    session = CaptureSession()
    session._config = config
    session._prepared = prepared
    session._plan = prepared.plan
    session._options_log_owned = True
    session._effective_qctools_mode = QCToolsMode.CONCURRENT
    session._toolchain = ToolchainPaths(
        qcli="qcli",
        mkvpropedit=None,
        mkvmerge=None,
        processing_ffmpeg=None,
        processing_ffprobe="ffprobe",
    )

    def fail_after_recording(command, *, stage, timeout=None):
        assert stage is PostProcessStage.QCTOOLS
        assert timeout is None
        assert command[command.index("-i") + 1] == str(prepared.artifacts.final_path)
        return CancellableProcessResult(
            tuple(command),
            raw_exit_code=1,
            signed_exit_code=1,
            stderr="qcli retry failed",
            duration_seconds=0.02,
        )

    monkeypatch.setattr(session, "_run_aux_command", fail_after_recording)
    concurrent_failure = StreamConsumerResult(
        name="qcli",
        command=("qcli", "-i", "-"),
        started=False,
        start_error="qcli unavailable at capture start",
    )
    try:
        auxiliary = session._run_auxiliary_pipeline(
            concurrent_qcli=concurrent_failure
        )

        assert session._effective_qctools_mode is QCToolsMode.AFTER_RECORDING
        assert session.stats.effective_qctools_mode == "after_recording"
        assert len(auxiliary.stages) == 1
        assert auxiliary.stages[0].stage is PostProcessStage.QCTOOLS
        assert auxiliary.stages[0].status is PostProcessStatus.WARNING
        options = prepared.artifacts.options_log.read_text(encoding="utf-8")
        assert "auxiliary_stage_summary_before_embedding=true" in options
        assert "effective_qctools_mode=after_recording" in options
        assert "stage_qctools_status=warning" in options
    finally:
        session.shutdown()


def test_direct_snapshot_is_complete_before_auxiliary_embedding_boundary(
    tmp_path: Path,
    monkeypatch,
) -> None:
    config = _config(tmp_path, "snapshot-before-embed")
    config.embed_logs = True
    prepared = _prepared(config, embed_logs=True)
    prepared.artifacts.master_partial.write_bytes(b"validated staged master")
    prepared.artifacts.options_log.write_text("initial_options=true\n", encoding="utf-8")
    prepared.artifacts.input_log.write_text("capture log\n", encoding="utf-8")

    session = CaptureSession()
    session._generation = 23
    session._config = config
    session._prepared = prepared
    session._plan = prepared.plan
    session._input_log_owned = True
    session._options_log_owned = True
    session._set_state(SessionState.STOPPING)
    monkeypatch.setattr(
        session,
        "_validate_output",
        lambda _path=None: ValidationResult(True, (), (), size=987_654),
    )
    monkeypatch.setattr(
        session,
        "_validate_frame_md5",
        lambda: (None, [], [], 2, 1),
    )
    snapshot_at_auxiliary_boundary: list[str] = []

    def inspect_before_embedding(**_kwargs):
        snapshot_at_auxiliary_boundary.append(
            prepared.artifacts.options_log.read_text(encoding="utf-8")
        )
        return session_module._AuxiliaryPipelineResult()

    monkeypatch.setattr(session, "_run_auxiliary_pipeline", inspect_before_embedding)
    terminal = RecorderTerminalInfo(
        recorder_id=99,
        generation=23,
        raw_exit_code=0,
        signed_exit_code=0,
        stop_reason="user_stop",
        log_path=prepared.artifacts.input_log,
        diagnostics=FFmpegDiagnostics(
            frame_count=12_345,
            duplicated_frames=2,
            dropped_output_frames=3,
            decklink_frames_dropped=4,
            buffer_overruns=5,
        ),
        stderr_tail="",
    )
    try:
        result = session._finalize_direct(terminal)
        assert result is not None
        assert len(snapshot_at_auxiliary_boundary) == 1
        snapshot = snapshot_at_auxiliary_boundary[0]
        expected = (
            "capture_raw_exit_code=0",
            "capture_signed_exit_code=0",
            "master_validation_ok=True",
            "output_size=987654",
            "frames=12345",
            "duplicate_frames=2",
            "dropped_frames=7",
            "input_buffer_overruns=5",
            "framemd5_gaps=2",
            "framemd5_non_monotonic=1",
        )
        for record in expected:
            assert record in snapshot
        assert "capture_end_time=" in snapshot
        # The final SessionResult block is intentionally later; the assertion
        # above observes the exact point at which embedding would begin.
        assert "capture_result=" not in snapshot
    finally:
        session.shutdown()
