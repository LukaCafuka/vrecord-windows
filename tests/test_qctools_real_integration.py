from __future__ import annotations

import subprocess
import os
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from app.ffmpeg.qctools import (
    build_qctools_command,
    build_qctools_xml_extract_command,
    validate_qctools_report,
    validate_qctools_xml,
)
from app.ffmpeg.resolve import resolve_ffmpeg_path, resolve_ffprobe_path
from app.ffmpeg.qctools_graph import (
    generate_qctools_graph_image,
    validate_qctools_graph_image,
)
from app.ffmpeg.toolchain import discover_toolchain


@pytest.mark.integration
def test_installed_qcli_writes_matroska_report_and_extractable_xml(
    tmp_path: Path,
) -> None:
    """Exercise qcli's filename-sensitive output selection with real tools."""
    ffmpeg = resolve_ffmpeg_path("ffmpeg-ma")
    ffprobe = resolve_ffprobe_path(ffmpeg)
    toolchain = discover_toolchain(capture_ffmpeg_path=ffmpeg)
    if not toolchain.qcli or not ffprobe:
        pytest.skip("qcli and a matching ffprobe are required")

    master = tmp_path / "synthetic.mkv"
    staging = tmp_path / ".vrecord-work-private"
    staging.mkdir()
    report = staging / "synthetic.mkv.qctools.mkv"
    xml = staging / "synthetic.mkv.qctools.xml.gz"
    graph = staging / "synthetic_QC_output_graphs.jpeg"

    source = subprocess.run(
        [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-n",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=720x576:rate=25",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=1000:sample_rate=48000",
            "-t",
            "0.4",
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
            "-c:v",
            "ffv1",
            "-level",
            "3",
            "-g",
            "1",
            "-slices",
            "24",
            "-slicecrc",
            "1",
            "-c:a",
            "pcm_s24le",
            "-f",
            "matroska",
            str(master),
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert source.returncode == 0, source.stderr

    analysis = subprocess.run(
        build_qctools_command(toolchain.qcli, master, report),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert analysis.returncode == 0, analysis.stderr
    assert report.read_bytes()[:4] == b"\x1aE\xdf\xa3"
    assert validate_qctools_report(report, ffprobe_path=ffprobe).valid

    extraction = subprocess.run(
        build_qctools_xml_extract_command(ffmpeg, report, xml),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert extraction.returncode == 0, extraction.stderr
    assert validate_qctools_xml(xml, bit_depth=8).valid
    app = QApplication.instance() or QApplication([])
    graph_result = generate_qctools_graph_image(
        xml,
        graph,
        title="synthetic",
        fallback_bit_depth=8,
    )
    assert graph_result.path == graph
    assert validate_qctools_graph_image(graph).valid
    app.processEvents()
