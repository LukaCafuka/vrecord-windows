from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from app.ffmpeg.access import escape_tee_path
from app.ffmpeg.command_builder import (
    build_timecode_metadata_output_args,
    tee_preview_path,
)


def _ffmpeg() -> str:
    executable = shutil.which("ffmpeg") or shutil.which("ffmpeg-ma")
    if not executable:
        pytest.skip("FFmpeg is unavailable")
    return executable


@pytest.mark.integration
@pytest.mark.parametrize("escape", (tee_preview_path, escape_tee_path))
def test_tee_subsyntax_preserves_apostrophe_in_exact_filename(
    tmp_path: Path,
    escape,
) -> None:
    output = tmp_path / "capture's exact.mkv"
    sink = f"[f=matroska:select=v]{escape(output)}"

    process = subprocess.run(
        [
            _ffmpeg(),
            "-hide_banner",
            "-v",
            "error",
            "-n",
            "-f",
            "lavfi",
            "-i",
            "color=size=64x48:rate=10:duration=0.2",
            "-map",
            "0:v:0",
            "-c:v",
            "ffv1",
            "-f",
            "tee",
            sink,
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        timeout=60,
        check=False,
    )

    assert process.returncode == 0, process.stderr
    assert output.is_file()
    assert not output.with_name("captures exact.mkv").exists()


@pytest.mark.integration
def test_metadata_filter_subsyntax_preserves_apostrophe_in_exact_filename(
    tmp_path: Path,
) -> None:
    output = tmp_path / "capture's exact.partial.txt"
    metadata_output = build_timecode_metadata_output_args(output)

    process = subprocess.run(
        [
            _ffmpeg(),
            "-hide_banner",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=size=64x48:rate=10:duration=0.2,"
            "metadata=mode=add:key=capture_marker:value=present",
            *metadata_output,
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        timeout=60,
        check=False,
    )

    assert process.returncode == 0, process.stderr
    assert output.is_file()
    assert "capture_marker=present" in output.read_text(
        encoding="utf-8", errors="replace"
    )
    assert not output.with_name("captures exact.partial.txt").exists()
