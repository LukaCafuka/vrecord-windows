"""Non-blocking COM DeckLink timecode sidecar spool."""

from __future__ import annotations

import threading
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from queue import Empty, Full, Queue

from app.decklink.input_device import CapturedFrame
from app.ffmpeg.timecode import TimecodeEntry, format_ffmpeg_timecode_log


@dataclass(frozen=True)
class TimecodeSpoolResult:
    entries: tuple[TimecodeEntry, ...]
    dropped_entries: int = 0
    error: str = ""

    @property
    def has_timecode(self) -> bool:
        return bool(self.entries)


class AsyncTimecodeSpool:
    """Write normalized frame records without blocking DeckLink callbacks."""

    def __init__(self, partial_path: Path, *, queue_size: int = 4096) -> None:
        self.partial_path = Path(partial_path)
        self._queue: Queue[TimecodeEntry | None] = Queue(maxsize=queue_size)
        self._thread: threading.Thread | None = None
        self._entries: list[TimecodeEntry] = []
        self._error = ""
        self._closed = False
        self.dropped_entries = 0

    def start(self) -> None:
        if self._thread is not None:
            raise RuntimeError("Timecode spool already started")
        self.partial_path.parent.mkdir(parents=True, exist_ok=True)
        self._thread = threading.Thread(
            target=self._run,
            name="timecode-spool",
            daemon=True,
        )
        self._thread.start()

    def write_frame(self, frame: CapturedFrame, frame_index: int) -> bool:
        if self._closed or not frame.has_video or not frame.has_timecode:
            return False
        scale = max(1, int(frame.time_scale))
        pts_time = Fraction(int(frame.stream_time), scale)
        duration = Fraction(int(frame.stream_duration), scale)
        metadata: list[tuple[str, str]] = [
            (frame.timecode_source or "timecode", frame.timecode),
        ]
        if frame.timecode_user_bits:
            metadata.append(("timecode_user_bits", frame.timecode_user_bits))
        if duration > 0:
            metadata.append(("frame_duration", str(duration)))
        entry = TimecodeEntry(
            frame=max(0, int(frame_index)),
            pts=int(frame.stream_time),
            pts_time=pts_time,
            timecode=frame.timecode,
            metadata=tuple(metadata),
            timecode_key=frame.timecode_source or "timecode",
        )
        try:
            self._queue.put_nowait(entry)
            return True
        except Full:
            self.dropped_entries += 1
            return False

    def stop(self, timeout: float = 3.0) -> TimecodeSpoolResult:
        if self._closed:
            return TimecodeSpoolResult(
                tuple(self._entries), self.dropped_entries, self._error
            )
        self._closed = True
        try:
            self._queue.put(None, timeout=0.5)
        except Full:
            self.dropped_entries += self._queue.qsize()
            while True:
                try:
                    self._queue.get_nowait()
                except Empty:
                    break
            try:
                self._queue.put_nowait(None)
            except Full:
                pass
        if self._thread is not None:
            self._thread.join(timeout=timeout)
        return TimecodeSpoolResult(
            tuple(self._entries), self.dropped_entries, self._error
        )

    def _run(self) -> None:
        try:
            with self.partial_path.open(
                "x", encoding="utf-8", errors="strict", newline="\n"
            ) as stream:
                while True:
                    item = self._queue.get()
                    if item is None:
                        break
                    stream.write(format_ffmpeg_timecode_log((item,)))
                    self._entries.append(item)
                stream.flush()
        except Exception as exc:  # noqa: BLE001 - reported during finalization
            self._error = str(exc)

