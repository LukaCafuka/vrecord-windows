from __future__ import annotations

import gzip
import json
import threading
from pathlib import Path
from unittest import mock

from app.ffmpeg.attachments import (
    AttachmentInventoryItem,
    AttachmentSpec,
    build_mkvmerge_inventory_command,
    build_mkvpropedit_attachment_command,
    capture_log_attachments,
    parse_mkvmerge_inventory,
    validate_attachment_inventory,
)
from app.ffmpeg.qctools import (
    build_qctools_command,
    build_qctools_xml_extract_command,
    parse_qctools_metrics,
    parse_qctools_report_probe_json,
    run_cancellable,
    validate_qctools_report,
    validate_qctools_xml,
)
from app.ffmpeg.toolchain import (
    ProcessingFFmpegCapabilities,
    parse_ffmpeg_encoders,
    parse_ffmpeg_filters,
    parse_ffmpeg_muxers,
    resolve_libx264_ffmpeg_path,
)


def _access_capabilities(path: str) -> ProcessingFFmpegCapabilities:
    return ProcessingFFmpegCapabilities(
        path,
        frozenset({"libx264", "aac"}),
        frozenset({"mp4"}),
        frozenset({"bwdif", "format"}),
    )


def test_ffmpeg_listing_parsers_and_access_capability() -> None:
    encoders = parse_ffmpeg_encoders(" V....D libx264 H.264\n A..... aac AAC")
    muxers = parse_ffmpeg_muxers("  E mp4 MP4\n DE matroska Matroska")
    filters = parse_ffmpeg_filters(" TS. bwdif V->V\n .. format V->V")
    caps = ProcessingFFmpegCapabilities("ffmpeg", encoders, muxers, filters)
    assert caps.supports_access_mp4


def test_resolve_libx264_ffmpeg_rejects_capture_only_build(tmp_path: Path) -> None:
    configured = tmp_path / "ffmpeg.exe"
    configured.touch()
    with mock.patch(
        "app.ffmpeg.toolchain.probe_processing_ffmpeg",
        side_effect=lambda path: _access_capabilities(path),
    ):
        assert resolve_libx264_ffmpeg_path(configured=str(configured)) == str(
            configured.resolve()
        )


def test_qctools_commands_are_upstream_compatible_and_non_overwriting(tmp_path: Path) -> None:
    report = tmp_path / "master.mkv.qctools.mkv"
    xml = tmp_path / "master.mkv.qctools.xml.gz"
    assert build_qctools_command("qcli", "master.mkv", report) == [
        "qcli", "-audio", "1", "-f", "signalstats+aphasemeter+astats+ssim",
        "-i", "master.mkv", "-o", str(report),
    ]
    extract = build_qctools_xml_extract_command("ffmpeg", report, xml)
    assert "-n" in extract
    assert extract.index("-dump_attachment:t:0") < extract.index("-i")
    assert "-y" not in extract


def test_qcli_report_output_keeps_format_selecting_suffix(tmp_path: Path) -> None:
    """qcli 1.4 emits gzip XML when the output is not named *.qctools.mkv."""
    report = tmp_path / ".vrecord-work-private" / "master.mkv.qctools.mkv"
    command = build_qctools_command("qcli", "master.mkv", report)
    assert command[-1] == str(report)
    assert Path(command[-1]).name.endswith(".qctools.mkv")
    assert ".qctools.partial.mkv" not in command[-1]


def test_qctools_metrics_gzip_validation_and_report_probe(tmp_path: Path) -> None:
    xml = b"""<ffprobe><frames><frame>
      <tag key="lavfi.signalstats.SATMAX" value="125" />
      <tag key="lavfi.astats.Overall.Peak_level" value="0.0" />
      <tag key="lavfi.signalstats.BRNG" value="0.04" />
    </frame></frames></ffprobe>"""
    metrics = parse_qctools_metrics(xml, bit_depth="8 bit")
    assert metrics.saturation_outliers == 1
    assert metrics.audio_peak_outliers == 1
    assert metrics.broadcast_range_outliers == 1
    assert metrics.peak_volume_db == 0.0
    xml_path = tmp_path / "report.xml.gz"
    xml_path.write_bytes(gzip.compress(xml))
    assert validate_qctools_xml(xml_path, bit_depth=8).valid

    report = tmp_path / "report.mkv"
    report.write_bytes(b"\x1aE\xdf\xa3payload")
    assert validate_qctools_report(report).valid
    probe = parse_qctools_report_probe_json(
        json.dumps(
            {
                "format": {"format_name": "matroska,webm"},
                "streams": [{"codec_type": "attachment"}],
            }
        )
    )
    assert probe.valid


def test_cancellable_runner_does_not_spawn_when_already_cancelled() -> None:
    cancel = threading.Event()
    cancel.set()
    with mock.patch("app.ffmpeg.qctools.subprocess.Popen") as popen:
        result = run_cancellable(["qcli", "-i", "master.mkv"], cancel_event=cancel)
    popen.assert_not_called()
    assert result.cancelled
    assert result.raw_exit_code is None


def test_attachment_command_inventory_and_upstream_descriptions(tmp_path: Path) -> None:
    attachments = capture_log_attachments(
        tmp_path / "input.log", tmp_path / "options.log"
    )
    command = build_mkvpropedit_attachment_command(
        "mkvpropedit", tmp_path / "master.partial.mkv", attachments
    )
    assert command.count("--add-attachment") == 2
    assert command[0] == "mkvpropedit"
    assert build_mkvmerge_inventory_command("mkvmerge", "master.mkv")[-1] == "master.mkv"

    payload = {
        "attachments": [
            {
                "id": index,
                "file_name": spec.file_name,
                "content_type": spec.resolved_mime_type,
                "description": spec.description,
                "size": 20,
            }
            for index, spec in enumerate(attachments)
        ]
    }
    inventory = parse_mkvmerge_inventory(json.dumps(payload))
    assert validate_attachment_inventory(inventory, attachments).valid
    missing = validate_attachment_inventory(
        (AttachmentInventoryItem(0, "other.log", "text/plain"),),
        (AttachmentSpec(Path("input.log"), "Input", "text/plain"),),
    )
    assert not missing.valid
