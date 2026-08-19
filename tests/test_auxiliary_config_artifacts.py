from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.config import (
    AppConfig,
    PlaybackView,
    QCToolsMode,
    ScopeSignalRange,
    WaveformScale,
    load_config,
    normalize_config_data,
    save_config,
    validate_technician,
)
from app.ffmpeg.artifacts import build_output_artifacts
from app.ffmpeg.toolchain import ToolchainPaths
from app.session import CaptureSession
from app.session_types import (
    PostProcessStage,
    PostProcessStageResult,
    PostProcessStatus,
)


def test_auxiliary_defaults_and_enum_json_round_trip(tmp_path: Path) -> None:
    config = AppConfig()
    assert config.qctools_mode is QCToolsMode.OFF
    assert config.recording_view is PlaybackView.UNFILTERED
    assert config.passthrough_view is PlaybackView.UNFILTERED
    assert config.scope_signal_range is ScopeSignalRange.BROADCAST
    assert config.waveform_scale is WaveformScale.DIGITAL
    assert config.monitor_audio is True

    path = tmp_path / "config.json"
    save_config(
        AppConfig(
            qctools_mode=QCToolsMode.CONCURRENT,
            recording_view=PlaybackView.COLOR_MATRIX,
            access_mp4=True,
            technician="Renée",
        ),
        path,
    )
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["qctools_mode"] == "concurrent"
    assert raw["recording_view"] == "Color Matrix"
    loaded = load_config(path)
    assert loaded.qctools_mode is QCToolsMode.CONCURRENT
    assert loaded.recording_view is PlaybackView.COLOR_MATRIX
    assert loaded.access_mp4 is True
    assert loaded.technician == "Renée"


def test_auxiliary_legacy_migration_and_technician_validation() -> None:
    migrated = normalize_config_data(
        {
            "qctools_choice": "Yes, after recording",
            "mp4_choice": "yes",
            "timecode_sidecars": 1,
            "embed_logs_choice": True,
            "operator": "  Operator Ž  ",
            "playback_view": "Visual + Numerical",
        }
    )
    assert migrated["qctools_mode"] is QCToolsMode.AFTER_RECORDING
    assert migrated["access_mp4"] is True
    assert migrated["timecode_vtt"] is True
    assert migrated["embed_logs"] is True
    assert migrated["technician"] == "Operator Ž"
    assert migrated["recording_view"] is PlaybackView.VISUAL_NUMERICAL
    assert migrated["passthrough_view"] is PlaybackView.VISUAL_NUMERICAL
    with pytest.raises(ValueError):
        validate_technician("line one\nline two")
    with pytest.raises(ValueError):
        validate_technician("x" * 201)
    with pytest.raises(ValueError, match="WebVTT"):
        validate_technician("Operator --> Shift B")


def test_all_optional_artifact_names_and_partials(tmp_path: Path) -> None:
    final = tmp_path / "preservation.mkv"
    logs = tmp_path / "logs"
    artifacts = build_output_artifacts(
        final,
        log_dir=logs,
        access_mp4=True,
        qctools_mode=QCToolsMode.AFTER_RECORDING,
        timecode_vtt=True,
        embed_logs=True,
    )
    assert artifacts.access_mp4 == tmp_path / "preservation_access.mp4"
    assert artifacts.access_mp4_partial is not None
    assert artifacts.access_mp4_partial.parent == artifacts.output_staging_dir
    assert artifacts.access_mp4_partial.name == "preservation_access.partial.mp4"
    assert artifacts.qctools_report == logs / "preservation.mkv.qctools.mkv"
    assert artifacts.qctools_xml == logs / "preservation.mkv.qctools.xml.gz"
    assert artifacts.qctools_graph == logs / "preservation_QC_output_graphs.jpeg"
    assert artifacts.qctools_report_partial is not None
    assert artifacts.qctools_report_partial.name == "preservation.mkv.qctools.mkv"
    assert artifacts.qctools_report_partial.parent == artifacts.log_staging_dir
    assert artifacts.qctools_graph_partial is not None
    assert artifacts.qctools_graph_partial.parent == artifacts.log_staging_dir
    assert artifacts.qctools_graph_partial.name == (
        "preservation_QC_output_graphs.partial.jpeg"
    )
    assert artifacts.timecode_log == logs / "preservation_frame_timecodes.txt"
    assert artifacts.timecode_vtt == logs / "preservation.timecode.vtt"
    assert artifacts.embedded_master_partial is not None
    assert artifacts.embedded_master_partial.parent == artifacts.output_staging_dir
    assert len(artifacts.collision_candidates()) == len(
        set(artifacts.collision_candidates())
    )


def test_incompatible_optional_artifacts_are_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="MP4 preservation"):
        build_output_artifacts(tmp_path / "master.mp4", access_mp4=True)
    with pytest.raises(ValueError, match="Matroska"):
        build_output_artifacts(tmp_path / "master.mov", embed_logs=True)


def test_qctools_preflight_requires_qt_jpeg_writer() -> None:
    config = AppConfig(qctools_mode=QCToolsMode.AFTER_RECORDING)
    toolchain = ToolchainPaths(
        qcli="qcli",
        mkvpropedit=None,
        mkvmerge=None,
        processing_ffmpeg=None,
        processing_ffprobe=None,
        qctools_graph_jpeg=False,
    )
    assert not toolchain.has_qctools
    with pytest.raises(RuntimeError, match="cannot write JPEG graph images"):
        CaptureSession._preflight_auxiliary(
            config,
            SimpleNamespace(has_decklink=False),
            toolchain,
        )


def test_postprocess_stage_result_is_immutable_and_typed(tmp_path: Path) -> None:
    result = PostProcessStageResult(
        PostProcessStage.QCTOOLS,
        PostProcessStatus.SUCCESS,
        output_paths=(tmp_path / "report.mkv",),
    )
    assert result.succeeded
    assert result.output_paths == (tmp_path / "report.mkv",)
