from __future__ import annotations

from pathlib import Path

import pytest

from app.config import QCToolsMode
from app.ffmpeg.artifacts import build_output_artifacts
from app.ffmpeg.command_builder import (
    WINDOWS_MAX_COMPONENT_CODE_UNITS,
    validate_filename_component,
)


def _utf16_units(value: str) -> int:
    return len(value.encode("utf-16-le")) // 2


def test_component_limit_counts_utf16_surrogate_pairs() -> None:
    ascii_limit = "x" * WINDOWS_MAX_COMPONENT_CODE_UNITS
    astral_limit = "\U0001f4fc" * 127 + "x"

    assert _utf16_units(ascii_limit) == 255
    assert _utf16_units(astral_limit) == 255
    assert validate_filename_component(ascii_limit) == ascii_limit
    assert validate_filename_component(astral_limit) == astral_limit

    for overlong in ("x" * 256, "\U0001f4fc" * 128):
        with pytest.raises(ValueError, match="UTF-16 code units"):
            validate_filename_component(overlong)


def test_generated_suffix_that_exceeds_component_limit_is_rejected(
    tmp_path: Path,
) -> None:
    # The preservation filename remains below 255 units, but the generated
    # capture-options filename crosses the boundary after suffix expansion.
    stem = "x" * 231 + "_ffv1"
    final_path = tmp_path / f"{stem}.mkv"
    assert _utf16_units(final_path.name) < 255
    assert _utf16_units(f"{stem}_capture_options.log") > 255

    with pytest.raises(ValueError, match="generated artifact filename"):
        build_output_artifacts(final_path)


def test_every_enabled_artifact_component_is_checked_and_can_fit(
    tmp_path: Path,
) -> None:
    final_path = tmp_path / f"{'x' * 205}_ffv1.mkv"
    artifacts = build_output_artifacts(
        final_path,
        log_dir=tmp_path / "logs",
        frame_md5=True,
        access_mp4=True,
        qctools_mode=QCToolsMode.CONCURRENT,
        timecode_vtt=True,
        embed_logs=True,
    )

    assert artifacts.collision_candidates()
    assert all(
        _utf16_units(path.name) <= WINDOWS_MAX_COMPONENT_CODE_UNITS
        for path in artifacts.collision_candidates()
    )
