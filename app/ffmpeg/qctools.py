"""QCTools command planning, cancellation, and report validation helpers.

The helpers in this module deliberately keep capture orchestration out of the
implementation.  Command builders and metric parsers are pure, while the one
process runner has explicit cancellation and timeout inputs so callers can use
it safely from a session worker.
"""

from __future__ import annotations

import gzip
import json
import os
import subprocess
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol, Sequence

from app.ffmpeg.process_utils import normalize_windows_returncode


QCTOOLS_FILTERS = "signalstats+aphasemeter+astats+ssim"
SATURATION_OUTLIER_THRESHOLD = 14
AUDIO_OUTLIER_THRESHOLD = 10
BROADCAST_RANGE_OUTLIER_THRESHOLD = 14


class CancellationToken(Protocol):
    def is_set(self) -> bool: ...


@dataclass(frozen=True)
class CancellableProcessResult:
    command: tuple[str, ...]
    raw_exit_code: int | None
    signed_exit_code: int | None
    stdout: str = ""
    stderr: str = ""
    cancelled: bool = False
    timed_out: bool = False
    duration_seconds: float = 0.0

    @property
    def succeeded(self) -> bool:
        return (
            self.signed_exit_code == 0
            and not self.cancelled
            and not self.timed_out
        )


@dataclass(frozen=True)
class QCToolsMetrics:
    saturation_outliers: int = 0
    audio_peak_outliers: int = 0
    broadcast_range_outliers: int = 0
    peak_volume_db: float | None = None
    frames_with_metrics: int = 0

    @property
    def warnings(self) -> tuple[str, ...]:
        warnings: list[str] = []
        if self.saturation_outliers > SATURATION_OUTLIER_THRESHOLD:
            warnings.append(
                f"{self.saturation_outliers} frames contain illegal "
                "saturation values"
            )
        if self.audio_peak_outliers > AUDIO_OUTLIER_THRESHOLD:
            warnings.append(
                f"{self.audio_peak_outliers} frames contain clipped audio"
            )
        if self.broadcast_range_outliers > BROADCAST_RANGE_OUTLIER_THRESHOLD:
            warnings.append(
                f"{self.broadcast_range_outliers} frames contain pixels "
                "outside broadcast range"
            )
        return tuple(warnings)


@dataclass(frozen=True)
class QCToolsValidation:
    valid: bool
    errors: tuple[str, ...] = field(default_factory=tuple)
    warnings: tuple[str, ...] = field(default_factory=tuple)
    size: int = 0
    metrics: QCToolsMetrics | None = None


def build_qctools_command(
    qcli_path: str | Path,
    input_path: str | Path,
    output_path: str | Path,
    *,
    audio_track: int = 1,
    filters: str = QCTOOLS_FILTERS,
) -> list[str]:
    """Build upstream-compatible file-input ``qcli`` arguments."""
    if audio_track < 1:
        raise ValueError("audio_track must be at least 1")
    if not filters.strip():
        raise ValueError("QCTools filters cannot be empty")
    return [
        str(qcli_path),
        "-audio",
        str(audio_track),
        "-f",
        filters,
        "-i",
        str(input_path),
        "-o",
        str(output_path),
    ]


def build_qctools_xml_extract_command(
    ffmpeg_path: str | Path,
    report_path: str | Path,
    xml_path: str | Path,
) -> list[str]:
    """Build a non-overwriting command that extracts attachment zero."""
    return [
        str(ffmpeg_path),
        "-hide_banner",
        "-nostdin",
        "-v",
        "error",
        "-n",
        "-dump_attachment:t:0",
        str(xml_path),
        "-i",
        str(report_path),
        "-map",
        "0:v?",
        "-f",
        "null",
        os.devnull,
    ]


def run_cancellable(
    command: Sequence[str | Path],
    *,
    cancel_event: CancellationToken | None = None,
    timeout: float | None = None,
    poll_interval: float = 0.1,
    max_output_chars: int = 200_000,
) -> CancellableProcessResult:
    """Run argv without a shell and terminate it on cancellation or timeout."""
    argv = tuple(str(argument) for argument in command)
    if not argv:
        raise ValueError("command cannot be empty")
    if timeout is not None and timeout <= 0:
        raise ValueError("timeout must be positive")
    if poll_interval <= 0:
        raise ValueError("poll_interval must be positive")
    if max_output_chars < 0:
        raise ValueError("max_output_chars cannot be negative")

    started = time.monotonic()
    if cancel_event is not None and cancel_event.is_set():
        return CancellableProcessResult(
            command=argv,
            raw_exit_code=None,
            signed_exit_code=None,
            cancelled=True,
            duration_seconds=0.0,
        )

    try:
        process = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except OSError as exc:
        return CancellableProcessResult(
            command=argv,
            raw_exit_code=None,
            signed_exit_code=None,
            stderr=str(exc),
            duration_seconds=time.monotonic() - started,
        )

    cancelled = False
    timed_out = False
    stdout = ""
    stderr = ""
    while True:
        elapsed = time.monotonic() - started
        if cancel_event is not None and cancel_event.is_set():
            cancelled = True
            break
        if timeout is not None and elapsed >= timeout:
            timed_out = True
            break
        wait_for = poll_interval
        if timeout is not None:
            wait_for = min(wait_for, max(0.001, timeout - elapsed))
        try:
            stdout, stderr = process.communicate(timeout=wait_for)
            break
        except subprocess.TimeoutExpired:
            continue

    if cancelled or timed_out:
        process.terminate()
        try:
            stdout, stderr = process.communicate(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()
            stdout, stderr = process.communicate()

    raw_code = process.returncode
    if max_output_chars == 0:
        stdout = ""
        stderr = ""
    else:
        stdout = (stdout or "")[-max_output_chars:]
        stderr = (stderr or "")[-max_output_chars:]
    return CancellableProcessResult(
        command=argv,
        raw_exit_code=raw_code,
        signed_exit_code=normalize_windows_returncode(raw_code),
        stdout=stdout,
        stderr=stderr,
        cancelled=cancelled,
        timed_out=timed_out,
        duration_seconds=time.monotonic() - started,
    )


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _xml_bytes(payload: str | bytes) -> bytes:
    if isinstance(payload, str):
        return payload.encode("utf-8")
    return payload


def parse_qctools_metrics(
    xml: str | bytes,
    *,
    bit_depth: int | str = 8,
) -> QCToolsMetrics:
    """Parse the three vrecord warning metrics from QCTools XML."""
    data = _xml_bytes(xml)
    if data.startswith(b"\x1f\x8b"):
        data = gzip.decompress(data)
    root = ET.fromstring(data)
    try:
        depth = int(str(bit_depth).split()[0])
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Unsupported bit depth: {bit_depth}") from exc
    if depth not in {8, 10}:
        raise ValueError(f"Unsupported bit depth: {bit_depth}")
    saturation_limit = 496.0 if depth == 10 else 124.0

    saturation = 0
    audio = 0
    broadcast = 0
    peaks: list[float] = []
    metric_counts = {
        "lavfi.signalstats.SATMAX": 0,
        "lavfi.astats.Overall.Peak_level": 0,
        "lavfi.signalstats.BRNG": 0,
    }
    for element in root.iter():
        if _local_name(element.tag) != "tag":
            continue
        key = element.attrib.get("key", "")
        raw_value = element.attrib.get("value")
        if raw_value is None:
            continue
        try:
            value = float(raw_value)
        except ValueError:
            continue
        if key in metric_counts:
            metric_counts[key] += 1
        if key == "lavfi.signalstats.SATMAX" and value > saturation_limit:
            saturation += 1
        elif key == "lavfi.astats.Overall.Peak_level":
            peaks.append(value)
            if value >= -0.01:
                audio += 1
        elif key == "lavfi.signalstats.BRNG" and value >= 0.03:
            broadcast += 1

    # QCTools emits one SATMAX value per analyzed frame.  It is the most
    # stable count across report versions; fall back to peak/BRNG counts for
    # sparse synthetic reports.
    frames_with_metrics = max(metric_counts.values(), default=0)
    return QCToolsMetrics(
        saturation_outliers=saturation,
        audio_peak_outliers=audio,
        broadcast_range_outliers=broadcast,
        peak_volume_db=max(peaks) if peaks else None,
        frames_with_metrics=frames_with_metrics,
    )


def validate_qctools_xml(
    path: str | Path,
    *,
    bit_depth: int | str = 8,
) -> QCToolsValidation:
    xml_path = Path(path)
    try:
        data = xml_path.read_bytes()
    except OSError as exc:
        return QCToolsValidation(False, (f"Cannot read QCTools XML: {exc}",))
    if not data:
        return QCToolsValidation(False, ("QCTools XML is empty",), size=0)
    try:
        metrics = parse_qctools_metrics(data, bit_depth=bit_depth)
    except (ET.ParseError, EOFError, OSError, ValueError) as exc:
        return QCToolsValidation(
            False,
            (f"Invalid QCTools XML: {exc}",),
            size=len(data),
        )
    if metrics.frames_with_metrics == 0:
        return QCToolsValidation(
            False,
            ("QCTools XML contains no supported frame metrics",),
            size=len(data),
            metrics=metrics,
        )
    return QCToolsValidation(
        True,
        warnings=metrics.warnings,
        size=len(data),
        metrics=metrics,
    )


def parse_qctools_report_probe_json(text: str) -> QCToolsValidation:
    """Validate an ffprobe JSON inventory for a QCTools Matroska report."""
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        return QCToolsValidation(False, (f"Invalid ffprobe JSON: {exc}",))
    if not isinstance(payload, dict):
        return QCToolsValidation(False, ("ffprobe result is not an object",))
    format_info = payload.get("format")
    format_name = (
        format_info.get("format_name", "")
        if isinstance(format_info, dict)
        else ""
    )
    if not any(name in {"matroska", "webm"} for name in format_name.split(",")):
        return QCToolsValidation(False, ("QCTools report is not Matroska",))
    streams = payload.get("streams", [])
    if not isinstance(streams, list):
        streams = []
    has_attachment = any(
        isinstance(stream, dict) and stream.get("codec_type") == "attachment"
        for stream in streams
    )
    errors: list[str] = []
    if not has_attachment:
        errors.append("QCTools report has no XML attachment")
    return QCToolsValidation(not errors, tuple(errors))


def build_qctools_report_probe_command(
    ffprobe_path: str | Path,
    report_path: str | Path,
) -> list[str]:
    return [
        str(ffprobe_path),
        "-v",
        "error",
        "-show_entries",
        "format=format_name:stream=codec_type,codec_name:stream_tags=filename,mimetype",
        "-of",
        "json",
        str(report_path),
    ]


def validate_qctools_report(
    path: str | Path,
    *,
    ffprobe_path: str | Path | None = None,
    timeout: float = 15,
) -> QCToolsValidation:
    report_path = Path(path)
    try:
        size = report_path.stat().st_size
        with report_path.open("rb") as stream:
            header = stream.read(4)
    except OSError as exc:
        return QCToolsValidation(False, (f"Cannot read QCTools report: {exc}",))
    if size == 0:
        return QCToolsValidation(False, ("QCTools report is empty",), size=0)
    if header != b"\x1aE\xdf\xa3":
        return QCToolsValidation(
            False,
            ("QCTools report does not have a Matroska header",),
            size=size,
        )
    if ffprobe_path is None:
        return QCToolsValidation(True, size=size)
    result = run_cancellable(
        build_qctools_report_probe_command(ffprobe_path, report_path),
        timeout=timeout,
    )
    if not result.succeeded:
        detail = result.stderr.strip() or "ffprobe could not inspect the report"
        return QCToolsValidation(False, (detail,), size=size)
    validation = parse_qctools_report_probe_json(result.stdout)
    return QCToolsValidation(
        validation.valid,
        validation.errors,
        validation.warnings,
        size=size,
        metrics=validation.metrics,
    )
