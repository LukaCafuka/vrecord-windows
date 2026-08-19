"""Create upstream-style QC graph JPEGs from QCTools XML.

The renderer intentionally uses only Python's standard library and PySide6,
which is already required by the application.  QCTools XML can be very large,
so parsing is streaming and rendering reduces each metric to the available
horizontal pixels while preserving the values most useful for QC review.
"""

from __future__ import annotations

import gzip
import math
import os
import threading
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from PySide6.QtCore import QIODevice, QRectF, QSaveFile, Qt
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontDatabase,
    QImage,
    QImageReader,
    QImageWriter,
    QPainter,
    QPainterPath,
    QPen,
)


GRAPH_WIDTH = 1920
GRAPH_HEIGHT = 1080
GRAPH_JPEG_QUALITY = 92
GRAPH_SUFFIX = "_QC_output_graphs.jpeg"
GRAPH_VERSION = 2
_FONT_LOCK = threading.Lock()
_GRAPH_FONT_FAMILY: str | None = None

_METRIC_KEYS = {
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
_KEY_TO_NAME = {value: key for key, value in _METRIC_KEYS.items()}
_AUDIO_METRICS = frozenset(
    {"audio_min", "audio_max", "audio_peak", "audio_phase"}
)
_VIDEO_METRICS = frozenset(set(_METRIC_KEYS) - set(_AUDIO_METRICS))
_DISPLAY_NAMES = {
    "audio_min": "audio minimum level",
    "audio_max": "audio maximum level",
    "audio_peak": "peak audio level",
    "audio_phase": "audio phase",
    "broadcast_range": "broadcast-range percentage",
    "temporal_outliers": "temporal outliers",
    "saturation_max": "SATMAX",
    "saturation_avg": "SATAVG",
    "ssim_y": "SSIM Y",
    "ssim_u": "SSIM U",
    "ssim_v": "SSIM V",
}


class CancellationToken(Protocol):
    def is_set(self) -> bool: ...


class QCToolsGraphCancelled(RuntimeError):
    """Raised when finalization cancellation interrupts parsing or rendering."""


@dataclass(frozen=True)
class MetricSeries:
    times: tuple[float, ...] = ()
    values: tuple[float, ...] = ()

    def __post_init__(self) -> None:
        if len(self.times) != len(self.values):
            raise ValueError("MetricSeries times and values must have equal length")

    def __len__(self) -> int:
        return len(self.values)


@dataclass(frozen=True)
class QCToolsGraphData:
    series: dict[str, MetricSeries]
    bit_depth: int
    start_time: float
    end_time: float
    invalid_timestamps: int = 0
    invalid_values: int = 0
    parser_warnings: tuple[str, ...] = field(default_factory=tuple)

    @property
    def duration_seconds(self) -> float:
        return max(0.0, self.end_time - self.start_time)

    @property
    def missing_series(self) -> tuple[str, ...]:
        return tuple(
            name for name in _METRIC_KEYS if not self.series.get(name)
        )

    @property
    def usable_series_count(self) -> int:
        return sum(bool(self.series.get(name)) for name in _METRIC_KEYS)

    @property
    def point_count(self) -> int:
        return sum(len(self.series.get(name, MetricSeries())) for name in _METRIC_KEYS)


@dataclass(frozen=True)
class DownsampledPoint:
    bucket: int
    time: float
    low: float
    high: float


@dataclass(frozen=True)
class QCToolsGraphValidation:
    valid: bool
    errors: tuple[str, ...] = ()
    size: int = 0
    width: int = 0
    height: int = 0


@dataclass(frozen=True)
class QCToolsGraphResult:
    path: Path
    warnings: tuple[str, ...] = ()
    missing_series: tuple[str, ...] = ()
    source_points: int = 0
    size: int = 0
    width: int = GRAPH_WIDTH
    height: int = GRAPH_HEIGHT


def jpeg_writer_available() -> bool:
    """Return whether this Qt installation can encode JPEG images."""
    return b"jpeg" in {
        bytes(item).lower() for item in QImageWriter.supportedImageFormats()
    }


def _graph_font(point_size: int) -> QFont:
    """Return a font with real glyphs even under Qt's offscreen backend."""
    global _GRAPH_FONT_FAMILY
    with _FONT_LOCK:
        if _GRAPH_FONT_FAMILY is None:
            windows = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
            candidates = (
                windows / "segoeui.ttf",
                windows / "arial.ttf",
                Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
            )
            for candidate in candidates:
                if not candidate.is_file():
                    continue
                identifier = QFontDatabase.addApplicationFont(str(candidate))
                families = (
                    QFontDatabase.applicationFontFamilies(identifier)
                    if identifier >= 0
                    else []
                )
                if families:
                    _GRAPH_FONT_FAMILY = families[0]
                    break
            if _GRAPH_FONT_FAMILY is None:
                _GRAPH_FONT_FAMILY = "Sans Serif"
    return QFont(_GRAPH_FONT_FAMILY, point_size)


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _is_cancelled(cancel_event: CancellationToken | None) -> bool:
    return cancel_event is not None and cancel_event.is_set()


def _check_cancelled(cancel_event: CancellationToken | None) -> None:
    if _is_cancelled(cancel_event):
        raise QCToolsGraphCancelled("QCTools graph generation was cancelled")


def _finite_float(value: str | None) -> float | None:
    if value is None:
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def _resolve_bit_depth(
    pix_fmt: str,
    bits_per_raw_sample: str,
    fallback: int | str,
) -> int:
    if "10" in pix_fmt:
        return 10
    raw_bits = _finite_float(bits_per_raw_sample)
    if raw_bits is not None and raw_bits > 8:
        return 10
    try:
        depth = int(str(fallback).split()[0])
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Unsupported bit depth: {fallback}") from exc
    if depth not in {8, 10}:
        raise ValueError(f"Unsupported bit depth: {fallback}")
    return depth


def parse_qctools_graph_data(
    path: str | Path,
    *,
    fallback_bit_depth: int | str = 8,
    cancel_event: CancellationToken | None = None,
) -> QCToolsGraphData:
    """Stream the graph metrics from a compressed QCTools XML attachment."""
    xml_path = Path(path)
    values: dict[str, list[float]] = {name: [] for name in _METRIC_KEYS}
    times: dict[str, list[float]] = {name: [] for name in _METRIC_KEYS}
    invalid_timestamps = 0
    invalid_values = 0
    frame_count = 0
    pix_fmt = ""
    bits_per_raw_sample = ""

    try:
        stream = gzip.open(xml_path, "rb")
    except OSError as exc:
        raise ValueError(f"Cannot open QCTools XML: {exc}") from exc

    try:
        with stream:
            for _event, element in ET.iterparse(stream, events=("end",)):
                name = _local_name(element.tag)
                if name == "frame":
                    frame_count += 1
                    if frame_count % 256 == 0:
                        _check_cancelled(cancel_event)
                    media_type = element.attrib.get("media_type", "")
                    timestamp = _finite_float(
                        element.attrib.get("pkt_pts_time")
                        or element.attrib.get("pts_time")
                    )
                    if timestamp is None or timestamp < 0:
                        invalid_timestamps += 1
                        element.clear()
                        continue
                    permitted = (
                        _AUDIO_METRICS
                        if media_type == "audio"
                        else _VIDEO_METRICS
                        if media_type == "video"
                        else frozenset()
                    )
                    for child in element:
                        if _local_name(child.tag) != "tag":
                            continue
                        metric_name = _KEY_TO_NAME.get(child.attrib.get("key", ""))
                        if metric_name is None or metric_name not in permitted:
                            continue
                        metric_value = _finite_float(child.attrib.get("value"))
                        if metric_value is None:
                            invalid_values += 1
                            continue
                        times[metric_name].append(timestamp)
                        values[metric_name].append(metric_value)
                    element.clear()
                elif name == "stream" and element.attrib.get("codec_type") == "video":
                    pix_fmt = element.attrib.get("pix_fmt", pix_fmt)
                    bits_per_raw_sample = element.attrib.get(
                        "bits_per_raw_sample", bits_per_raw_sample
                    )
                    element.clear()
    except (OSError, EOFError, ET.ParseError) as exc:
        raise ValueError(f"Invalid QCTools XML: {exc}") from exc
    _check_cancelled(cancel_event)

    series = {
        name: MetricSeries(tuple(times[name]), tuple(values[name]))
        for name in _METRIC_KEYS
    }
    all_times = [
        timestamp
        for metric in series.values()
        for timestamp in metric.times
    ]
    if all_times:
        start_time = min(all_times)
        end_time = max(all_times)
    else:
        start_time = end_time = 0.0
    warnings: list[str] = []
    if invalid_timestamps:
        warnings.append(
            f"Ignored {invalid_timestamps} QCTools frame(s) with invalid timestamps"
        )
    if invalid_values:
        warnings.append(
            f"Ignored {invalid_values} non-finite or invalid QCTools metric value(s)"
        )
    return QCToolsGraphData(
        series=series,
        bit_depth=_resolve_bit_depth(
            pix_fmt, bits_per_raw_sample, fallback_bit_depth
        ),
        start_time=start_time,
        end_time=end_time,
        invalid_timestamps=invalid_timestamps,
        invalid_values=invalid_values,
        parser_warnings=tuple(warnings),
    )


def downsample_series(
    series: MetricSeries,
    *,
    start_time: float,
    end_time: float,
    maximum_points: int,
    aggregation: str,
) -> tuple[DownsampledPoint, ...]:
    """Reduce a metric into time buckets without hiding QC extrema."""
    if maximum_points <= 0:
        raise ValueError("maximum_points must be positive")
    if aggregation not in {"min", "max", "mean", "extrema"}:
        raise ValueError(f"Unsupported aggregation: {aggregation}")
    if not series:
        return ()
    span = max(end_time - start_time, 1e-9)
    lows = [math.inf] * maximum_points
    highs = [-math.inf] * maximum_points
    sums = [0.0] * maximum_points
    time_sums = [0.0] * maximum_points
    counts = [0] * maximum_points
    for timestamp, value in zip(series.times, series.values, strict=True):
        relative = min(1.0, max(0.0, (timestamp - start_time) / span))
        bucket = min(maximum_points - 1, int(relative * maximum_points))
        lows[bucket] = min(lows[bucket], value)
        highs[bucket] = max(highs[bucket], value)
        sums[bucket] += value
        time_sums[bucket] += timestamp
        counts[bucket] += 1
    output: list[DownsampledPoint] = []
    for bucket, count in enumerate(counts):
        if not count:
            continue
        if aggregation == "min":
            low = high = lows[bucket]
        elif aggregation == "max":
            low = high = highs[bucket]
        elif aggregation == "mean":
            low = high = sums[bucket] / count
        else:
            low, high = lows[bucket], highs[bucket]
        output.append(
            DownsampledPoint(
                bucket=bucket,
                time=time_sums[bucket] / count,
                low=low,
                high=high,
            )
        )
    return tuple(output)


def format_graph_time(seconds: float) -> str:
    """Format elapsed seconds like the upstream graph time axis."""
    seconds = max(0.0, seconds)
    hours = int(seconds // 3600)
    minutes = int((seconds % 3600) // 60)
    remaining = seconds % 60
    return f"{hours}:{minutes:02d}:{remaining:04.1f}"


def saturation_limits(bit_depth: int | str) -> tuple[float, float]:
    """Return the upstream palette ceiling and plot ceiling for saturation."""
    try:
        depth = int(str(bit_depth).split()[0])
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Unsupported bit depth: {bit_depth}") from exc
    if depth == 8:
        return 124.0, 183.0
    if depth == 10:
        return 496.0, 725.0
    raise ValueError(f"Unsupported bit depth: {bit_depth}")


def _nice_step(raw_step: float) -> float:
    if raw_step <= 0:
        return 1.0
    power = 10 ** math.floor(math.log10(raw_step))
    fraction = raw_step / power
    nice = 1 if fraction <= 1 else 2 if fraction <= 2 else 5 if fraction <= 5 else 10
    return nice * power


def _time_ticks(duration: float) -> tuple[float, ...]:
    if duration <= 0:
        return (0.0,)
    step = _nice_step(duration / 8)
    ticks = [0.0]
    current = step
    while current < duration:
        ticks.append(current)
        current += step
    if not math.isclose(ticks[-1], duration):
        ticks.append(duration)
    return tuple(ticks)


def _value_text(value: float) -> str:
    magnitude = abs(value)
    if magnitude >= 1_000_000 or (0 < magnitude < 0.001):
        return f"{value:.1e}"
    if magnitude >= 100:
        return f"{value:.0f}"
    if magnitude >= 10:
        return f"{value:.1f}"
    return f"{value:.2f}".rstrip("0").rstrip(".")


def _x_for_time(data: QCToolsGraphData, rect: QRectF, timestamp: float) -> float:
    span = max(data.duration_seconds, 1e-9)
    relative = min(1.0, max(0.0, (timestamp - data.start_time) / span))
    return rect.left() + relative * rect.width()


def _y_for_value(rect: QRectF, value: float, minimum: float, maximum: float) -> float:
    if maximum <= minimum:
        return rect.center().y()
    relative = min(1.0, max(0.0, (value - minimum) / (maximum - minimum)))
    return rect.bottom() - relative * rect.height()


def _draw_axes(
    painter: QPainter,
    rect: QRectF,
    *,
    title: str,
    minimum: float,
    maximum: float,
    ticks: tuple[float, ...],
    duration: float,
    top_time_labels: bool = False,
    bottom_time_labels: bool = False,
) -> None:
    painter.fillRect(rect, QColor("white"))
    grid_pen = QPen(QColor("#b0b0b0"), 1)
    grid_pen.setStyle(Qt.PenStyle.DotLine)
    painter.setPen(grid_pen)
    for index in range(5):
        y = rect.top() + rect.height() * index / 4
        painter.drawLine(rect.left(), y, rect.right(), y)
        value = maximum - (maximum - minimum) * index / 4
        painter.setPen(QPen(QColor("#666666"), 1))
        painter.drawText(
            QRectF(4, y - 9, rect.left() - 10, 18),
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
            _value_text(value),
        )
        painter.setPen(grid_pen)
    span = max(duration, 1e-9)
    for tick in ticks:
        x = rect.left() + min(1.0, tick / span) * rect.width()
        painter.drawLine(x, rect.top(), x, rect.bottom())
        painter.setPen(QPen(QColor("#666666"), 1))
        label_rect = QRectF(x - 55, rect.top() - 24, 110, 20)
        if top_time_labels:
            painter.drawText(label_rect, Qt.AlignmentFlag.AlignCenter, format_graph_time(tick))
        if bottom_time_labels:
            painter.drawText(
                QRectF(x - 55, rect.bottom() + 3, 110, 20),
                Qt.AlignmentFlag.AlignCenter,
                format_graph_time(tick),
            )
        painter.setPen(grid_pen)
    painter.setPen(QPen(QColor("#777777"), 1))
    painter.drawRect(rect)
    painter.setPen(QPen(QColor("#111111"), 1))
    painter.drawText(
        QRectF(rect.left(), rect.top() + 2, rect.width(), 18),
        Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop,
        title,
    )


def _draw_no_data(painter: QPainter, rect: QRectF) -> None:
    painter.setPen(QPen(QColor("#777777"), 1))
    font = painter.font()
    font.setItalic(True)
    painter.setFont(font)
    painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, "No data")
    font.setItalic(False)
    painter.setFont(font)


def _draw_line(
    painter: QPainter,
    data: QCToolsGraphData,
    rect: QRectF,
    points: tuple[DownsampledPoint, ...],
    *,
    minimum: float,
    maximum: float,
    color: QColor,
    width: float = 1.5,
) -> None:
    if not points:
        return
    path = QPainterPath()
    first = points[0]
    path.moveTo(
        _x_for_time(data, rect, first.time),
        _y_for_value(rect, first.high, minimum, maximum),
    )
    for point in points[1:]:
        path.lineTo(
            _x_for_time(data, rect, point.time),
            _y_for_value(rect, point.high, minimum, maximum),
        )
    painter.setPen(QPen(color, width))
    painter.drawPath(path)


def _draw_colored_line(
    painter: QPainter,
    data: QCToolsGraphData,
    rect: QRectF,
    points: tuple[DownsampledPoint, ...],
    *,
    minimum: float,
    maximum: float,
    color_for_value,
    width: float = 1.5,
) -> None:
    if len(points) == 1:
        point = points[0]
        painter.setPen(QPen(color_for_value(point.high), width))
        painter.drawPoint(
            _x_for_time(data, rect, point.time),
            _y_for_value(rect, point.high, minimum, maximum),
        )
        return
    for previous, current in zip(points, points[1:]):
        painter.setPen(QPen(color_for_value(current.high), width))
        painter.drawLine(
            _x_for_time(data, rect, previous.time),
            _y_for_value(rect, previous.high, minimum, maximum),
            _x_for_time(data, rect, current.time),
            _y_for_value(rect, current.high, minimum, maximum),
        )


def _draw_extrema(
    painter: QPainter,
    data: QCToolsGraphData,
    rect: QRectF,
    points: tuple[DownsampledPoint, ...],
    *,
    minimum: float,
    maximum: float,
    color_for_value,
) -> None:
    for point in points:
        painter.setPen(QPen(color_for_value(point.high), 1))
        x = _x_for_time(data, rect, point.time)
        painter.drawLine(
            x,
            _y_for_value(rect, point.low, minimum, maximum),
            x,
            _y_for_value(rect, point.high, minimum, maximum),
        )


def _draw_bars(
    painter: QPainter,
    data: QCToolsGraphData,
    rect: QRectF,
    points: tuple[DownsampledPoint, ...],
    *,
    minimum: float,
    maximum: float,
    color_for_value,
) -> None:
    baseline = _y_for_value(rect, max(0.0, minimum), minimum, maximum)
    for point in points:
        painter.setPen(QPen(color_for_value(point.high), 1))
        x = _x_for_time(data, rect, point.time)
        painter.drawLine(
            x,
            baseline,
            x,
            _y_for_value(rect, point.high, minimum, maximum),
        )


def _draw_legend(
    painter: QPainter,
    rect: QRectF,
    entries: tuple[tuple[str, QColor], ...],
    *,
    x_offset: float = 18,
) -> None:
    x = rect.right() + x_offset
    y = rect.center().y() - len(entries) * 10
    for label, color in entries:
        painter.setPen(QPen(color, 3))
        painter.drawLine(x, y + 7, x + 15, y + 7)
        painter.setPen(QPen(QColor("#333333"), 1))
        painter.drawText(
            QRectF(x + 22, y, 120, 16),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            label,
        )
        y += 20


def _draw_color_scale(
    painter: QPainter,
    rect: QRectF,
    *,
    minimum: float,
    maximum: float,
    color_for_value,
) -> None:
    bar = QRectF(rect.right() + 18, rect.top() + 12, 10, rect.height() - 24)
    steps = max(1, int(bar.height()))
    for index in range(steps):
        relative = index / max(1, steps - 1)
        value = maximum - relative * (maximum - minimum)
        painter.setPen(QPen(color_for_value(value), 1))
        y = bar.top() + relative * bar.height()
        painter.drawLine(bar.left(), y, bar.right(), y)
    painter.setPen(QPen(QColor("#555555"), 1))
    painter.drawRect(bar)
    painter.drawText(
        QRectF(bar.right() + 5, bar.top() - 5, 90, 18),
        Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
        _value_text(maximum),
    )
    painter.drawText(
        QRectF(bar.right() + 5, bar.bottom() - 12, 90, 18),
        Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
        _value_text(minimum),
    )


def _threshold_color(value: float, stops: tuple[tuple[float, str], ...]) -> QColor:
    for threshold, color in stops:
        if value <= threshold:
            return QColor(color)
    return QColor(stops[-1][1])


def _audio_envelope_color(value: float, full_scale: float) -> QColor:
    ratio = abs(value) / max(full_scale, 1e-9)
    return _threshold_color(
        ratio,
        ((0.50, "#006400"), (0.70, "#00dd00"), (0.85, "#c8c800"), (0.95, "#ffa500"), (math.inf, "#ff0000")),
    )


def _peak_color(value: float) -> QColor:
    return _threshold_color(
        value,
        ((-35, "#006400"), (-15, "#00dd00"), (-5, "#c8c800"), (-0.5, "#ffa500"), (math.inf, "#ff0000")),
    )


def _phase_color(value: float) -> QColor:
    return _threshold_color(
        value,
        ((-0.8, "#ff0000"), (-0.6, "#ffa500"), (-0.4, "#c8c800"), (0.0, "#00dd00"), (math.inf, "#006400")),
    )


def _broadcast_color(value: float) -> QColor:
    return _threshold_color(
        value,
        ((0.01, "#006400"), (0.02, "#00dd00"), (0.04, "#fff000"), (0.05, "#ffa500"), (math.inf, "#ff0000")),
    )


def _saturation_color(value: float, bit_depth: int) -> QColor:
    scale = 4.0 if bit_depth == 10 else 1.0
    return _threshold_color(
        value,
        (
            (20 * scale, "#a0a0a0"),
            (44.35 * scale, "#bebebe"),
            (80 * scale, "#c8c800"),
            (88.7 * scale, "#a0ff20"),
            (103.45 * scale, "#006400"),
            (108.2 * scale, "#00ff00"),
            (113.2 * scale, "#a0ff20"),
            (118.2 * scale, "#ffa500"),
            (math.inf, "#ff0000"),
        ),
    )


def _symmetric_audio_range(data: QCToolsGraphData) -> float:
    values = (
        data.series["audio_min"].values + data.series["audio_max"].values
    )
    maximum = max((abs(value) for value in values), default=1.0)
    if maximum <= 1.1:
        return 1.0
    magnitude = 10 ** math.floor(math.log10(maximum))
    return math.ceil(maximum / magnitude) * magnitude


def _panel_points(
    data: QCToolsGraphData,
    name: str,
    width: int,
    aggregation: str,
) -> tuple[DownsampledPoint, ...]:
    return downsample_series(
        data.series[name],
        start_time=data.start_time,
        end_time=data.end_time,
        maximum_points=max(1, width),
        aggregation=aggregation,
    )


def render_qctools_graph(
    data: QCToolsGraphData,
    *,
    title: str,
    cancel_event: CancellationToken | None = None,
) -> QImage:
    """Render graph data into a 1920x1080 in-memory image."""
    if data.usable_series_count == 0:
        raise ValueError("QCTools XML contains no usable graph metrics")
    _check_cancelled(cancel_event)
    image = QImage(GRAPH_WIDTH, GRAPH_HEIGHT, QImage.Format.Format_RGB32)
    image.fill(QColor("white"))
    painter = QPainter(image)
    try:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setFont(_graph_font(10))
        painter.setPen(QPen(QColor("#111111"), 1))
        title_font = painter.font()
        title_font.setPointSize(12)
        painter.setFont(title_font)
        painter.drawText(
            QRectF(0, 8, GRAPH_WIDTH, 28),
            Qt.AlignmentFlag.AlignCenter,
            f"{title} QC Data Graphs (ver.{GRAPH_VERSION})",
        )
        body_font = painter.font()
        body_font.setPointSize(9)
        painter.setFont(body_font)

        left = 92.0
        right = 160.0
        top = 62.0
        bottom = 44.0
        gap = 5.0
        panel_height = (GRAPH_HEIGHT - top - bottom - gap * 6) / 7
        rects = tuple(
            QRectF(
                left,
                top + index * (panel_height + gap),
                GRAPH_WIDTH - left - right,
                panel_height,
            )
            for index in range(7)
        )
        tick_values = _time_ticks(data.duration_seconds)
        bucket_width = max(1, int(rects[0].width()))

        audio_range = _symmetric_audio_range(data)
        saturation_palette_max, saturation_plot_max = saturation_limits(
            data.bit_depth
        )
        specifications = (
            ("Min/Max Level", -audio_range, audio_range),
            ("Peak Level (dB)", -70.0, 0.0),
            ("Audio Phase", -1.0, 1.0),
            ("% Outside of Broadcast Range", 0.0, 0.1),
            (
                "% Temporal OUTliers",
                0.0,
                max(
                    0.05,
                    max(data.series["temporal_outliers"].values, default=0.0),
                ),
            ),
            ("Saturation Level", 0.0, saturation_plot_max),
            ("Structural Similarity Metric", 0.0, 1.0),
        )
        for index, (panel_title, minimum, maximum) in enumerate(specifications):
            _draw_axes(
                painter,
                rects[index],
                title=panel_title,
                minimum=minimum,
                maximum=maximum,
                ticks=tick_values,
                duration=data.duration_seconds,
                top_time_labels=index == 0,
                bottom_time_labels=index == 6,
            )

        _check_cancelled(cancel_event)
        # 1. Min/max audio envelope.
        audio_min = _panel_points(data, "audio_min", bucket_width, "min")
        audio_max = _panel_points(data, "audio_max", bucket_width, "max")
        if not audio_min and not audio_max:
            _draw_no_data(painter, rects[0])
        else:
            _draw_colored_line(
                painter,
                data,
                rects[0],
                audio_min,
                minimum=-audio_range,
                maximum=audio_range,
                color_for_value=lambda value: _audio_envelope_color(value, audio_range),
            )
            _draw_colored_line(
                painter,
                data,
                rects[0],
                audio_max,
                minimum=-audio_range,
                maximum=audio_range,
                color_for_value=lambda value: _audio_envelope_color(value, audio_range),
            )
            _draw_color_scale(
                painter,
                rects[0],
                minimum=-audio_range,
                maximum=audio_range,
                color_for_value=lambda value: _audio_envelope_color(value, audio_range),
            )

        # 2. Peak audio level.
        peaks = _panel_points(data, "audio_peak", bucket_width, "max")
        if not peaks:
            _draw_no_data(painter, rects[1])
        else:
            _draw_colored_line(
                painter,
                data,
                rects[1],
                peaks,
                minimum=-70,
                maximum=0,
                color_for_value=_peak_color,
                width=2,
            )
            _draw_color_scale(
                painter,
                rects[1],
                minimum=-50,
                maximum=0,
                color_for_value=_peak_color,
            )

        # 3. Phase correlation, retaining both extrema per time bucket.
        phase = _panel_points(data, "audio_phase", bucket_width, "extrema")
        if not phase:
            _draw_no_data(painter, rects[2])
        else:
            _draw_extrema(
                painter,
                data,
                rects[2],
                phase,
                minimum=-1,
                maximum=1,
                color_for_value=_phase_color,
            )
            _draw_color_scale(
                painter,
                rects[2],
                minimum=-1,
                maximum=1,
                color_for_value=_phase_color,
            )

        # 4. Broadcast range.
        broadcast = _panel_points(data, "broadcast_range", bucket_width, "max")
        if not broadcast:
            _draw_no_data(painter, rects[3])
        else:
            _draw_bars(
                painter,
                data,
                rects[3],
                broadcast,
                minimum=0,
                maximum=0.1,
                color_for_value=_broadcast_color,
            )
            _draw_color_scale(
                painter,
                rects[3],
                minimum=0,
                maximum=0.05,
                color_for_value=_broadcast_color,
            )

        # 5. Temporal outliers.
        temporal = _panel_points(data, "temporal_outliers", bucket_width, "max")
        temporal_max = specifications[4][2]
        if not temporal:
            _draw_no_data(painter, rects[4])
        else:
            _draw_line(
                painter,
                data,
                rects[4],
                temporal,
                minimum=0,
                maximum=temporal_max,
                color=QColor("#804080"),
                width=1.5,
            )

        # 6. Saturation maximum/average.
        saturation_max = _panel_points(data, "saturation_max", bucket_width, "max")
        saturation_avg = _panel_points(data, "saturation_avg", bucket_width, "mean")
        saturation_ymax = specifications[5][2]
        if not saturation_max and not saturation_avg:
            _draw_no_data(painter, rects[5])
        else:
            _draw_bars(
                painter,
                data,
                rects[5],
                saturation_max,
                minimum=0,
                maximum=saturation_ymax,
                color_for_value=lambda value: _saturation_color(value, data.bit_depth),
            )
            _draw_line(
                painter,
                data,
                rects[5],
                saturation_avg,
                minimum=0,
                maximum=saturation_ymax,
                color=QColor("#000000"),
                width=1.5,
            )
            _draw_color_scale(
                painter,
                rects[5],
                minimum=0,
                maximum=saturation_palette_max,
                color_for_value=lambda value: _saturation_color(value, data.bit_depth),
            )
            _draw_legend(
                painter,
                rects[5],
                (("SatMax", QColor("#00dd00")), ("SatAvg", QColor("#000000"))),
                x_offset=58,
            )

        # 7. SSIM planes, preserving the lowest value in each time bucket.
        ssim_series = (
            ("SSIM-Y", "ssim_y", QColor("#000000")),
            ("SSIM-U", "ssim_u", QColor("#006400")),
            ("SSIM-V", "ssim_v", QColor("#00008b")),
        )
        any_ssim = False
        for _label, metric, color in ssim_series:
            points = _panel_points(data, metric, bucket_width, "min")
            any_ssim = any_ssim or bool(points)
            _draw_line(
                painter,
                data,
                rects[6],
                points,
                minimum=0,
                maximum=1,
                color=color,
                width=1.5,
            )
        if not any_ssim:
            _draw_no_data(painter, rects[6])
        else:
            _draw_legend(
                painter,
                rects[6],
                tuple((label, color) for label, _metric, color in ssim_series),
            )
        _check_cancelled(cancel_event)
    finally:
        painter.end()
    return image


def validate_qctools_graph_image(
    path: str | Path,
    *,
    expected_width: int = GRAPH_WIDTH,
    expected_height: int = GRAPH_HEIGHT,
) -> QCToolsGraphValidation:
    image_path = Path(path)
    try:
        size = image_path.stat().st_size
        header = image_path.read_bytes()[:2]
    except OSError as exc:
        return QCToolsGraphValidation(False, (f"Cannot read QC graph image: {exc}",))
    errors: list[str] = []
    if size == 0:
        errors.append("QC graph image is empty")
    if header != b"\xff\xd8":
        errors.append("QC graph image is not JPEG")
    reader = QImageReader(str(image_path))
    reader.setDecideFormatFromContent(True)
    image = reader.read()
    if image.isNull():
        errors.append(f"Qt could not decode QC graph image: {reader.errorString()}")
        width = height = 0
    else:
        width, height = image.width(), image.height()
        if width != expected_width or height != expected_height:
            errors.append(
                f"QC graph dimensions are {width}x{height}; expected "
                f"{expected_width}x{expected_height}"
            )
    return QCToolsGraphValidation(
        not errors,
        tuple(errors),
        size=size,
        width=width,
        height=height,
    )


def generate_qctools_graph_image(
    xml_path: str | Path,
    output_path: str | Path,
    *,
    title: str,
    fallback_bit_depth: int | str = 8,
    cancel_event: CancellationToken | None = None,
) -> QCToolsGraphResult:
    """Parse, render, save, and validate one QC graph JPEG."""
    destination = Path(output_path)
    if destination.exists():
        raise FileExistsError(f"QC graph staging output already exists: {destination}")
    if not jpeg_writer_available():
        raise RuntimeError("Qt JPEG image writer is unavailable")
    data = parse_qctools_graph_data(
        xml_path,
        fallback_bit_depth=fallback_bit_depth,
        cancel_event=cancel_event,
    )
    if data.usable_series_count == 0:
        raise ValueError("QCTools XML contains no usable graph metrics")
    image = render_qctools_graph(data, title=title, cancel_event=cancel_event)
    _check_cancelled(cancel_event)
    destination.parent.mkdir(parents=True, exist_ok=True)
    output = QSaveFile(str(destination))
    if not output.open(QIODevice.OpenModeFlag.WriteOnly):
        raise OSError(f"Could not open QC graph staging file: {output.errorString()}")
    if not image.save(output, "JPEG", GRAPH_JPEG_QUALITY):
        output.cancelWriting()
        raise OSError("Qt could not encode the QC graph JPEG")
    if not output.commit():
        raise OSError(f"Could not commit QC graph staging file: {output.errorString()}")
    validation = validate_qctools_graph_image(destination)
    if not validation.valid:
        raise ValueError(validation.errors[0])
    missing = data.missing_series
    warnings = list(data.parser_warnings)
    if missing:
        warnings.append(
            "QC graph has no data for: "
            + ", ".join(_DISPLAY_NAMES[name] for name in missing)
        )
    return QCToolsGraphResult(
        path=destination,
        warnings=tuple(warnings),
        missing_series=missing,
        source_points=data.point_count,
        size=validation.size,
        width=validation.width,
        height=validation.height,
    )
