"""Non-blocking NUT stream fan-out for external capture monitors.

The archival FFmpeg process owns capture and encoding.  Its NUT monitoring
output is drained by one reader and copied into independent, byte-bounded
queues for ffplay and qcli.  A slow auxiliary consumer is terminated instead
of ever applying back-pressure to the archival process.
"""

from __future__ import annotations

import codecs
import logging
import subprocess
import threading
from collections import deque
from dataclasses import dataclass
from typing import BinaryIO, Callable, Iterable

from app.ffmpeg.process_utils import normalize_windows_returncode
from app.ffmpeg.recorder_diagnostics import BoundedTextTail

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class StreamConsumerSpec:
    """A process that consumes a copy of the live NUT stream on stdin."""

    name: str
    cmd: tuple[str, ...]
    queue_limit_bytes: int = 64 * 1024 * 1024
    clean_exit_stops_capture: bool = False

    def __post_init__(self) -> None:
        if not self.name.strip():
            raise ValueError("Stream consumer name cannot be blank")
        if not self.cmd:
            raise ValueError(f"Stream consumer {self.name!r} has no command")
        if self.queue_limit_bytes <= 0:
            raise ValueError("Stream consumer queue limit must be positive")


@dataclass(frozen=True)
class StreamConsumerResult:
    name: str
    command: tuple[str, ...]
    started: bool
    raw_exit_code: int | None = None
    signed_exit_code: int | None = None
    stderr_tail: str = ""
    queue_overrun: bool = False
    dropped_bytes: int = 0
    source_ended: bool = False
    start_error: str = ""

    @property
    def succeeded(self) -> bool:
        return (
            self.started
            and self.signed_exit_code == 0
            and not self.queue_overrun
            and not self.start_error
        )

    @property
    def ended_early(self) -> bool:
        return self.started and not self.source_ended


ConsumerResultCallback = Callable[[StreamConsumerResult], None]
LogCallback = Callable[[str], None]


class _ByteQueue:
    def __init__(self, limit: int) -> None:
        self.limit = limit
        self._items: deque[bytes] = deque()
        self._size = 0
        self._closed = False
        self._condition = threading.Condition()

    def put(self, data: bytes) -> bool:
        with self._condition:
            if self._closed:
                return False
            if self._size + len(data) > self.limit:
                return False
            self._items.append(data)
            self._size += len(data)
            self._condition.notify()
            return True

    def get(self) -> bytes | None:
        with self._condition:
            while not self._items and not self._closed:
                self._condition.wait(timeout=0.25)
            if self._items:
                value = self._items.popleft()
                self._size -= len(value)
                return value
            return None

    def close(self, *, discard: bool = False) -> int:
        with self._condition:
            dropped = self._size if discard else 0
            if discard:
                self._items.clear()
                self._size = 0
            self._closed = True
            self._condition.notify_all()
            return dropped


class _Consumer:
    def __init__(
        self,
        spec: StreamConsumerSpec,
        *,
        log: LogCallback,
        on_result: ConsumerResultCallback | None,
        source_ended: threading.Event,
        popen_factory: Callable[..., subprocess.Popen[bytes]],
    ) -> None:
        self.spec = spec
        self.queue = _ByteQueue(spec.queue_limit_bytes)
        self.log = log
        self.on_result = on_result
        self.source_ended = source_ended
        self.popen_factory = popen_factory
        self.process: subprocess.Popen[bytes] | None = None
        self.writer: threading.Thread | None = None
        self.stderr_reader: threading.Thread | None = None
        self.process_waiter: threading.Thread | None = None
        self.reaper: threading.Thread | None = None
        self.tail = BoundedTextTail(64 * 1024)
        self.overrun = False
        self.dropped_bytes = 0
        self._lock = threading.Lock()
        self._terminate_lock = threading.Lock()
        self._termination_started = False
        self._result: StreamConsumerResult | None = None

    @property
    def result(self) -> StreamConsumerResult | None:
        with self._lock:
            return self._result

    @property
    def active(self) -> bool:
        with self._lock:
            process = self.process
            return self._result is None and process is not None and process.poll() is None

    def start(self) -> None:
        self.log(
            f"[{self.spec.name}] Command:\n{' '.join(self.spec.cmd)}\n\n"
        )
        try:
            process = self.popen_factory(
                list(self.spec.cmd),
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                bufsize=0,
            )
        except Exception as exc:  # noqa: BLE001 - auxiliary start boundary
            result = StreamConsumerResult(
                name=self.spec.name,
                command=self.spec.cmd,
                started=False,
                start_error=str(exc),
                source_ended=self.source_ended.is_set(),
            )
            self._publish(result)
            return
        self.process = process
        self.stderr_reader = threading.Thread(
            target=self._drain_stderr,
            name=f"{self.spec.name}-stderr",
            daemon=True,
        )
        self.writer = threading.Thread(
            target=self._write_stdin,
            name=f"{self.spec.name}-stdin",
            daemon=True,
        )
        self.process_waiter = threading.Thread(
            target=self._watch_process,
            name=f"{self.spec.name}-wait",
            daemon=True,
        )
        self.stderr_reader.start()
        self.writer.start()
        self.process_waiter.start()

    def enqueue(self, data: bytes) -> bool:
        if not self.active:
            return False
        if self.queue.put(data):
            return True
        self.overrun = True
        self.dropped_bytes += len(data) + self.queue.close(discard=True)
        self.log(
            f"[{self.spec.name}] monitor queue exceeded "
            f"{self.spec.queue_limit_bytes} bytes; terminating consumer\n"
        )
        self.terminate()
        return False

    def close_input(self) -> None:
        self.queue.close()

    def terminate(self) -> None:
        process = self.process
        self.queue.close(discard=True)
        if process is None or process.poll() is not None:
            return
        with self._terminate_lock:
            if self._termination_started:
                return
            self._termination_started = True
            try:
                process.terminate()
            except OSError:
                pass
            self.reaper = threading.Thread(
                target=self._reap_terminated_process,
                name=f"{self.spec.name}-reaper",
                daemon=True,
            )
            self.reaper.start()

    def _reap_terminated_process(self) -> None:
        process = self.process
        if process is None:
            return
        try:
            process.wait(timeout=2)
            return
        except subprocess.TimeoutExpired:
            pass
        except Exception:
            if process.poll() is not None:
                return
        try:
            process.kill()
        except OSError:
            pass
        try:
            process.wait(timeout=2)
        except Exception:
            self.log(
                f"[{self.spec.name}] consumer could not be reaped after kill\n"
            )

    def stop(self, timeout: float = 3.0) -> StreamConsumerResult | None:
        self.close_input()
        process = self.process
        if process is not None and process.poll() is None:
            try:
                process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                self.terminate()
            except Exception:
                self.terminate()
        reaper = self.reaper
        if reaper is not None and reaper is not threading.current_thread():
            reaper.join(timeout=max(2.0, timeout))
        raw = process.poll() if process is not None else None
        if process is not None and raw is None:
            try:
                process.kill()
            except OSError:
                pass
            try:
                raw = process.wait(timeout=2)
            except Exception:
                raw = process.poll()
        writer = self.writer
        if writer is not None and writer is not threading.current_thread():
            writer.join(timeout=timeout)
        waiter = self.process_waiter
        if waiter is not None and waiter is not threading.current_thread():
            waiter.join(timeout=timeout)
        stderr_reader = self.stderr_reader
        if stderr_reader is not None and stderr_reader is not threading.current_thread():
            stderr_reader.join(timeout=timeout)
        if self.result is None and process is not None and raw is not None:
            self._finish(raw)
        return self.result

    def _watch_process(self) -> None:
        """Publish an exit even when no later source write observes it.

        A user can close ffplay during a quiet interval.  Relying only on the
        stdin writer would leave it blocked on an empty queue until capture
        itself ended, at which point the clean close would be misclassified as
        natural EOF.  Watching the child independently records the exit while
        ``source_ended`` is still false and wakes the writer immediately.
        """

        process = self.process
        if process is None:
            return
        try:
            raw = process.wait()
        except Exception:
            raw = process.poll()
        if raw is None:
            self.terminate()
            return
        discarded = self.queue.close(discard=True)
        if discarded:
            self.dropped_bytes += discarded
        stderr_reader = self.stderr_reader
        if (
            stderr_reader is not None
            and stderr_reader is not threading.current_thread()
        ):
            stderr_reader.join(timeout=2)
        self._finish(raw)

    def _write_stdin(self) -> None:
        process = self.process
        if process is None:
            return
        stream = process.stdin
        try:
            while True:
                data = self.queue.get()
                if data is None:
                    break
                if stream is None:
                    break
                try:
                    stream.write(data)
                    stream.flush()
                except (BrokenPipeError, OSError, ValueError):
                    break
        finally:
            if stream is not None:
                try:
                    stream.close()
                except (OSError, ValueError):
                    pass
            try:
                raw = process.wait()
            except Exception:
                raw = process.poll()
            if raw is None:
                self.terminate()
            else:
                self._finish(raw)

    def _drain_stderr(self) -> None:
        process = self.process
        if process is None or process.stderr is None:
            return
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        prefix = f"[{self.spec.name}] "
        pending = ""
        try:
            while True:
                chunk = process.stderr.read(4096)
                if not chunk:
                    break
                text = decoder.decode(chunk)
                self.tail.append(text)
                pending += text
                records = pending.splitlines(keepends=True)
                pending = ""
                if records and not records[-1].endswith(("\r", "\n")):
                    pending = records.pop()
                for record in records:
                    self.log(prefix + record)
            final = decoder.decode(b"", final=True)
            self.tail.append(final)
            pending += final
            if pending:
                self.log(prefix + pending)
        except (OSError, ValueError):
            pass

    def _finish(self, raw: int | None) -> None:
        with self._lock:
            if self._result is not None:
                return
            result = StreamConsumerResult(
                name=self.spec.name,
                command=self.spec.cmd,
                started=True,
                raw_exit_code=raw,
                signed_exit_code=normalize_windows_returncode(raw),
                stderr_tail=self.tail.getvalue(),
                queue_overrun=self.overrun,
                dropped_bytes=self.dropped_bytes,
                source_ended=self.source_ended.is_set(),
            )
            self._result = result
        self.log(
            f"[{self.spec.name}] terminal raw_exit={result.raw_exit_code} "
            f"signed_exit={result.signed_exit_code} overrun={result.queue_overrun}\n"
        )
        if self.on_result is not None:
            try:
                self.on_result(result)
            except Exception:  # noqa: BLE001 - monitor callback cannot break draining
                logger.debug("NUT consumer result callback failed", exc_info=True)

    def _publish(self, result: StreamConsumerResult) -> None:
        with self._lock:
            if self._result is not None:
                return
            self._result = result
        self.log(f"[{self.spec.name}] start failure: {result.start_error}\n")
        if self.on_result is not None:
            try:
                self.on_result(result)
            except Exception:
                logger.debug("NUT consumer result callback failed", exc_info=True)


class NUTStreamFanout:
    """Drain one NUT stream into independent bounded subprocess queues."""

    def __init__(
        self,
        source: BinaryIO,
        consumers: Iterable[StreamConsumerSpec],
        *,
        log: LogCallback | None = None,
        on_result: ConsumerResultCallback | None = None,
        popen_factory: Callable[..., subprocess.Popen[bytes]] = subprocess.Popen,
    ) -> None:
        self.source = source
        self._source_ended = threading.Event()
        self._stop = threading.Event()
        self._log = log or (lambda _text: None)
        self._consumers = {
            spec.name: _Consumer(
                spec,
                log=self._log,
                on_result=on_result,
                source_ended=self._source_ended,
                popen_factory=popen_factory,
            )
            for spec in consumers
        }
        self._reader: threading.Thread | None = None

    @property
    def source_ended(self) -> bool:
        return self._source_ended.is_set()

    @property
    def results(self) -> tuple[StreamConsumerResult, ...]:
        return tuple(
            result
            for consumer in self._consumers.values()
            if (result := consumer.result) is not None
        )

    def start(self) -> None:
        for consumer in self._consumers.values():
            consumer.start()
        self._reader = threading.Thread(
            target=self._pump,
            name="nut-monitor-fanout",
            daemon=True,
        )
        self._reader.start()

    def stop_consumer(self, name: str) -> StreamConsumerResult | None:
        consumer = self._consumers.get(name)
        if consumer is None:
            return None
        return consumer.stop()

    def stop(self, timeout: float = 4.0) -> tuple[StreamConsumerResult, ...]:
        self._stop.set()
        try:
            self.source.close()
        except (OSError, ValueError):
            pass
        for consumer in self._consumers.values():
            consumer.stop(timeout=timeout)
        reader = self._reader
        if reader is not None and reader is not threading.current_thread():
            reader.join(timeout=timeout)
        return self.results

    def finish(self, timeout: float = 4.0) -> tuple[StreamConsumerResult, ...]:
        """Let an already-ended source drain before closing its consumers."""

        reader = self._reader
        if reader is not None and reader is not threading.current_thread():
            reader.join(timeout=timeout)
        if reader is not None and reader.is_alive():
            return self.stop(timeout=timeout)
        for consumer in self._consumers.values():
            consumer.stop(timeout=timeout)
        return self.results

    def _pump(self) -> None:
        try:
            while not self._stop.is_set():
                try:
                    chunk = self.source.read(1024 * 1024)
                except (OSError, ValueError):
                    break
                if not chunk:
                    break
                for consumer in self._consumers.values():
                    consumer.enqueue(chunk)
        finally:
            self._source_ended.set()
            for consumer in self._consumers.values():
                consumer.close_input()
