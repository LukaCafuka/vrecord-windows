from __future__ import annotations

import gzip
import os
import threading
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtGui import QColor, QImage
from PySide6.QtWidgets import QApplication

from app.ffmpeg.qctools_graph import (
    GRAPH_HEIGHT,
    GRAPH_JPEG_QUALITY,
    GRAPH_WIDTH,
    MetricSeries,
    QCToolsGraphCancelled,
    downsample_series,
    format_graph_time,
    generate_qctools_graph_image,
    jpeg_writer_available,
    parse_qctools_graph_data,
    saturation_limits,
    validate_qctools_graph_image,
)


@pytest.fixture(scope="module", autouse=True)
def _qt_application():
    app = QApplication.instance() or QApplication([])
    yield app


def _write_qctools_xml(
    path: Path,
    *,
    frame_count: int = 32,
    bit_depth: int = 8,
    omit: frozenset[str] = frozenset(),
    include_invalid: bool = False,
) -> None:
    metric_keys = {
        "audio_min": "lavfi.astats.Overall.Min_level",
        "audio_max": "lavfi.astats.Overall.Max_level",
        "audio_peak": "lavfi.astats.Overall.Peak_level",
        "audio_phase": "lavfi.aphasemeter.phase",
        "broadcast_range": "lavfi.signalstats.BRNG",
        "temporal_outliers": "lavfi.signalstats.TOUT",
        "saturation_max": "lavfi.signalstats.SATMAX",
        "saturation_avg": "lavfi.signalstats.SATAVG",
        "ssim_y": "lavfi.ssim.Y",
        "ssim_u": "lavfi.ssim.U",
        "ssim_v": "lavfi.ssim.V",
    }
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<ffprobe:ffprobe xmlns:ffprobe="http://www.ffmpeg.org/schema/ffprobe">',
        "<frames>",
    ]
    for index in range(frame_count):
        timestamp = index / 25
        video_values = {
            "broadcast_range": 0.01 + (0.05 if index == 11 else index % 3 * 0.005),
            "temporal_outliers": 0.002 + (0.04 if index == 17 else index % 5 * 0.001),
            "saturation_max": (500 if bit_depth == 10 else 125) if index == 19 else (360 if bit_depth == 10 else 90),
            "saturation_avg": 220 if bit_depth == 10 else 55,
            "ssim_y": 0.60 if index == 23 else 0.98,
            "ssim_u": 0.80 if index == 23 else 0.99,
            "ssim_v": 0.85 if index == 23 else 0.995,
        }
        lines.append(f'<frame media_type="video" pkt_pts_time="{timestamp:.7f}">')
        for name, value in video_values.items():
            if name not in omit:
                lines.append(
                    f'<tag key="{metric_keys[name]}" value="{value}" />'
                )
        if include_invalid and index == 0 and "saturation_avg" not in omit:
            lines.append(
                f'<tag key="{metric_keys["saturation_avg"]}" value="NaN" />'
            )
        lines.append("</frame>")

        audio_values = {
            "audio_min": -0.55 - index % 4 * 0.05,
            "audio_max": 0.55 + index % 4 * 0.05,
            "audio_peak": -0.001 if index == 13 else -18 - index % 8,
            "audio_phase": -0.75 if index == 7 else 0.85,
        }
        lines.append(f'<frame media_type="audio" pkt_pts_time="{timestamp:.7f}">')
        for name, value in audio_values.items():
            if name not in omit:
                lines.append(
                    f'<tag key="{metric_keys[name]}" value="{value}" />'
                )
        lines.append("</frame>")
    if include_invalid:
        lines.extend(
            (
                '<frame media_type="video" pkt_pts_time="not-a-time">',
                f'<tag key="{metric_keys["broadcast_range"]}" value="0.5" />',
                "</frame>",
            )
        )
    pix_fmt = "yuv422p10le" if bit_depth == 10 else "yuv422p"
    lines.extend(
        (
            "</frames>",
            "<streams>",
            f'<stream codec_type="video" pix_fmt="{pix_fmt}" bits_per_raw_sample="{bit_depth}" />',
            "</streams>",
            "</ffprobe:ffprobe>",
        )
    )
    path.write_bytes(gzip.compress("\n".join(lines).encode("utf-8")))


def test_streaming_parser_handles_namespaces_invalid_values_and_missing_series(
    tmp_path: Path,
) -> None:
    source = tmp_path / "metrics.xml.gz"
    _write_qctools_xml(
        source,
        omit=frozenset({"audio_phase"}),
        include_invalid=True,
    )
    data = parse_qctools_graph_data(source, fallback_bit_depth="8 bit")
    assert data.bit_depth == 8
    assert data.duration_seconds == pytest.approx(31 / 25)
    assert data.invalid_timestamps == 1
    assert data.invalid_values == 1
    assert data.missing_series == ("audio_phase",)
    assert len(data.series["saturation_max"]) == 32
    assert "invalid timestamps" in " ".join(data.parser_warnings)


def test_downsampling_preserves_maxima_minima_means_and_extrema() -> None:
    values = [float(index) for index in range(100)]
    values[50] = 500.0
    values[51] = -200.0
    series = MetricSeries(tuple(float(index) for index in range(100)), tuple(values))
    maximum = downsample_series(
        series,
        start_time=0,
        end_time=99,
        maximum_points=10,
        aggregation="max",
    )
    minimum = downsample_series(
        series,
        start_time=0,
        end_time=99,
        maximum_points=10,
        aggregation="min",
    )
    extrema = downsample_series(
        series,
        start_time=0,
        end_time=99,
        maximum_points=10,
        aggregation="extrema",
    )
    mean = downsample_series(
        series,
        start_time=0,
        end_time=99,
        maximum_points=10,
        aggregation="mean",
    )
    assert max(point.high for point in maximum) == 500
    assert min(point.low for point in minimum) == -200
    assert any(point.low == -200 and point.high == 500 for point in extrema)
    affected = next(point for point in mean if point.bucket == 5)
    assert affected.low == affected.high
    assert -200 < affected.low < 500


def test_time_and_saturation_scales_match_upstream_contract() -> None:
    assert format_graph_time(0) == "0:00:00.0"
    assert format_graph_time(3661.25) == "1:01:01.2"
    assert saturation_limits(8) == (124.0, 183.0)
    assert saturation_limits("10 bit") == (496.0, 725.0)
    with pytest.raises(ValueError, match="Unsupported bit depth"):
        saturation_limits(12)


def test_generate_validated_jpeg_with_missing_panel_warning(tmp_path: Path) -> None:
    assert jpeg_writer_available()
    source = tmp_path / "metrics.xml.gz"
    target = tmp_path / "capture_QC_output_graphs.jpeg"
    _write_qctools_xml(source, omit=frozenset({"audio_phase"}))
    result = generate_qctools_graph_image(
        source,
        target,
        title="capture",
        fallback_bit_depth=8,
    )
    validation = validate_qctools_graph_image(target)
    assert validation.valid
    assert target.read_bytes()[:2] == b"\xff\xd8"
    assert (validation.width, validation.height) == (GRAPH_WIDTH, GRAPH_HEIGHT)
    assert result.missing_series == ("audio_phase",)
    assert "audio phase" in " ".join(result.warnings)
    image = QImage(str(target))
    colors = {
        image.pixelColor(x, y).rgba()
        for x in range(0, image.width(), 160)
        for y in range(0, image.height(), 90)
    }
    assert len(colors) > 8
    assert GRAPH_JPEG_QUALITY == 92


def test_parser_detects_ten_bit_stream_and_cancellation(tmp_path: Path) -> None:
    source = tmp_path / "metrics10.xml.gz"
    _write_qctools_xml(source, bit_depth=10, frame_count=300)
    data = parse_qctools_graph_data(source, fallback_bit_depth=8)
    assert data.bit_depth == 10
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(QCToolsGraphCancelled):
        parse_qctools_graph_data(source, cancel_event=cancel)


def test_graph_requires_usable_metrics_and_refuses_existing_staging_file(
    tmp_path: Path,
) -> None:
    empty = tmp_path / "empty.xml.gz"
    empty.write_bytes(
        gzip.compress(
            b'<ffprobe:ffprobe xmlns:ffprobe="http://www.ffmpeg.org/schema/ffprobe"><frames /></ffprobe:ffprobe>'
        )
    )
    output = tmp_path / "graph.jpeg"
    with pytest.raises(ValueError, match="no usable graph metrics"):
        generate_qctools_graph_image(empty, output, title="empty")
    output.write_bytes(b"foreign")
    with pytest.raises(FileExistsError):
        generate_qctools_graph_image(empty, output, title="empty")


def test_graph_validation_rejects_wrong_dimensions(tmp_path: Path) -> None:
    image = QImage(320, 200, QImage.Format.Format_RGB32)
    image.fill(QColor("white"))
    path = tmp_path / "small.jpeg"
    assert image.save(str(path), "JPEG", 90)
    validation = validate_qctools_graph_image(path)
    assert not validation.valid
    assert "dimensions" in validation.errors[0]
