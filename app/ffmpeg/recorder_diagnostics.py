"""Bounded FFmpeg diagnostics collected while a direct recording runs."""

from __future__ import annotations

import re
import threading
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import TypeAlias

Generation: TypeAlias = str | int | None


class BoundedTextTail:
    """Keep only the newest ``max_chars`` while accepting arbitrary chunks."""

    def __init__(self, max_chars: int = 64 * 1024) -> None:
        if max_chars <= 0:
            raise ValueError("max_chars must be positive")
        self.max_chars = max_chars
        self._chunks: deque[str] = deque()
        self._length = 0
        self._lock = threading.Lock()

    def append(self, text: str) -> None:
        if not text:
            return
        if len(text) >= self.max_chars:
            text = text[-self.max_chars :]
            with self._lock:
                self._chunks.clear()
                self._chunks.append(text)
                self._length = len(text)
            return
        with self._lock:
            self._chunks.append(text)
            self._length += len(text)
            while self._length > self.max_chars and self._chunks:
                excess = self._length - self.max_chars
                first = self._chunks[0]
                if len(first) <= excess:
                    self._chunks.popleft()
                    self._length -= len(first)
                else:
                    self._chunks[0] = first[excess:]
                    self._length -= excess

    def getvalue(self) -> str:
        with self._lock:
            return "".join(self._chunks)


@dataclass(frozen=True)
class FFmpegDiagnostics:
    """Latest progress plus cumulative DeckLink integrity events."""

    frame_count: int = 0
    fps: float | None = None
    speed: float | None = None
    duplicated_frames: int = 0
    dropped_output_frames: int = 0
    signal_loss_events: int = 0
    signal_return_events: int = 0
    decklink_frames_dropped: int = 0
    buffer_overruns: int = 0
    signal_present: bool | None = None


@dataclass(frozen=True)
class RecorderDiagnosticsEvent:
    recorder_id: int
    generation: Generation
    diagnostics: FFmpegDiagnostics


@dataclass(frozen=True)
class RecorderTerminalInfo:
    """One-shot terminal result for a recorder instance."""

    recorder_id: int
    generation: Generation
    raw_exit_code: int
    signed_exit_code: int
    stop_reason: str
    log_path: Path | None
    diagnostics: FFmpegDiagnostics
    stderr_tail: str
    player_raw_exit_code: int | None = None
    player_signed_exit_code: int | None = None
    player_stderr_tail: str = ""
    failed: bool = False
    failure_reason: str | None = None


_FRAME_RE = re.compile(r"\bframe=\s*(\d+)", re.IGNORECASE)
_FPS_RE = re.compile(r"\bfps=\s*([0-9]+(?:\.[0-9]+)?)", re.IGNORECASE)
_SPEED_RE = re.compile(r"\bspeed=\s*([0-9]+(?:\.[0-9]+)?)x", re.IGNORECASE)
_DUP_RE = re.compile(r"\bdup=\s*(\d+)", re.IGNORECASE)
_DROP_RE = re.compile(r"\bdrop=\s*(\d+)", re.IGNORECASE)
_DECKLINK_DROP_RE = re.compile(r"\bFrames dropped\s*:?[ ]*(\d+)", re.IGNORECASE)
_RECORD_SEPARATOR_RE = re.compile(r"\r\n|\r|\n")


class FFmpegDiagnosticsParser:
    """Incrementally parse stderr records separated by CR, LF, or CRLF."""

    def __init__(self, *, max_pending_chars: int = 16 * 1024) -> None:
        self._pending = ""
        self._max_pending_chars = max_pending_chars
        self._lock = threading.Lock()
        self._diagnostics = FFmpegDiagnostics()

    def feed(self, text: str) -> bool:
        """Consume text and return whether any diagnostic value changed."""

        if not text:
            return False
        changed = False
        with self._lock:
            self._pending += text
            start = 0
            for match in _RECORD_SEPARATOR_RE.finditer(self._pending):
                changed = self._parse_record(self._pending[start : match.start()]) or changed
                start = match.end()
            self._pending = self._pending[start:]
            if len(self._pending) > self._max_pending_chars:
                changed = self._parse_record(self._pending) or changed
                self._pending = ""
        return changed

    def finish(self) -> bool:
        with self._lock:
            if not self._pending:
                return False
            pending = self._pending
            self._pending = ""
            return self._parse_record(pending)

    def snapshot(self) -> FFmpegDiagnostics:
        with self._lock:
            return self._diagnostics

    def _parse_record(self, record: str) -> bool:
        if not record:
            return False
        old = self._diagnostics
        values = {
            "frame_count": old.frame_count,
            "fps": old.fps,
            "speed": old.speed,
            "duplicated_frames": old.duplicated_frames,
            "dropped_output_frames": old.dropped_output_frames,
            "signal_loss_events": old.signal_loss_events,
            "signal_return_events": old.signal_return_events,
            "decklink_frames_dropped": old.decklink_frames_dropped,
            "buffer_overruns": old.buffer_overruns,
            "signal_present": old.signal_present,
        }

        match = _FRAME_RE.search(record)
        if match:
            values["frame_count"] = max(old.frame_count, int(match.group(1)))
        match = _FPS_RE.search(record)
        if match:
            values["fps"] = float(match.group(1))
        match = _SPEED_RE.search(record)
        if match:
            values["speed"] = float(match.group(1))
        match = _DUP_RE.search(record)
        if match:
            values["duplicated_frames"] = max(
                old.duplicated_frames, int(match.group(1))
            )
        match = _DROP_RE.search(record)
        if match:
            values["dropped_output_frames"] = max(
                old.dropped_output_frames, int(match.group(1))
            )

        lowered = record.lower()
        if "no input signal" in lowered:
            values["signal_loss_events"] = old.signal_loss_events + 1
            values["signal_present"] = False
        if "input returned" in lowered:
            values["signal_return_events"] = old.signal_return_events + 1
            values["signal_present"] = True
        match = _DECKLINK_DROP_RE.search(record)
        if match:
            values["decklink_frames_dropped"] = max(
                old.decklink_frames_dropped, int(match.group(1))
            )
        if "buffer overrun" in lowered:
            values["buffer_overruns"] = old.buffer_overruns + 1

        new = FFmpegDiagnostics(**values)
        if new == old:
            return False
        self._diagnostics = new
        return True
