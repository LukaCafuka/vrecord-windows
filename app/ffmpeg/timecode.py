"""Parse captured frame timecodes and create archival sidecars.

FFmpeg's ``metadata=mode=print`` filter emits one frame header followed by
the frame metadata as ``key=value`` lines.  The helpers in this module keep
that representation available as the vrecord-compatible
``*_frame_timecodes.txt`` sidecar and can also turn the captured values into
a FADGI-style WebVTT metadata track.
"""

from __future__ import annotations

import os
import re
import tempfile
from dataclasses import dataclass
from datetime import date, datetime
from fractions import Fraction
from pathlib import Path
from typing import Iterable, Sequence


FRAME_TIMECODE_SUFFIX = "_frame_timecodes.txt"
TIMECODE_VTT_SUFFIX = ".timecode.vtt"

_MISSING_TIMESTAMP_TOKENS = {"N/A", "NOPTS"}
_FRAME_HEADER_RE = re.compile(
    r"^frame:\s*(?P<frame>\d+)\s+"
    r"pts:\s*(?P<pts>N/A|NOPTS|-?\d+)\s+"
    r"pts_time:\s*(?P<pts_time>N/A|NOPTS|"
    r"-?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)\s*$",
    re.IGNORECASE,
)
_LOG_PREFIX_RE = re.compile(r"^\[[^\]\r\n]+\]\s*")
_TIMECODE_RE = re.compile(
    r"^(?P<hours>\d{2}):(?P<minutes>[0-5]\d):(?P<seconds>[0-5]\d)"
    r"(?P<separator>[:;])(?P<frames>\d{2})$"
)


@dataclass(frozen=True)
class TimecodeValue:
    """One source-labelled SMPTE timecode value carried by a frame."""

    source: str
    value: str

    @property
    def drop_frame(self) -> bool:
        return len(self.value) >= 3 and self.value[-3] == ";"


@dataclass(frozen=True)
class TimecodeEntry:
    """Metadata-print information for one captured video frame."""

    frame: int
    pts: int | None
    pts_time: Fraction | None
    timecode: str | None
    metadata: tuple[tuple[str, str], ...] = ()
    line_number: int = 0
    pts_time_text: str | None = None
    timecode_key: str | None = None

    @property
    def frame_index(self) -> int:
        """Alias used by callers that describe FFmpeg's frame as an index."""

        return self.frame

    @property
    def frame_number(self) -> int:
        return self.frame

    @property
    def drop_frame(self) -> bool:
        return bool(self.timecode and self.timecode[-3:-2] == ";")

    @property
    def timecodes(self) -> tuple[TimecodeValue, ...]:
        values = _metadata_timecodes(self.metadata)
        if (
            self.timecode
            and is_smpte_timecode(self.timecode)
            and not any(item.value == self.timecode for item in values)
        ):
            source = self.timecode_key or "timecode"
            return (TimecodeValue(source, self.timecode), *values)
        return values


@dataclass(frozen=True)
class TimecodeParseIssue:
    line_number: int
    text: str
    reason: str


@dataclass(frozen=True)
class TimecodeReport:
    entries: tuple[TimecodeEntry, ...]
    issues: tuple[TimecodeParseIssue, ...] = ()

    @property
    def timecode_entries(self) -> tuple[TimecodeEntry, ...]:
        return tuple(entry for entry in self.entries if entry.timecodes)

    @property
    def has_timecode(self) -> bool:
        return bool(self.timecode_entries)

    @property
    def malformed_lines(self) -> tuple[int, ...]:
        return tuple(issue.line_number for issue in self.issues)


@dataclass(frozen=True)
class TimecodeDiscontinuity:
    previous_frame: int
    frame: int
    previous_timecode: str
    timecode: str
    expected_frame_delta: int
    actual_timecode_delta: int


def _timecode_frame_number(value: str, frame_rate: Fraction) -> tuple[int, int]:
    match = _TIMECODE_RE.fullmatch(value.strip())
    if match is None:
        raise ValueError(f"Invalid SMPTE timecode: {value}")
    nominal = int(round(float(frame_rate)))
    hours = int(match.group("hours"))
    minutes = int(match.group("minutes"))
    seconds = int(match.group("seconds"))
    frames = int(match.group("frames"))
    if frames >= nominal:
        raise ValueError(f"Timecode frame number is outside {nominal} fps: {value}")
    total = ((hours * 60 + minutes) * 60 + seconds) * nominal + frames
    if match.group("separator") == ";":
        if nominal not in (30, 60):
            raise ValueError("Drop-frame timecode requires a 29.97/59.94 rate")
        dropped_per_minute = 2 if nominal == 30 else 4
        total_minutes = hours * 60 + minutes
        total -= dropped_per_minute * (total_minutes - total_minutes // 10)
    day_frames = nominal * 60 * 60 * 24
    if match.group("separator") == ";":
        dropped_per_minute = 2 if nominal == 30 else 4
        day_frames -= dropped_per_minute * (24 * 60 - (24 * 60) // 10)
    return total, day_frames


def find_timecode_discontinuities(
    entries: Iterable[TimecodeEntry],
    *,
    frame_rate: Fraction | str | int | float,
) -> tuple[TimecodeDiscontinuity, ...]:
    """Compare tape-code progression with captured frame-index progression."""

    rate = _coerce_rate(frame_rate)
    useful = [entry for entry in entries if entry.timecode]
    discontinuities: list[TimecodeDiscontinuity] = []
    for previous, current in zip(useful, useful[1:]):
        assert previous.timecode is not None and current.timecode is not None
        try:
            previous_number, day_frames = _timecode_frame_number(
                previous.timecode, rate
            )
            current_number, _ = _timecode_frame_number(current.timecode, rate)
        except ValueError:
            continue
        expected = current.frame - previous.frame
        actual = (current_number - previous_number) % day_frames
        if actual != expected:
            discontinuities.append(
                TimecodeDiscontinuity(
                    previous_frame=previous.frame,
                    frame=current.frame,
                    previous_timecode=previous.timecode,
                    timecode=current.timecode,
                    expected_frame_delta=expected,
                    actual_timecode_delta=actual,
                )
            )
    return tuple(discontinuities)


def is_smpte_timecode(value: str) -> bool:
    """Return whether *value* is a supported, syntactically valid SMPTE label."""

    return _TIMECODE_RE.fullmatch(value.strip()) is not None


def _strip_filter_prefix(line: str) -> str:
    # Direct-to-file metadata output has no prefix.  Accepting the normal
    # ``[Parsed_metadata_0 @ ...]`` prefix also makes pasted stderr parseable.
    return _LOG_PREFIX_RE.sub("", line, count=1)


def _metadata_timecodes(
    metadata: Sequence[tuple[str, str]],
) -> tuple[TimecodeValue, ...]:
    candidates: list[TimecodeValue] = []
    fallback: list[TimecodeValue] = []
    for key, raw_value in metadata:
        value = raw_value.strip()
        if not is_smpte_timecode(value):
            continue
        item = TimecodeValue(key, value)
        if "timecode" in key.casefold():
            candidates.append(item)
        else:
            fallback.append(item)
    # The standard DeckLink dictionary key is exactly ``timecode``.  The
    # fallback retains compatibility with logs whose producer labelled the
    # source (for example ATC_LTC) without including that word in the key.
    return tuple(candidates or fallback)


def parse_ffmpeg_timecode_log(text: str) -> TimecodeReport:
    """Parse FFmpeg ``metadata=mode=print`` output.

    Unknown or truncated lines are reported instead of making the otherwise
    recoverable frame records unusable.  Invalid timecode values remain in
    ``metadata`` but are not exposed as a frame timecode or a WebVTT cue.
    """

    entries: list[TimecodeEntry] = []
    issues: list[TimecodeParseIssue] = []
    current: tuple[int, int | None, Fraction | None, str | None, int] | None = None
    current_metadata: list[tuple[str, str]] = []

    def finish_current() -> None:
        nonlocal current, current_metadata
        if current is None:
            return
        frame, pts, pts_time, pts_time_text, line_number = current
        metadata = tuple(current_metadata)
        values = _metadata_timecodes(metadata)
        primary = values[0] if values else None
        entries.append(
            TimecodeEntry(
                frame=frame,
                pts=pts,
                pts_time=pts_time,
                timecode=primary.value if primary else None,
                metadata=metadata,
                line_number=line_number,
                pts_time_text=pts_time_text,
                timecode_key=primary.source if primary else None,
            )
        )
        current = None
        current_metadata = []

    for line_number, raw_line in enumerate(text.splitlines(), start=1):
        line = _strip_filter_prefix(raw_line.strip())
        if not line:
            continue
        header = _FRAME_HEADER_RE.fullmatch(line)
        if header:
            finish_current()
            pts_token = header.group("pts")
            pts_time_token = header.group("pts_time")
            pts = (
                None
                if pts_token.upper() in _MISSING_TIMESTAMP_TOKENS
                else int(pts_token)
            )
            pts_time = (
                None
                if pts_time_token.upper() in _MISSING_TIMESTAMP_TOKENS
                else Fraction(pts_time_token)
            )
            current = (
                int(header.group("frame")),
                pts,
                pts_time,
                None if pts_time is None else pts_time_token,
                line_number,
            )
            continue

        if line.casefold().startswith("frame:"):
            finish_current()
            issues.append(
                TimecodeParseIssue(line_number, raw_line, "malformed frame header")
            )
            continue

        key, separator, value = line.partition("=")
        if separator and key.strip():
            if current is None:
                issues.append(
                    TimecodeParseIssue(
                        line_number, raw_line, "metadata appears before a frame header"
                    )
                )
            else:
                current_metadata.append((key.strip(), value.strip()))
            continue

        issues.append(TimecodeParseIssue(line_number, raw_line, "unrecognized line"))

    finish_current()
    return TimecodeReport(tuple(entries), tuple(issues))


def parse_ffmpeg_timecode_log_file(path: Path) -> TimecodeReport:
    return parse_ffmpeg_timecode_log(
        Path(path).read_text(encoding="utf-8", errors="replace")
    )


def _ffmpeg_pts_time(value: Fraction) -> str:
    # av_ts2timestr uses six significant decimal digits.  Retaining a parsed
    # token is preferable; this is the compatible representation for entries
    # originating in the COM capture path.
    return format(float(value), ".6g")


def _safe_log_field(value: str, *, field: str) -> str:
    if "\n" in value or "\r" in value or "\x00" in value:
        raise ValueError(f"{field} must be a single non-NUL line")
    return value


def format_ffmpeg_timecode_log(entries: Iterable[TimecodeEntry]) -> str:
    """Return canonical FFmpeg metadata-print text for *entries*."""

    lines: list[str] = []
    for entry in entries:
        if entry.frame < 0:
            raise ValueError("frame must be non-negative")
        metadata = list(entry.metadata)
        if entry.timecode is not None and not is_smpte_timecode(entry.timecode):
            raise ValueError(f"invalid SMPTE timecode {entry.timecode!r}")
        if entry.timecode and not any(
            value == entry.timecode and is_smpte_timecode(value)
            for _key, value in metadata
        ):
            metadata.insert(0, (entry.timecode_key or "timecode", entry.timecode))
        # FFmpeg only emits a frame header when there is metadata to print.
        if not metadata:
            continue
        pts = "NOPTS" if entry.pts is None else str(entry.pts)
        if entry.pts_time is None:
            pts_time = "NOPTS"
        else:
            pts_time = entry.pts_time_text or _ffmpeg_pts_time(entry.pts_time)
            try:
                parsed_pts_time = Fraction(pts_time)
            except (ValueError, ZeroDivisionError) as exc:
                raise ValueError("pts_time_text must be numeric") from exc
            if parsed_pts_time != entry.pts_time:
                raise ValueError("pts_time_text must represent pts_time exactly")
        lines.append(f"frame:{entry.frame:<4} pts:{pts:<7} pts_time:{pts_time}")
        for key, value in metadata:
            safe_key = _safe_log_field(str(key), field="metadata key")
            safe_value = _safe_log_field(str(value), field="metadata value")
            if not safe_key or "=" in safe_key:
                raise ValueError("metadata key must be non-empty and cannot contain '='")
            lines.append(f"{safe_key}={safe_value}")
    return "" if not lines else "\n".join(lines) + "\n"


def _atomic_write_text(path: Path, content: str) -> Path:
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="",
            prefix=f".{destination.name}.",
            suffix=".tmp",
            dir=destination.parent,
            delete=False,
        ) as temporary:
            temporary_name = temporary.name
            temporary.write(content)
            temporary.flush()
            os.fsync(temporary.fileno())
        os.replace(temporary_name, destination)
        temporary_name = None
    finally:
        if temporary_name is not None:
            try:
                Path(temporary_name).unlink()
            except FileNotFoundError:
                pass
    return destination


def write_timecode_log(path: Path, entries: Iterable[TimecodeEntry]) -> Path:
    """Atomically publish a canonical ``*_frame_timecodes.txt`` sidecar."""

    return _atomic_write_text(Path(path), format_ffmpeg_timecode_log(entries))


def _coerce_rate(value: Fraction | str | int | float) -> Fraction:
    if isinstance(value, Fraction):
        result = value
    else:
        result = Fraction(str(value))
    # MediaInfo commonly spells exact NTSC-derived rates as rounded decimals.
    rounded_ntsc = {
        Fraction(2997, 100): Fraction(30000, 1001),
        Fraction(2997, 1000): Fraction(30000, 1001),
        Fraction(5994, 100): Fraction(60000, 1001),
        Fraction(2398, 100): Fraction(24000, 1001),
        Fraction(2997, 125): Fraction(24000, 1001),  # 23.976
    }
    result = rounded_ntsc.get(result, result)
    if result <= 0:
        raise ValueError("frame_rate must be positive")
    return result


def _single_line(value: object, *, field: str, allow_empty: bool = False) -> str:
    result = str(value).strip()
    _safe_log_field(result, field=field)
    if "-->" in result:
        raise ValueError(f"{field} cannot contain a WebVTT cue arrow")
    if not result and not allow_empty:
        raise ValueError(f"{field} cannot be empty")
    return result


def _iso_creation_date(value: date | datetime | str | None) -> str:
    if value is None:
        value = datetime.now().astimezone().replace(microsecond=0)
    if isinstance(value, datetime):
        rendered = value.replace(microsecond=0).isoformat()
    elif isinstance(value, date):
        rendered = value.isoformat()
    else:
        rendered = str(value).strip()
    return _single_line(rendered, field="creation_date")


def _entry_start(
    entry: TimecodeEntry, *, frame_rate: Fraction, time_base: Fraction | None
) -> Fraction:
    if entry.pts_time is not None:
        start = entry.pts_time
    elif entry.pts is not None:
        start = entry.pts * (time_base if time_base is not None else 1 / frame_rate)
    else:
        start = Fraction(entry.frame, 1) / frame_rate
    if start < 0:
        raise ValueError("WebVTT cue timestamps cannot be negative")
    return start


def _rounded_milliseconds(value: Fraction) -> int:
    numerator = value.numerator * 1000
    whole, remainder = divmod(numerator, value.denominator)
    return whole + (1 if remainder * 2 >= value.denominator else 0)


def _vtt_timestamp(value: Fraction) -> str:
    milliseconds = _rounded_milliseconds(value)
    hours, remainder = divmod(milliseconds, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    seconds, millis = divmod(remainder, 1000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}.{millis:03d}"


def build_fadgi_timecode_vtt(
    entries: Iterable[TimecodeEntry],
    *,
    frame_rate: Fraction | str | int | float,
    media_identifier: str,
    originating_file: str | Path,
    technician: str = "",
    creation_date: date | datetime | str | None = None,
    video_input: str | None = None,
    audio_input: str | None = None,
    media_identifier_type: str | None = None,
    extra_header_lines: Sequence[str] = (),
    time_base: Fraction | str | int | float | None = None,
) -> str | None:
    """Build a FADGI-style timecode WebVTT, or ``None`` without timecode.

    Cue positions are calculated with :class:`fractions.Fraction`: explicit
    ``pts_time`` wins, followed by integer PTS with ``time_base``, then frame
    units at ``frame_rate``.  Captured SMPTE strings are used verbatim, which
    preserves the colon/semicolon distinction of non-drop/drop-frame labels.
    """

    rate = _coerce_rate(frame_rate)
    base = _coerce_rate(time_base) if time_base is not None else None
    useful = tuple(entry for entry in entries if entry.timecodes)
    if not useful:
        return None

    starts = [_entry_start(entry, frame_rate=rate, time_base=base) for entry in useful]
    if any(later < earlier for earlier, later in zip(starts, starts[1:])):
        raise ValueError("timecode entry PTS values must be monotonic")

    identifier = _single_line(media_identifier, field="media_identifier")
    if media_identifier_type:
        identifier += ", " + _single_line(
            media_identifier_type, field="media_identifier_type"
        )
    origin = _single_line(Path(originating_file).name, field="originating_file")
    creator = _single_line(technician.strip() or "ffmpeg", field="technician")

    lines = [
        "WEBVTT",
        "",
        "NOTE",
        "Type: timecode",
        f"Media Identifier: {identifier}",
        f"Originating File: {origin}",
        f"File Creator: {creator}",
        f"File Creation Date: {_iso_creation_date(creation_date)}",
    ]
    local_values: list[str] = []
    if video_input is not None:
        local_values.append(
            "[VIDEO_INPUT] " + _single_line(video_input, field="video_input")
        )
    if audio_input is not None:
        local_values.append(
            "[AUDIO_INPUT] " + _single_line(audio_input, field="audio_input")
        )
    if local_values:
        lines.append("Local Usage Element: " + "; ".join(local_values))
    for extra in extra_header_lines:
        lines.append(_single_line(extra, field="extra_header_line"))
    lines.append("")

    duration = 1 / rate
    for index, (entry, start) in enumerate(zip(useful, starts)):
        end = start + duration
        if index + 1 < len(starts) and start < starts[index + 1] < end:
            end = starts[index + 1]
        # Rounding both sides from exact rational boundaries prevents drift.
        # Guarantee a non-zero cue even for unusually high frame rates.
        start_ms = _rounded_milliseconds(start)
        end_ms = max(start_ms + 1, _rounded_milliseconds(end))
        lines.append(
            f"{_vtt_timestamp(Fraction(start_ms, 1000))} --> "
            f"{_vtt_timestamp(Fraction(end_ms, 1000))}"
        )
        values = entry.timecodes
        if len(values) == 1:
            lines.append(values[0].value)
        else:
            lines.extend(
                f"{_single_line(item.source, field='timecode source')}: {item.value}"
                for item in values
            )
        lines.append("")
    return "\n".join(lines)


def write_fadgi_timecode_vtt(
    path: Path,
    entries: Iterable[TimecodeEntry],
    **options: object,
) -> bool:
    """Atomically publish a WebVTT when timecode exists.

    Returns ``False`` and leaves *path* untouched when there are no usable
    timecode values; a misleading header-only VTT is never created.
    """

    content = build_fadgi_timecode_vtt(entries, **options)  # type: ignore[arg-type]
    if content is None:
        return False
    _atomic_write_text(Path(path), content)
    return True
