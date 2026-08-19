"""Asynchronous, size-unlimited raw PCM spool for COM fallback capture."""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from pathlib import Path
from queue import Full, Queue

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PCMSpoolResult:
    sample_frames: int
    bytes_written: int
    dropped_packets: int
    dropped_sample_frames: int
    error: str = ""


class AsyncPCMSpool:
    """Write DeckLink PCM off the capture callback without a RIFF size limit."""

    def __init__(
        self,
        path: Path,
        *,
        channels: int,
        sample_bytes: int,
        sample_rate: int = 48_000,
        queue_packets: int = 256,
    ) -> None:
        if channels <= 0 or sample_bytes not in (2, 4) or sample_rate <= 0:
            raise ValueError("Invalid raw PCM spool format")
        self.path = path
        self.channels = channels
        self.sample_bytes = sample_bytes
        self.sample_rate = sample_rate
        self.sample_format = "s16le" if sample_bytes == 2 else "s32le"
        self._queue: Queue[bytes | None] = Queue(maxsize=queue_packets)
        self._thread: threading.Thread | None = None
        self._file = None
        self._lock = threading.Lock()
        self._sample_frames = 0
        self._bytes_written = 0
        self._dropped_packets = 0
        self._dropped_sample_frames = 0
        self._error = ""
        self._started = False
        self._stopped = False

    @property
    def frame_bytes(self) -> int:
        return self.channels * self.sample_bytes

    @property
    def dropped_packets(self) -> int:
        with self._lock:
            return self._dropped_packets

    @property
    def dropped_sample_frames(self) -> int:
        with self._lock:
            return self._dropped_sample_frames

    def start(self) -> None:
        if self._started:
            raise RuntimeError("PCM spool already started")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # Exclusive creation is part of the capture's no-overwrite guarantee.
        self._file = self.path.open("xb")
        self._started = True
        self._thread = threading.Thread(
            target=self._write_loop,
            name="decklink-pcm-spool",
            daemon=True,
        )
        self._thread.start()

    def write(self, data: bytes) -> bool:
        if not data or not self._started or self._stopped:
            return False
        size = len(data) - (len(data) % self.frame_bytes)
        if size <= 0:
            return False
        packet = bytes(data[:size])
        try:
            self._queue.put_nowait(packet)
            return True
        except Full:
            with self._lock:
                self._dropped_packets += 1
                self._dropped_sample_frames += size // self.frame_bytes
            return False

    def _write_loop(self) -> None:
        while True:
            packet = self._queue.get()
            if packet is None:
                break
            try:
                assert self._file is not None
                self._file.write(packet)
                with self._lock:
                    self._bytes_written += len(packet)
                    self._sample_frames += len(packet) // self.frame_bytes
            except Exception as exc:  # noqa: BLE001 - preserve capture for diagnosis
                logger.exception("PCM spool write failed")
                with self._lock:
                    self._error = str(exc)
                # Continue draining so the DeckLink callback never blocks forever.

    def stop(self) -> PCMSpoolResult:
        if self._stopped:
            return self.result()
        self._stopped = True
        if self._started and self._thread:
            # Finalization runs on the control worker, so it is safe to wait for
            # space and drain all audio already accepted from the callback.
            self._queue.put(None)
            self._thread.join()
            self._thread = None
        if self._file is not None:
            try:
                self._file.flush()
                self._file.close()
            except Exception as exc:  # noqa: BLE001
                with self._lock:
                    if not self._error:
                        self._error = str(exc)
            self._file = None
        return self.result()

    def result(self) -> PCMSpoolResult:
        with self._lock:
            return PCMSpoolResult(
                sample_frames=self._sample_frames,
                bytes_written=self._bytes_written,
                dropped_packets=self._dropped_packets,
                dropped_sample_frames=self._dropped_sample_frames,
                error=self._error,
            )
