"""Regression coverage for staged direct-capture publication.

FFmpeg's global ``-n`` does not reliably protect individual tee slaves.  The
direct DeckLink path therefore writes the archival master to an app-owned
partial and publishes it only after validation.  These tests lock both halves
of that contract without requiring DeckLink hardware.
"""

from __future__ import annotations

from functools import lru_cache
import os
from pathlib import Path
import re
import shutil
import subprocess
from types import SimpleNamespace

import pytest

import app.session as session_module
from app.config import AppConfig, PlaybackView
from app.ffmpeg.artifacts import (
    build_output_artifacts,
    claim_staging_directories,
    ensure_outputs_available,
    prepare_capture,
)
from app.ffmpeg.command_builder import tee_preview_path, with_output_path
from app.ffmpeg.publication import publish_no_replace
from app.ffmpeg.recorder_diagnostics import FFmpegDiagnostics, RecorderTerminalInfo
from app.ffmpeg.validation import ValidationResult
from app.ffmpeg.vrecord_capture import build_record_command
from app.session import CaptureSession
from app.session_types import SessionOutcome, SessionState


def _prepared(tmp_path: Path):
    return prepare_capture(
        output_dir=tmp_path,
        identifier="staged",
        prefix="",
        container="Matroska",
        video_codec="FFV1 version 3",
        audio_codec="24-bit PCM",
        bit_depth="8 bit",
        display_mode="PAL",
        audio_mapping="2 Stereo Tracks (Channels 1 & 2 + 3 & 4)",
        aspect_ratio="4/3",
        frame_md5=True,
    )


def test_master_partial_is_distinct_and_collision_checked(tmp_path: Path) -> None:
    artifacts = build_output_artifacts(tmp_path / "preservation.mkv")

    assert artifacts.master_partial.parent == artifacts.output_staging_dir
    assert artifacts.master_partial.name == "preservation.partial.mkv"
    assert artifacts.master_partial != artifacts.final_path
    assert artifacts.master_partial in artifacts.collision_candidates()

    claim_staging_directories(artifacts)
    artifacts.master_partial.write_bytes(b"recoverable partial")
    with pytest.raises(FileExistsError, match="preservation.partial.mkv"):
        ensure_outputs_available(artifacts)


def test_publish_no_replace_promotes_once_and_never_clobbers(tmp_path: Path) -> None:
    source = tmp_path / "capture.partial.mkv"
    destination = tmp_path / "capture.mkv"
    source.write_bytes(b"validated master")

    publish_no_replace(source, destination)

    assert destination.read_bytes() == b"validated master"
    assert not source.exists()

    recovery = tmp_path / "second.partial.mkv"
    recovery.write_bytes(b"second capture")
    with pytest.raises(FileExistsError):
        publish_no_replace(recovery, destination)

    assert destination.read_bytes() == b"validated master"
    assert recovery.read_bytes() == b"second capture"


def test_private_staging_namespace_is_claimed_exclusively(tmp_path: Path) -> None:
    artifacts = build_output_artifacts(tmp_path / "private-stage.mkv")
    artifacts.output_staging_dir.mkdir(parents=True)

    with pytest.raises(FileExistsError):
        claim_staging_directories(artifacts)

    assert not artifacts.master_partial.exists()


def test_start_failure_never_appends_to_late_foreign_logs(tmp_path: Path) -> None:
    prepared = _prepared(tmp_path)
    foreign_options = b"FOREIGN-OPTIONS\n"
    foreign_input = b"FOREIGN-INPUT\n"
    prepared.artifacts.options_log.write_bytes(foreign_options)
    prepared.artifacts.input_log.write_bytes(foreign_input)

    session = CaptureSession()
    session._generation = 3
    session._prepared = prepared
    session._plan = prepared.plan
    try:
        result = session._complete_start_failure(
            3,
            FileExistsError("late diagnostics collision"),
            cancelled=False,
        )

        assert result.options_log_path is None
        assert result.input_log_path is None
        assert prepared.artifacts.options_log not in result.recovery_paths
        assert prepared.artifacts.input_log not in result.recovery_paths
        assert prepared.artifacts.options_log.read_bytes() == foreign_options
        assert prepared.artifacts.input_log.read_bytes() == foreign_input
    finally:
        session.shutdown()


def test_direct_tee_targets_staged_master_and_preserves_delivery_maps(
    tmp_path: Path,
) -> None:
    prepared = _prepared(tmp_path)
    final_plan = prepared.plan
    staged_plan = with_output_path(final_plan, prepared.artifacts.master_partial)

    command, backend = build_record_command(
        ffmpeg_path="ffmpeg-ma",
        plan=staged_plan,
        device_name="DeckLink Studio 4K",
        display_mode="PAL",
        bit_depth="8 bit",
        video_connection="Component",
        audio_connection="Analog",
        live_preview=True,
        prefer_decklink=True,
    )

    assert backend == "decklink"
    assert final_plan.output_path == prepared.artifacts.final_path
    assert staged_plan.output_path == prepared.artifacts.master_partial
    assert staged_plan.frame_md5_path == final_plan.frame_md5_path
    sink = command[command.index("-f", command.index("-i") + 1) + 2]
    assert tee_preview_path(prepared.artifacts.master_partial) in sink
    assert tee_preview_path(prepared.artifacts.final_path) not in sink
    assert sink.count("select=v,a") == 2
    assert "a:0" not in sink
    assert command.count("-map") == final_plan.ffmpeg_args.count("-map")


def test_session_direct_start_never_passes_final_master_to_tee(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Lock the orchestration layer, not only the command-builder helper."""

    prepared = _prepared(tmp_path)
    config = AppConfig(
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
        identifier="staged",
        ffmpeg_path="ffmpeg-ma",
        recording_view=PlaybackView.UNFILTERED,
    )
    captured: dict[str, object] = {}

    class Recorder:
        recorder_id = 73

        def __init__(self, command, **kwargs):
            captured["command"] = list(command)
            captured["kwargs"] = kwargs

        def start(self) -> None:
            captured["started"] = True

    monkeypatch.setattr(session_module, "DirectFFmpegRecorder", Recorder)
    session = CaptureSession()
    session._generation = 11
    session._prepared = prepared
    session._plan = prepared.plan
    session._config = config
    session._input_log_owned = True
    session._options_log_owned = True
    monkeypatch.setattr(
        session,
        "_build_player_command",
        lambda *_args, **_kwargs: ["fake-ffplay", "-i", "-"],
    )
    try:
        session._start_direct_record(config, config.device_name, prepared, 11)
        command = captured["command"]
        assert isinstance(command, list)
        sink = command[command.index("-f", command.index("-i") + 1) + 2]
        assert tee_preview_path(prepared.artifacts.master_partial) in sink
        assert tee_preview_path(prepared.artifacts.final_path) not in sink
        assert captured["started"] is True
        assert session.state is SessionState.RECORDING
    finally:
        # The fake recorder has no terminal lifecycle; leave the session inert
        # before shutting down its real background control executor.
        session._recorder = None
        session._set_state(SessionState.IDLE)
        session.shutdown()


def test_direct_finalization_refuses_late_master_collision_and_retains_partial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prepared = prepare_capture(
        output_dir=tmp_path,
        identifier="finalize-race",
        prefix="",
        container="Matroska",
        video_codec="FFV1 version 3",
        audio_codec="24-bit PCM",
        bit_depth="8 bit",
        display_mode="PAL",
        audio_mapping="2 Stereo Tracks (Channels 1 & 2 + 3 & 4)",
        aspect_ratio="4/3",
        frame_md5=False,
    )
    config = AppConfig(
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
        identifier="finalize-race",
        frame_md5=False,
    )
    staged_bytes = b"validated capture still available for recovery"
    foreign_bytes = b"another process owns this filename"
    prepared.artifacts.master_partial.write_bytes(staged_bytes)
    prepared.artifacts.final_path.write_bytes(foreign_bytes)
    prepared.artifacts.options_log.write_text("capture options\n", encoding="utf-8")
    prepared.artifacts.input_log.write_text("ffmpeg log\n", encoding="utf-8")

    recorder_id = 91
    generation = 7
    session = CaptureSession()
    session._generation = generation
    session._prepared = prepared
    session._plan = prepared.plan
    session._config = config
    session._recorder = SimpleNamespace(recorder_id=recorder_id, consumer_results=())
    session._input_log_owned = True
    session._options_log_owned = True
    session._set_state(SessionState.STOPPING)

    validated_paths: list[Path | None] = []

    def validate(path: Path | None = None) -> ValidationResult:
        validated_paths.append(path)
        return ValidationResult(True, (), (), len(staged_bytes))

    monkeypatch.setattr(session, "_validate_output", validate)
    info = RecorderTerminalInfo(
        recorder_id=recorder_id,
        generation=generation,
        raw_exit_code=0,
        signed_exit_code=0,
        stop_reason="natural_exit",
        log_path=prepared.artifacts.input_log,
        diagnostics=FFmpegDiagnostics(frame_count=5),
        stderr_tail="",
    )
    try:
        result = session._finalize_direct(info)
        assert result is not None
        assert validated_paths == [prepared.artifacts.master_partial]
        assert result.outcome is SessionOutcome.FAILURE
        assert result.output_path is None
        assert "publication failed" in result.message.lower()
        assert prepared.artifacts.master_partial in result.recovery_paths
        assert prepared.artifacts.final_path in result.recovery_paths
        assert prepared.artifacts.master_partial.read_bytes() == staged_bytes
        assert prepared.artifacts.final_path.read_bytes() == foreign_bytes
    finally:
        session.shutdown()


def _which_ffmpeg() -> str | None:
    configured = os.environ.get("VRECORD_TEST_FFMPEG", "").strip()
    candidates = (configured, "ffmpeg-ma", "ffmpeg") if configured else (
        "ffmpeg-ma",
        "ffmpeg",
    )
    for candidate in candidates:
        path = Path(candidate).expanduser()
        if path.is_file():
            return str(path)
        found = shutil.which(candidate)
        if found:
            return found
    return None


@lru_cache(maxsize=None)
def _has_listing_token(executable: str, option: str, token: str) -> bool:
    try:
        completed = subprocess.run(
            [executable, "-hide_banner", option],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return completed.returncode == 0 and re.search(
        rf"(?<![\w-]){re.escape(token)}(?![\w-])",
        completed.stdout,
        re.IGNORECASE,
    ) is not None


@pytest.mark.integration
def test_real_tee_late_collision_keeps_foreign_final_and_recovery_partial(
    tmp_path: Path,
) -> None:
    """A collision appearing after preflight cannot be overwritten by tee.

    The test deliberately creates the final after collision preflight but
    before the synthetic tee encode.  FFmpeg sees only the staged path.  The
    race-safe publication primitive then refuses the now-occupied final and
    leaves the complete staged master available for recovery.
    """

    ffmpeg = _which_ffmpeg()
    if not ffmpeg:
        pytest.skip("FFmpeg is unavailable")
    if not _has_listing_token(ffmpeg, "-muxers", "tee"):
        pytest.skip(f"{ffmpeg} has no tee muxer")
    if not _has_listing_token(ffmpeg, "-encoders", "ffv1"):
        pytest.skip(f"{ffmpeg} has no FFV1 encoder")

    artifacts = build_output_artifacts(
        tmp_path / "late-collision.mkv",
        frame_md5=False,
    )
    ensure_outputs_available(artifacts)
    claim_staging_directories(artifacts)

    # Another process wins the final filename after our preflight.
    foreign_bytes = b"foreign file created after capture preflight"
    artifacts.final_path.write_bytes(foreign_bytes)

    sink = (
        f"[f=matroska:select=v,a]{tee_preview_path(artifacts.master_partial)}"
        "|[f=nut:onfail=abort:select=v,a]pipe:1"
    )
    completed = subprocess.run(
        [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-n",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=64x48:rate=10:duration=0.20",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=48000:cl=stereo:d=0.20",
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
            "-c:v",
            "ffv1",
            "-c:a",
            "pcm_s16le",
            "-f",
            "tee",
            sink,
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        errors="replace",
        timeout=60,
        check=False,
    )
    if completed.returncode:
        pytest.fail(f"synthetic tee failed ({completed.returncode}): {completed.stderr}")

    assert artifacts.master_partial.stat().st_size > 0
    assert artifacts.final_path.read_bytes() == foreign_bytes

    with pytest.raises(FileExistsError):
        publish_no_replace(artifacts.master_partial, artifacts.final_path)

    assert artifacts.final_path.read_bytes() == foreign_bytes
    assert artifacts.master_partial.stat().st_size > 0
