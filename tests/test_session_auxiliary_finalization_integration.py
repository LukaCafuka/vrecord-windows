from __future__ import annotations

import gzip
import os
from fractions import Fraction
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

import app.session as session_module
from app.config import AppConfig, QCToolsMode
from app.ffmpeg.artifacts import prepare_capture
from app.ffmpeg.qctools import CancellableProcessResult, QCToolsValidation
from app.ffmpeg.qctools_graph import (
    QCToolsGraphCancelled,
    validate_qctools_graph_image,
)
from app.ffmpeg.timecode import TimecodeEntry
from app.ffmpeg.toolchain import ToolchainPaths
from app.session import CaptureSession
from app.session_types import PostProcessStage, PostProcessStatus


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
        frame_md5=False,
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
        frame_md5=False,
        **optional,
    )


def _graph_xml_bytes() -> bytes:
    metrics = {
        "lavfi.astats.Overall.Min_level": "-0.4",
        "lavfi.astats.Overall.Max_level": "0.4",
        "lavfi.astats.Overall.Peak_level": "-12.0",
        "lavfi.aphasemeter.phase": "0.8",
        "lavfi.signalstats.BRNG": "0.01",
        "lavfi.signalstats.TOUT": "0.002",
        "lavfi.signalstats.SATMAX": "100",
        "lavfi.signalstats.SATAVG": "55",
        "lavfi.ssim.Y": "0.98",
        "lavfi.ssim.U": "0.99",
        "lavfi.ssim.V": "0.995",
    }
    video_keys = tuple(key for key in metrics if "astats" not in key and "phase" not in key)
    audio_keys = tuple(key for key in metrics if key not in video_keys)
    frames: list[str] = []
    for index in range(3):
        timestamp = index / 25
        frames.append(f'<frame media_type="video" pkt_pts_time="{timestamp}">')
        frames.extend(
            f'<tag key="{key}" value="{metrics[key]}" />' for key in video_keys
        )
        frames.append("</frame>")
        frames.append(f'<frame media_type="audio" pkt_pts_time="{timestamp}">')
        frames.extend(
            f'<tag key="{key}" value="{metrics[key]}" />' for key in audio_keys
        )
        frames.append("</frame>")
    xml = (
        '<?xml version="1.0"?>'
        '<ffprobe:ffprobe xmlns:ffprobe="http://www.ffmpeg.org/schema/ffprobe">'
        "<frames>"
        + "".join(frames)
        + '</frames><streams><stream codec_type="video" pix_fmt="yuv422p" '
        'bits_per_raw_sample="8" /></streams></ffprobe:ffprobe>'
    )
    return gzip.compress(xml.encode("utf-8"))


def _mock_successful_qctools(
    session: CaptureSession,
    prepared,
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        session_module,
        "validate_qctools_report",
        lambda *_args, **_kwargs: QCToolsValidation(True, size=64),
    )

    def run_command(command, *, stage, timeout=None):
        assert stage is PostProcessStage.QCTOOLS
        if "-dump_attachment:t:0" in command:
            assert timeout == 60
            assert prepared.artifacts.qctools_xml_partial is not None
            prepared.artifacts.qctools_xml_partial.write_bytes(_graph_xml_bytes())
        else:
            assert timeout is None
            assert prepared.artifacts.qctools_report_partial is not None
            prepared.artifacts.qctools_report_partial.write_bytes(
                b"\x1aE\xdf\xa3synthetic-report"
            )
        return CancellableProcessResult(
            tuple(command),
            raw_exit_code=0,
            signed_exit_code=0,
            duration_seconds=0.01,
        )

    monkeypatch.setattr(session, "_run_aux_command", run_command)


def test_session_timecode_finalization_publishes_both_sidecars_and_warning(
    tmp_path: Path,
) -> None:
    config = _config(tmp_path, "tc-finalize")
    config.timecode_vtt = True
    prepared = _prepared(config, timecode_vtt=True)
    entries = (
        TimecodeEntry(0, 0, Fraction(0), "10:00:00:00"),
        TimecodeEntry(1, 1, Fraction(1, 25), "10:00:00:03"),
    )
    session = CaptureSession()
    session._config = config
    session._prepared = prepared
    session._plan = prepared.plan
    try:
        stage, warnings, discontinuities = session._finalize_timecode_stage(entries)
        assert stage.status is PostProcessStatus.SUCCESS
        assert discontinuities == 1
        assert any("discontinuity" in warning for warning in warnings)
        assert prepared.artifacts.timecode_log is not None
        assert prepared.artifacts.timecode_vtt is not None
        assert prepared.artifacts.timecode_log.is_file()
        assert prepared.artifacts.timecode_vtt.is_file()
        assert "10:00:00:03" in prepared.artifacts.timecode_vtt.read_text(
            encoding="utf-8"
        )
        assert not prepared.artifacts.timecode_log_partial.exists()
        assert not prepared.artifacts.timecode_vtt_partial.exists()
    finally:
        session.shutdown()


def test_qctools_cancellation_retains_partial_and_terminal_stage_metadata(
    tmp_path: Path,
    monkeypatch,
) -> None:
    config = _config(tmp_path, "qc-cancel")
    config.qctools_mode = QCToolsMode.AFTER_RECORDING
    prepared = _prepared(config, qctools_mode=config.qctools_mode)
    session = CaptureSession()
    session._config = config
    session._prepared = prepared
    session._plan = prepared.plan
    session._toolchain = ToolchainPaths(
        qcli="qcli",
        mkvpropedit=None,
        mkvmerge=None,
        processing_ffmpeg=None,
        processing_ffprobe="ffprobe",
    )

    def cancel_command(command, *, stage, timeout=None):
        assert stage is PostProcessStage.QCTOOLS
        assert timeout is None
        assert prepared.artifacts.qctools_report_partial is not None
        prepared.artifacts.qctools_report_partial.write_bytes(b"partial diagnostics")
        return CancellableProcessResult(
            tuple(command),
            raw_exit_code=None,
            signed_exit_code=None,
            cancelled=True,
            duration_seconds=0.01,
        )

    monkeypatch.setattr(session, "_run_aux_command", cancel_command)
    try:
        stage, warnings = session._finalize_qctools_stage(None)
        assert stage.status is PostProcessStatus.CANCELLED
        assert stage.command[0] == "qcli"
        assert stage.output_paths == (prepared.artifacts.qctools_report_partial,)
        assert prepared.artifacts.qctools_report_partial.is_file()
        assert any("cancelled" in warning for warning in warnings)
    finally:
        session.shutdown()


def test_qctools_finalization_publishes_report_xml_and_qc_graph(
    tmp_path: Path,
    monkeypatch,
) -> None:
    app = QApplication.instance() or QApplication([])
    config = _config(tmp_path, "qc-graph-success")
    config.qctools_mode = QCToolsMode.AFTER_RECORDING
    prepared = _prepared(config, qctools_mode=config.qctools_mode)
    prepared.artifacts.final_path.write_bytes(b"validated master")
    session = CaptureSession()
    session._config = config
    session._prepared = prepared
    session._plan = prepared.plan
    session._ffmpeg_path = "ffmpeg"
    session._toolchain = ToolchainPaths(
        qcli="qcli",
        mkvpropedit=None,
        mkvmerge=None,
        processing_ffmpeg=None,
        processing_ffprobe="ffprobe",
    )
    _mock_successful_qctools(session, prepared, monkeypatch)
    try:
        stage, warnings = session._finalize_qctools_stage(None)
        assert stage.status is PostProcessStatus.SUCCESS
        assert warnings == []
        assert len(stage.output_paths) == 3
        assert prepared.artifacts.qctools_report in stage.output_paths
        assert prepared.artifacts.qctools_xml in stage.output_paths
        assert prepared.artifacts.qctools_graph in stage.output_paths
        assert prepared.artifacts.qctools_report.is_file()
        assert prepared.artifacts.qctools_xml.is_file()
        assert prepared.artifacts.qctools_graph is not None
        assert validate_qctools_graph_image(prepared.artifacts.qctools_graph).valid
        assert "QC graph JPEG" in stage.message
        assert "graph render" in stage.message
        app.processEvents()
    finally:
        session.shutdown()


def test_qctools_graph_failure_warns_but_retains_valid_report_and_xml(
    tmp_path: Path,
    monkeypatch,
) -> None:
    config = _config(tmp_path, "qc-graph-warning")
    config.qctools_mode = QCToolsMode.AFTER_RECORDING
    prepared = _prepared(config, qctools_mode=config.qctools_mode)
    prepared.artifacts.final_path.write_bytes(b"validated master")
    session = CaptureSession()
    session._config = config
    session._prepared = prepared
    session._plan = prepared.plan
    session._ffmpeg_path = "ffmpeg"
    session._toolchain = ToolchainPaths(
        qcli="qcli",
        mkvpropedit=None,
        mkvmerge=None,
        processing_ffmpeg=None,
        processing_ffprobe="ffprobe",
    )
    _mock_successful_qctools(session, prepared, monkeypatch)

    def fail_graph(*_args, **_kwargs):
        raise RuntimeError("forced renderer failure")

    monkeypatch.setattr(session_module, "generate_qctools_graph_image", fail_graph)
    try:
        stage, warnings = session._finalize_qctools_stage(None)
        assert stage.status is PostProcessStatus.WARNING
        assert prepared.artifacts.qctools_report.is_file()
        assert prepared.artifacts.qctools_xml.is_file()
        assert prepared.artifacts.qctools_graph is not None
        assert not prepared.artifacts.qctools_graph.exists()
        assert any("forced renderer failure" in warning for warning in warnings)
    finally:
        session.shutdown()


def test_qctools_graph_cancellation_retains_report_xml_and_staged_graph(
    tmp_path: Path,
    monkeypatch,
) -> None:
    config = _config(tmp_path, "qc-graph-cancel")
    config.qctools_mode = QCToolsMode.AFTER_RECORDING
    prepared = _prepared(config, qctools_mode=config.qctools_mode)
    prepared.artifacts.final_path.write_bytes(b"validated master")
    session = CaptureSession()
    session._config = config
    session._prepared = prepared
    session._plan = prepared.plan
    session._ffmpeg_path = "ffmpeg"
    session._toolchain = ToolchainPaths(
        qcli="qcli",
        mkvpropedit=None,
        mkvmerge=None,
        processing_ffmpeg=None,
        processing_ffprobe="ffprobe",
    )
    _mock_successful_qctools(session, prepared, monkeypatch)

    def cancel_graph(*_args, **_kwargs):
        assert prepared.artifacts.qctools_graph_partial is not None
        prepared.artifacts.qctools_graph_partial.write_bytes(b"partial jpeg")
        raise QCToolsGraphCancelled("cancelled during render")

    monkeypatch.setattr(session_module, "generate_qctools_graph_image", cancel_graph)
    try:
        stage, warnings = session._finalize_qctools_stage(None)
        assert stage.status is PostProcessStatus.CANCELLED
        assert prepared.artifacts.qctools_report.is_file()
        assert prepared.artifacts.qctools_xml.is_file()
        assert prepared.artifacts.qctools_graph_partial is not None
        assert prepared.artifacts.qctools_graph_partial.is_file()
        assert prepared.artifacts.qctools_graph is not None
        assert not prepared.artifacts.qctools_graph.exists()
        assert any("cancelled" in warning.lower() for warning in warnings)
    finally:
        session.shutdown()


def test_pre_cancelled_pipeline_skips_mutating_auxiliary_stages(
    tmp_path: Path,
    monkeypatch,
) -> None:
    config = _config(tmp_path, "pipeline-cancel")
    config.access_mp4 = True
    config.qctools_mode = QCToolsMode.AFTER_RECORDING
    config.embed_logs = True
    session = CaptureSession()
    session._config = config
    session._aux_cancel.set()

    def must_not_run(*_args, **_kwargs):
        raise AssertionError("cancelled pipeline invoked a mutating stage")

    monkeypatch.setattr(session, "_finalize_access_stage", must_not_run)
    monkeypatch.setattr(session, "_finalize_qctools_stage", must_not_run)
    monkeypatch.setattr(session, "_embed_logs_stage", must_not_run)
    try:
        result = session._run_auxiliary_pipeline()
        assert result.stages == ()
        assert result.errors == ()
        assert any("cancelled" in warning for warning in result.warnings)
        assert session._postprocess_results == []
    finally:
        session.shutdown()
