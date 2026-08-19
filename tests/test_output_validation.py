from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

from app.ffmpeg.validation import verify_output


def _probe_payload(**video_overrides: object) -> str:
    video: dict[str, object] = {
        "codec_type": "video",
        "codec_name": "ffv1",
        "width": 720,
        "height": 576,
        "pix_fmt": "yuv422p",
        "r_frame_rate": "25/1",
        "avg_frame_rate": "25/1",
        "display_aspect_ratio": "4:3",
        "field_order": "tb",
        "color_range": "tv",
        "color_primaries": "bt470bg",
        "color_transfer": "bt709",
        "color_space": "bt470bg",
    }
    video.update(video_overrides)
    return json.dumps(
        {
            "streams": [
                video,
                {
                    "codec_type": "audio",
                    "codec_name": "pcm_s24le",
                    "channels": 2,
                    "bits_per_sample": 24,
                },
                {
                    "codec_type": "audio",
                    "codec_name": "pcm_s24le",
                    "channels": 2,
                    "bits_per_sample": 24,
                },
            ]
        }
    )


def _validate(path: Path, payload: str):
    completed = type(
        "Completed",
        (),
        {"returncode": 0, "stdout": payload, "stderr": ""},
    )()
    with patch("app.ffmpeg.validation.subprocess.run", return_value=completed):
        return verify_output(
            "ffprobe",
            path,
            video_codec="FFV1 version 3",
            bit_depth="8 bit",
            audio_codec="24-bit PCM",
            width=720,
            height=576,
            frame_rate="25/1",
            display_aspect_ratio="4/3",
            field_order="tff",
            color_primaries="bt470bg",
            color_transfer="bt709",
            color_space="bt470bg",
            color_range="tv",
            expected_audio_channels=(2, 2),
        )


def test_pal_output_validation_accepts_complete_invariants(tmp_path: Path) -> None:
    output = tmp_path / "capture.mkv"
    output.write_bytes(b"media")
    result = _validate(output, _probe_payload())
    assert result.valid
    assert result.errors == ()


def test_pal_output_validation_rejects_rate_depth_and_range_drift(
    tmp_path: Path,
) -> None:
    output = tmp_path / "capture.mkv"
    output.write_bytes(b"media")
    result = _validate(
        output,
        _probe_payload(
            pix_fmt="yuv422p10le",
            r_frame_rate="30000/1001",
            avg_frame_rate="30000/1001",
            display_aspect_ratio="16:9",
            color_range="pc",
        ),
    )
    assert not result.valid
    assert any("Pixel format" in error for error in result.errors)
    assert any("r_frame_rate" in error for error in result.errors)
    assert any("avg_frame_rate" in error for error in result.errors)
    assert any("display_aspect_ratio" in error for error in result.errors)
    assert any("color_range" in error for error in result.errors)
