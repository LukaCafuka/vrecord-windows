from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import app.session as session_module
from app.config import AppConfig
from app.ffmpeg.artifacts import prepare_capture
from app.ffmpeg.audio_pcm import PCMSpoolResult
from app.session import CaptureSession, SessionMode
from app.session_types import SessionOutcome, SessionState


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
        audio_mapping="Stereo (Channels 1 & 2)",
        output_dir=str(tmp_path),
        log_dir=str(tmp_path),
        identifier="remux-code",
        frame_md5=False,
    )


class _Spool:
    sample_format = "s32le"
    sample_rate = 48_000
    channels = 8

    def stop(self) -> PCMSpoolResult:
        return PCMSpoolResult(4_800, 4_800 * 32, 0, 0)


def test_remux_process_code_replaces_successful_encoder_code(
    tmp_path: Path, monkeypatch
) -> None:
    config = _config(tmp_path)
    prepared = prepare_capture(
        output_dir=tmp_path,
        log_dir=tmp_path,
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
    )
    prepared.artifacts.video_temp.write_bytes(b"recoverable video")
    prepared.artifacts.audio_pcm.write_bytes(b"recoverable pcm")
    prepared.artifacts.input_log.write_text("encoder log\n", encoding="utf-8")
    prepared.artifacts.options_log.write_text("options\n", encoding="utf-8")

    monkeypatch.setattr(
        session_module.subprocess,
        "run",
        lambda *_args, **_kwargs: SimpleNamespace(
            returncode=4_294_967_274,
            stdout="",
            stderr="Invalid argument\n",
        ),
    )

    session = CaptureSession()
    session._generation = 1
    session._session_kind = SessionMode.RECORD
    session._prepared = prepared
    session._plan = prepared.plan
    session._config = config
    session._input_log_owned = True
    session._options_log_owned = True
    session._audio_spool = _Spool()
    session._set_state(SessionState.STOPPING)
    try:
        result = session._finalize_com(1, "user_stop")
        assert result is not None
        assert result.outcome is SessionOutcome.FAILURE
        assert result.raw_exit_code == 4_294_967_274
        assert result.signed_exit_code == -22
        assert result.remux_raw_exit_code == 4_294_967_274
        assert result.remux_signed_exit_code == -22
        assert any("Invalid argument" in error for error in result.errors)
        assert prepared.artifacts.video_temp in result.recovery_paths
        assert prepared.artifacts.audio_pcm in result.recovery_paths

        options_log = prepared.artifacts.options_log.read_text(encoding="utf-8")
        assert "remux_raw_exit_code=4294967274" in options_log
        assert "remux_signed_exit_code=-22" in options_log
    finally:
        session.shutdown()
