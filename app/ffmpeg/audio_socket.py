"""TCP audio feeder for FFmpeg (more reliable than Win32 named pipes)."""

from __future__ import annotations

import logging
import socket
import threading
from queue import Empty, Full, Queue

logger = logging.getLogger(__name__)


class AudioSocketWriter:
    """Listen on localhost TCP and stream PCM to the connected FFmpeg client."""

    def __init__(self, host: str = "127.0.0.1") -> None:
        self._host = host
        self._port = 0
        self._queue: Queue[bytes | None] = Queue(maxsize=256)
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._sock: socket.socket | None = None
        self._client: socket.socket | None = None
        self.dropped_packets = 0
        self.dropped_bytes = 0

    @property
    def url(self) -> str:
        return f"tcp://{self._host}:{self._port}"

    def start(self) -> str:
        self._stop.clear()
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind((self._host, 0))
        self._sock.listen(1)
        self._sock.settimeout(0.5)
        self._port = int(self._sock.getsockname()[1])
        self._thread = threading.Thread(target=self._run, daemon=True, name="audio-tcp")
        self._thread.start()
        return self.url

    def write(self, data: bytes) -> bool:
        if self._stop.is_set():
            return False
        try:
            self._queue.put_nowait(data)
            return True
        except Full:
            self.dropped_packets += 1
            self.dropped_bytes += len(data)
            return False

    def stop(self, timeout: float = 2.0) -> None:
        self._stop.set()
        try:
            self._queue.put_nowait(None)
        except Full:
            pass
        for s in (self._client, self._sock):
            if s is None:
                continue
            try:
                s.close()
            except OSError:
                pass
        self._client = None
        self._sock = None
        if self._thread:
            self._thread.join(timeout=timeout)
            self._thread = None

    def _run(self) -> None:
        assert self._sock is not None
        client = None
        while not self._stop.is_set() and client is None:
            try:
                client, _addr = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                return
        if client is None:
            return
        self._client = client
        client.settimeout(0.5)
        try:
            while not self._stop.is_set():
                try:
                    item = self._queue.get(timeout=0.2)
                except Empty:
                    continue
                if item is None:
                    break
                try:
                    client.sendall(item)
                except OSError:
                    break
        finally:
            try:
                client.close()
            except OSError:
                pass
            self._client = None
