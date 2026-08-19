from __future__ import annotations

from pathlib import Path

import pytest

from app.config import AppConfig
from app.ffmpeg.command_builder import build_encode_plan
from app.session import CaptureSession


def test_session_rejects_invalid_in_memory_technician_before_capture() -> None:
    session = CaptureSession()
    try:
        config = AppConfig(technician="Operator One\nforged log line")

        with pytest.raises(
            ValueError,
            match="technician cannot contain control characters or newlines",
        ):
            session.start_record_async(config)
    finally:
        session.shutdown()


def test_preservation_metadata_mapping_is_scoped_before_master_output(
    tmp_path: Path,
) -> None:
    plan = build_encode_plan(
        output_dir=tmp_path,
        identifier="metadata-scope",
        prefix="",
        container="Matroska",
        video_codec="FFV1 version 3",
        audio_codec="24-bit PCM",
        bit_depth="10 bit",
        display_mode="PAL",
        audio_mapping="1 Stereo Track (From Channels 1 & 2)",
        aspect_ratio="4/3",
        frame_md5=True,
    )
    args = plan.ffmpeg_args
    metadata_index = args.index("-map_metadata")
    master_output_index = args.index(str(plan.output_path))
    framemd5_output_index = args.index(str(plan.frame_md5_path))

    assert args[metadata_index : metadata_index + 2] == [
        "-map_metadata",
        "0:s:v:0",
    ]
    assert metadata_index < master_output_index < framemd5_output_index
    assert "-map_metadata" not in args[master_output_index + 1 :]
