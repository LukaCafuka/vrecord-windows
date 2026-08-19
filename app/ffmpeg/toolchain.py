"""Discover optional post-capture tools without installing or mutating anything."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Iterable

from app.ffmpeg.qctools_graph import jpeg_writer_available


_ENCODER_FLAGS_RE = re.compile(r"^[VAS][A-Z.]{5,6}$")


def parse_ffmpeg_encoders(text: str) -> frozenset[str]:
    names: set[str] = set()
    for line in text.splitlines():
        parts = line.strip().split()
        if len(parts) >= 2 and _ENCODER_FLAGS_RE.fullmatch(parts[0]):
            names.add(parts[1])
    return frozenset(names)


def parse_ffmpeg_muxers(text: str) -> frozenset[str]:
    names: set[str] = set()
    for line in text.splitlines():
        parts = line.strip().split()
        if len(parts) < 2:
            continue
        flags = parts[0]
        if not set(flags) <= {"D", "E", "."} or "E" not in flags:
            continue
        if parts[1] == "=":
            continue
        names.update(name for name in parts[1].split(",") if name)
    return frozenset(names)


def parse_ffmpeg_filters(text: str) -> frozenset[str]:
    """Parse both FFmpeg 7 three-flag and FFmpeg 8 two-flag filter listings."""
    names: set[str] = set()
    for line in text.splitlines():
        parts = line.strip().split()
        if len(parts) < 3:
            continue
        flags, name = parts[0], parts[1]
        if name == "=" or not re.fullmatch(r"[TSC.]{2,3}", flags):
            continue
        if re.fullmatch(r"[A-Za-z0-9_]+", name):
            names.add(name)
    return frozenset(names)


@dataclass(frozen=True)
class ProcessingFFmpegCapabilities:
    path: str
    encoders: frozenset[str]
    muxers: frozenset[str]
    filters: frozenset[str]
    errors: tuple[str, ...] = ()

    @property
    def supports_access_mp4(self) -> bool:
        return (
            not self.errors
            and "libx264" in self.encoders
            and "aac" in self.encoders
            and "mp4" in self.muxers
            and {"bwdif", "format"}.issubset(self.filters)
        )


@dataclass(frozen=True)
class ToolchainPaths:
    qcli: str | None
    mkvpropedit: str | None
    mkvmerge: str | None
    processing_ffmpeg: str | None
    processing_ffprobe: str | None
    processing_capabilities: ProcessingFFmpegCapabilities | None = None
    qctools_graph_jpeg: bool = True

    @property
    def has_qctools(self) -> bool:
        return self.qcli is not None and self.qctools_graph_jpeg

    @property
    def has_matroska_tools(self) -> bool:
        return self.mkvpropedit is not None and self.mkvmerge is not None

    @property
    def has_access_encoder(self) -> bool:
        return bool(
            self.processing_capabilities
            and self.processing_capabilities.supports_access_mp4
            and self.processing_ffprobe
        )


def _run_listing(path: str, option: str) -> tuple[str, str | None]:
    try:
        proc = subprocess.run(
            [path, "-hide_banner", option],
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return "", f"{option}: {exc}"
    output = (proc.stdout or "") + (proc.stderr or "")
    if proc.returncode != 0:
        return output, f"{option}: exited with code {proc.returncode}"
    return output, None


@lru_cache(maxsize=16)
def probe_processing_ffmpeg(path: str) -> ProcessingFFmpegCapabilities:
    encoder_text, encoder_error = _run_listing(path, "-encoders")
    muxer_text, muxer_error = _run_listing(path, "-muxers")
    filter_text, filter_error = _run_listing(path, "-filters")
    return ProcessingFFmpegCapabilities(
        path=path,
        encoders=parse_ffmpeg_encoders(encoder_text),
        muxers=parse_ffmpeg_muxers(muxer_text),
        filters=parse_ffmpeg_filters(filter_text),
        errors=tuple(
            error
            for error in (encoder_error, muxer_error, filter_error)
            if error is not None
        ),
    )


def _resolve_executable(candidate: str | Path | None) -> str | None:
    if candidate is None:
        return None
    text = str(candidate).strip()
    if not text:
        return None
    path = Path(text)
    if path.is_file():
        return str(path.resolve())
    found = shutil.which(text)
    return str(Path(found).resolve()) if found else None


def _first_executable(candidates: Iterable[str | Path | None]) -> str | None:
    seen: set[str] = set()
    for candidate in candidates:
        resolved = _resolve_executable(candidate)
        if resolved is None:
            continue
        key = resolved.casefold()
        if key not in seen:
            return resolved
        seen.add(key)
    return None


def _program_files_candidates(*relative_paths: str) -> tuple[Path, ...]:
    roots = tuple(
        Path(value)
        for value in (
            os.environ.get("ProgramFiles"),
            os.environ.get("ProgramFiles(x86)"),
        )
        if value
    )
    return tuple(root / relative for root in roots for relative in relative_paths)


def resolve_qcli_path(configured: str | None = None) -> str | None:
    return _first_executable(
        (
            configured,
            "qcli",
            "qcli.exe",
            *_program_files_candidates(
                r"QCTools\qcli.exe",
                r"QCTools\bin\qcli.exe",
            ),
        )
    )


def resolve_mkvpropedit_path(configured: str | None = None) -> str | None:
    return _first_executable(
        (
            configured,
            "mkvpropedit",
            "mkvpropedit.exe",
            *_program_files_candidates(r"MKVToolNix\mkvpropedit.exe"),
        )
    )


def resolve_mkvmerge_path(configured: str | None = None) -> str | None:
    return _first_executable(
        (
            configured,
            "mkvmerge",
            "mkvmerge.exe",
            *_program_files_candidates(r"MKVToolNix\mkvmerge.exe"),
        )
    )


def _processing_ffmpeg_candidates(
    capture_ffmpeg_path: str | None,
    configured: str | None,
) -> tuple[str | Path | None, ...]:
    siblings: list[Path] = []
    resolved_capture = _resolve_executable(capture_ffmpeg_path)
    if resolved_capture:
        directory = Path(resolved_capture).parent
        siblings.extend((directory / "ffmpeg.exe", directory / "ffmpeg"))
    home = Path.home()
    return (
        configured,
        *siblings,
        "ffmpeg",
        "ffmpeg.exe",
        Path(r"C:\ProgramData\chocolatey\bin\ffmpeg.exe"),
        home / "scoop" / "apps" / "ffmpeg" / "current" / "bin" / "ffmpeg.exe",
    )


def resolve_libx264_ffmpeg_path(
    capture_ffmpeg_path: str | None = None,
    configured: str | None = None,
) -> str | None:
    seen: set[str] = set()
    for candidate in _processing_ffmpeg_candidates(
        capture_ffmpeg_path, configured
    ):
        resolved = _resolve_executable(candidate)
        if resolved is None or resolved.casefold() in seen:
            continue
        seen.add(resolved.casefold())
        if probe_processing_ffmpeg(resolved).supports_access_mp4:
            return resolved
    return None


def resolve_processing_ffprobe_path(ffmpeg_path: str | None) -> str | None:
    resolved = _resolve_executable(ffmpeg_path)
    candidates: list[str | Path | None] = []
    if resolved:
        directory = Path(resolved).parent
        candidates.extend((directory / "ffprobe.exe", directory / "ffprobe"))
    candidates.extend(("ffprobe", "ffprobe.exe"))
    return _first_executable(candidates)


def discover_toolchain(
    *,
    capture_ffmpeg_path: str | None = None,
    processing_ffmpeg_path: str | None = None,
    qcli_path: str | None = None,
    mkvpropedit_path: str | None = None,
    mkvmerge_path: str | None = None,
) -> ToolchainPaths:
    processing = resolve_libx264_ffmpeg_path(
        capture_ffmpeg_path, processing_ffmpeg_path
    )
    capabilities = probe_processing_ffmpeg(processing) if processing else None
    return ToolchainPaths(
        qcli=resolve_qcli_path(qcli_path),
        mkvpropedit=resolve_mkvpropedit_path(mkvpropedit_path),
        mkvmerge=resolve_mkvmerge_path(mkvmerge_path),
        processing_ffmpeg=processing,
        processing_ffprobe=resolve_processing_ffprobe_path(processing),
        processing_capabilities=capabilities,
        qctools_graph_jpeg=jpeg_writer_available(),
    )


def clear_toolchain_cache() -> None:
    probe_processing_ffmpeg.cache_clear()
