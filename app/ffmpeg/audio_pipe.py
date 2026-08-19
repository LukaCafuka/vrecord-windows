"""Windows named pipe writer for FFmpeg audio input."""

from __future__ import annotations

import logging
import threading
from queue import Empty, Queue

logger = logging.getLogger(__name__)


class AudioPipeWriter:
    """Create an outbound named pipe and write PCM from a queue."""

    def __init__(self, pipe_name: str) -> None:
        # \\.\pipe\name
        self.pipe_path = rf"\\.\pipe\{pipe_name}"
        self._queue: Queue[bytes | None] = Queue(maxsize=256)
        self._thread: threading.Thread | None = None
        self._handle = None
        self._stop = threading.Event()
        self._kernel32 = None

    def start(self) -> None:
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True, name="audio-pipe")
        self._thread.start()

    def write(self, data: bytes) -> None:
        if self._stop.is_set():
            return
        try:
            self._queue.put_nowait(data)
        except Exception:
            # Drop audio if encoder is behind
            pass

    def stop(self, timeout: float = 2.0) -> None:
        self._stop.set()
        try:
            self._queue.put_nowait(None)
        except Exception:
            pass
        # Closing the handle unblocks a stuck WriteFile/ConnectNamedPipe.
        self._force_close_handle()
        if self._thread:
            self._thread.join(timeout=timeout)
            self._thread = None

    def _force_close_handle(self) -> None:
        handle = self._handle
        self._handle = None
        if not handle:
            return
        try:
            import ctypes

            kernel32 = ctypes.windll.kernel32
            kernel32.CancelIoEx(handle, None)
            kernel32.CloseHandle(handle)
        except Exception as exc:
            logger.debug("audio pipe force close: %s", exc)

    def _run(self) -> None:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.windll.kernel32
        PIPE_ACCESS_OUTBOUND = 0x00000002
        PIPE_TYPE_BYTE = 0x00000000
        PIPE_WAIT = 0x00000000
        PIPE_UNLIMITED_INSTANCES = 255
        INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

        handle = kernel32.CreateNamedPipeW(
            self.pipe_path,
            PIPE_ACCESS_OUTBOUND,
            PIPE_TYPE_BYTE | PIPE_WAIT,
            PIPE_UNLIMITED_INSTANCES,
            1024 * 1024,
            1024 * 1024,
            0,
            None,
        )
        if handle == INVALID_HANDLE_VALUE or handle is None or handle == -1:
            err = kernel32.GetLastError()
            logger.error("CreateNamedPipeW failed: %s", err)
            return

        self._handle = handle
        # Wait for FFmpeg to connect
        if not kernel32.ConnectNamedPipe(handle, None):
            err = kernel32.GetLastError()
            # ERROR_PIPE_CONNECTED = 535
            if err != 535:
                logger.error("ConnectNamedPipe failed: %s", err)
                self._force_close_handle()
                return

        while not self._stop.is_set():
            try:
                item = self._queue.get(timeout=0.2)
            except Empty:
                continue
            if item is None:
                break
            written = wintypes.DWORD(0)
            ok = kernel32.WriteFile(handle, item, len(item), ctypes.byref(written), None)
            if not ok:
                logger.debug("Audio pipe WriteFile ended")
                break

        try:
            if self._handle:
                kernel32.FlushFileBuffers(handle)
                kernel32.DisconnectNamedPipe(handle)
        except Exception:
            pass
        self._force_close_handle()
