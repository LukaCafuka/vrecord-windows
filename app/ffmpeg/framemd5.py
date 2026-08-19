"""Parse FFmpeg FrameMD5 sidecars and locate timestamp discontinuities."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path


_MD5_RE = re.compile(r"^[0-9a-fA-F]{32}$")


@dataclass(frozen=True)
class FrameMD5Entry:
    stream_index: int
    dts: int | None
    pts: int | None
    duration: int | None
    size: int
    checksum: str
    line_number: int


@dataclass(frozen=True)
class FrameMD5Discontinuity:
    stream_index: int
    previous_pts: int
    expected_pts: int
    actual_pts: int
    line_number: int


@dataclass(frozen=True)
class FrameMD5Report:
    entries: tuple[FrameMD5Entry, ...]
    metadata: tuple[tuple[str, str], ...] = ()

    @property
    def discontinuities(self) -> tuple[FrameMD5Discontinuity, ...]:
        return find_pts_discontinuities(self.entries)


def _parse_optional_int(value: str, *, line_number: int, field: str) -> int | None:
    if value.upper() == "N/A":
        return None
    try:
        return int(value)
    except ValueError as exc:
        raise ValueError(
            f"FrameMD5 line {line_number}: invalid {field} value {value!r}"
        ) from exc


def parse_framemd5(text: str) -> FrameMD5Report:
    entries: list[FrameMD5Entry] = []
    metadata: list[tuple[str, str]] = []
    for line_number, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#"):
            key, separator, value = line[1:].partition(":")
            if separator:
                metadata.append((key.strip(), value.strip()))
            continue

        parts = [part.strip() for part in line.split(",")]
        if len(parts) != 6:
            raise ValueError(
                f"FrameMD5 line {line_number}: expected 6 comma-separated fields"
            )
        stream = _parse_optional_int(
            parts[0], line_number=line_number, field="stream index"
        )
        if stream is None:
            raise ValueError(f"FrameMD5 line {line_number}: stream index cannot be N/A")
        size = _parse_optional_int(parts[4], line_number=line_number, field="size")
        if size is None or size < 0:
            raise ValueError(f"FrameMD5 line {line_number}: size must be non-negative")
        checksum = parts[5].lower()
        if not _MD5_RE.fullmatch(checksum):
            raise ValueError(f"FrameMD5 line {line_number}: invalid MD5 checksum")
        entries.append(
            FrameMD5Entry(
                stream_index=stream,
                dts=_parse_optional_int(
                    parts[1], line_number=line_number, field="DTS"
                ),
                pts=_parse_optional_int(
                    parts[2], line_number=line_number, field="PTS"
                ),
                duration=_parse_optional_int(
                    parts[3], line_number=line_number, field="duration"
                ),
                size=size,
                checksum=checksum,
                line_number=line_number,
            )
        )
    return FrameMD5Report(tuple(entries), tuple(metadata))


def parse_framemd5_file(path: Path) -> FrameMD5Report:
    return parse_framemd5(Path(path).read_text(encoding="utf-8", errors="replace"))


def find_pts_discontinuities(
    entries: tuple[FrameMD5Entry, ...] | list[FrameMD5Entry],
) -> tuple[FrameMD5Discontinuity, ...]:
    previous: dict[int, FrameMD5Entry] = {}
    discontinuities: list[FrameMD5Discontinuity] = []
    for entry in entries:
        prior = previous.get(entry.stream_index)
        if (
            prior is not None
            and prior.pts is not None
            and entry.pts is not None
            and prior.duration is not None
        ):
            expected = prior.pts + prior.duration
            if entry.pts != expected:
                discontinuities.append(
                    FrameMD5Discontinuity(
                        stream_index=entry.stream_index,
                        previous_pts=prior.pts,
                        expected_pts=expected,
                        actual_pts=entry.pts,
                        line_number=entry.line_number,
                    )
                )
        previous[entry.stream_index] = entry
    return tuple(discontinuities)

