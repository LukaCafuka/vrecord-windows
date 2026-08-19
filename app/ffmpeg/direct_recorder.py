"""Single-process FFmpeg recorder with optional ffplay tee preview."""

from __future__ import annotations

import codecs
import itertools
import logging
import re
import subprocess
import threading
from pathlib import Path
from typing import BinaryIO, Callable, Iterable, TextIO

from app.ffmpeg.nut_fanout import (
    NUTStreamFanout,
    StreamConsumerResult,
    StreamConsumerSpec,
)
from app.ffmpeg.process_utils import normalize_windows_returncode
from app.ffmpeg.recorder_diagnostics import (
    BoundedTextTail,
    FFmpegDiagnostics,
    FFmpegDiagnosticsParser,
    Generation,
    RecorderDiagnosticsEvent,
    RecorderTerminalInfo,
)

logger = logging.getLogger(__name__)

_RECORDER_IDS = itertools.count(1)
_RECORD_SEPARATOR_RE = re.compile(r"\r\n|\r|\n")
_REAL_ERROR_TOKENS = (
    "error opening",
    "invalid argument",
    "does not contain any stream",
    "conversion failed",
    "error while opening",
    "error initializing",
    "could not write header",
    "all tee outputs failed",
)
_PLAYER_PIPE_CONFLICT_TOKENS = tuple(
    token
    for token in _REAL_ERROR_TOKENS
    if token not in {"conversion failed", "all tee outputs failed"}
)
_PLAYER_PIPE_CONTEXT_TOKENS = (
    "pipe:1",
    "tee @",
    "/tee",
    "slave muxer",
    "av_interleaved_write_frame",
)
_PLAYER_PIPE_ALLOWED_ERROR_TOKENS = (
    "broken pipe",
    "slave muxer #1 failed",
    "conversion failed",
    "all tee outputs failed",
    "error muxing a packet",
    "task finished with error code: -32",
    "terminating thread with return code -32",
)


def _is_expected_player_pipe_abort(stderr_text: str) -> bool:
    """Recognize FFmpeg aborting only because ffplay cleanly closed pipe:1."""

    lowered = stderr_text.lower()
    if "broken pipe" not in lowered:
        return False
    if not any(token in lowered for token in _PLAYER_PIPE_CONTEXT_TOKENS):
        return False
    if any(token in lowered for token in _PLAYER_PIPE_CONFLICT_TOKENS):
        return False

    # Reject any other error-looking record.  FFmpeg commonly prints the
    # allowed records below after tee's preview slave receives EPIPE; an input,
    # filter, or encoder error must still make the recording fail.
    for line in _RECORD_SEPARATOR_RE.split(lowered):
        if not any(
            marker in line
            for marker in ("error", "failed", "invalid", "could not", "unable")
        ):
            continue
        if any(token in line for token in _PLAYER_PIPE_ALLOWED_ERROR_TOKENS):
            continue
        return False
    return True

FailedCallback = Callable[[str, str], None]
EndedCallback = Callable[[int], None]
TerminalCallback = Callable[[RecorderTerminalInfo], None]
DiagnosticsCallback = Callable[[RecorderDiagnosticsEvent], None]
ConsumerCallback = Callable[[StreamConsumerResult], None]


class _PrefixedLogBuffer:
    """Prefix every CR/LF-delimited record while preserving stream text."""

    def __init__(self, prefix: str, *, max_pending_chars: int = 16 * 1024) -> None:
        self.prefix = prefix
        self.max_pending_chars = max_pending_chars
        self.pending = ""

    def feed(self, text: str) -> list[str]:
        self.pending += text
        rendered: list[str] = []
        start = 0
        for match in _RECORD_SEPARATOR_RE.finditer(self.pending):
            rendered.append(
                self.prefix + self.pending[start : match.start()] + match.group(0)
            )
            start = match.end()
        self.pending = self.pending[start:]
        if len(self.pending) > self.max_pending_chars:
            rendered.append(self.prefix + self.pending)
            self.pending = ""
        return rendered

    def finish(self) -> str:
        if not self.pending:
            return ""
        rendered = self.prefix + self.pending
        self.pending = ""
        return rendered


class DirectFFmpegRecorder:
    """Run one FFmpeg capture/encode process and an optional ffplay process.

    Existing ``on_failed(reason, stderr_tail)`` and ``on_ended(exit_code)``
    callbacks remain supported.  New consumers should prefer ``on_terminal``;
    its immutable payload contains recorder identity, both raw and signed exit
    codes, stop reason, log path, and the final diagnostic snapshot.
    """

    def __init__(
        self,
        cmd: list[str],
        *,
        player_cmd: list[str] | None = None,
        log_path: Path | None = None,
        on_failed: FailedCallback | None = None,
        on_ended: EndedCallback | None = None,
        on_terminal: TerminalCallback | None = None,
        on_diagnostics: DiagnosticsCallback | None = None,
        stream_consumers: Iterable[StreamConsumerSpec] | None = None,
        on_consumer_result: ConsumerCallback | None = None,
        fanout_player: bool = False,
        generation: Generation = None,
        stderr_tail_chars: int = 64 * 1024,
    ) -> None:
        self.cmd = cmd
        self.player_cmd = player_cmd
        self.log_path = log_path
        self.recorder_id = next(_RECORDER_IDS)
        self.generation = generation
        self._on_failed = on_failed
        self._on_ended = on_ended
        self._on_terminal = on_terminal
        self._on_diagnostics = on_diagnostics
        self._stream_consumers = tuple(stream_consumers or ())
        self._on_consumer_result = on_consumer_result
        self._fanout_player = bool(fanout_player)

        self._proc: subprocess.Popen[bytes] | None = None
        self._player: subprocess.Popen[bytes] | None = None
        self._stderr_thread: threading.Thread | None = None
        self._player_stderr_thread: threading.Thread | None = None
        self._fanout: NUTStreamFanout | None = None
        self._consumer_results: dict[str, StreamConsumerResult] = {}
        self._log_file: TextIO | None = None
        self._log_owned = False

        self._state_lock = threading.RLock()
        self._stop_lock = threading.Lock()
        self._log_lock = threading.Lock()
        self._terminal_event = threading.Event()
        self._diagnostic_parser = FFmpegDiagnosticsParser()
        self._stderr_tail = BoundedTextTail(stderr_tail_chars)
        self._player_stderr_tail = BoundedTextTail(stderr_tail_chars)

        self.stderr_text = ""  # compatibility: now a bounded tail
        self._failed = False
        self._stopping = False
        self._started = False
        self._ended_notified = False
        self._failure_notified = False
        self._terminal_info: RecorderTerminalInfo | None = None
        self._requested_stop_reason: str | None = None
        self._player_returncode: int | None = None
        self._player_ended_before_ffmpeg = False
        self._error_scan_tail = ""
        self._saw_real_error = False
        self._forced_shutdown = ""

    @property
    def running(self) -> bool:
        with self._state_lock:
            proc = self._proc
            return proc is not None and proc.poll() is None and not self._failed

    @property
    def failed(self) -> bool:
        with self._state_lock:
            return self._failed

    @property
    def log_owned(self) -> bool:
        return self._log_owned

    @property
    def diagnostics(self) -> FFmpegDiagnostics:
        return self._diagnostic_parser.snapshot()

    @property
    def terminal_info(self) -> RecorderTerminalInfo | None:
        with self._state_lock:
            return self._terminal_info

    @property
    def consumer_results(self) -> tuple[StreamConsumerResult, ...]:
        """Final results received from ffplay/qcli fan-out consumers."""

        with self._state_lock:
            return tuple(self._consumer_results.values())

    def wait(self, timeout: float | None = None) -> RecorderTerminalInfo | None:
        """Wait for a terminal result without consuming it."""

        if not self._terminal_event.wait(timeout):
            return None
        return self.terminal_info

    def start(self) -> None:
        with self._state_lock:
            if self._started:
                raise RuntimeError("Recorder instances cannot be started more than once")
            self._started = True

        try:
            self._open_log()
        except Exception as exc:
            reason = f"Could not create recorder log: {exc}"
            self._finalize_terminal(
                None,
                -1,
                stop_reason_override="log_start_failure",
                failure_reason_override=reason,
                notify_legacy=False,
            )
            raise
        logger.info("Starting FFmpeg record: %s", " ".join(self.cmd))
        use_fanout = bool(self._stream_consumers) or (
            self._fanout_player and bool(self.player_cmd)
        )
        use_player = bool(self.player_cmd)
        use_stdout = use_player or use_fanout
        try:
            proc = subprocess.Popen(
                self.cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE if use_stdout else subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                bufsize=0,
            )
        except Exception as exc:
            reason = f"Could not start FFmpeg: {exc}"
            self._write_log(f"[recorder] {reason}\n")
            self._finalize_terminal(
                None,
                -1,
                stop_reason_override="ffmpeg_start_failure",
                failure_reason_override=reason,
                notify_legacy=False,
            )
            raise

        with self._state_lock:
            self._proc = proc

        if use_fanout:
            assert proc.stdout is not None
            consumers = list(self._stream_consumers)
            if use_player:
                assert self.player_cmd is not None
                consumers.insert(
                    0,
                    StreamConsumerSpec(
                        name="ffplay",
                        cmd=tuple(self.player_cmd),
                        clean_exit_stops_capture=True,
                    ),
                )
            fanout = NUTStreamFanout(
                proc.stdout,
                consumers,
                log=self._write_log,
                on_result=self._on_stream_consumer_result,
            )
            self._fanout = fanout
            fanout.start()
        elif use_player:
            assert self.player_cmd is not None and proc.stdout is not None
            logger.info("Starting preview player: %s", " ".join(self.player_cmd))
            try:
                player = subprocess.Popen(
                    self.player_cmd,
                    stdin=proc.stdout,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    bufsize=0,
                )
            except Exception as exc:
                reason = f"Could not start preview player: {exc}"
                self._write_log(f"[recorder] {reason}\n")
                self._rollback_after_player_start_failure(proc, reason)
                raise
            with self._state_lock:
                self._player = player
            # The player owns the read end.  Closing our duplicate also ensures
            # that a player exit produces a broken pipe in FFmpeg's tee output.
            proc.stdout.close()
            self._player_stderr_thread = threading.Thread(
                target=self._drain_player_stderr,
                args=(player,),
                daemon=True,
                name=f"ffplay-stderr-{self.recorder_id}",
            )
            self._player_stderr_thread.start()

        self._stderr_thread = threading.Thread(
            target=self._drain_ffmpeg_stderr,
            args=(proc,),
            daemon=True,
            name=f"ffmpeg-stderr-{self.recorder_id}",
        )
        self._stderr_thread.start()

    def stop(self, timeout: float = 8.0, *, reason: str = "user_stop") -> int:
        """Request a graceful stop and return the normalized signed exit code.

        Calls are serialized and idempotent.  A second call returns the same
        terminal code without touching already-closed process handles.
        """

        with self._stop_lock:
            terminal = self.terminal_info
            if terminal is not None:
                return terminal.signed_exit_code

            with self._state_lock:
                self._stopping = True
                if self._requested_stop_reason is None:
                    self._requested_stop_reason = reason
                proc = self._proc

            if proc is None:
                self._stop_player(graceful=False)
                return 0

            self._request_ffmpeg_quit(proc)
            raw_returncode = self._wait_or_kill(proc, timeout)
            if self._fanout is not None:
                self._finish_fanout()
            else:
                self._stop_player(graceful=True)

            stderr_thread = self._stderr_thread
            if stderr_thread and stderr_thread is not threading.current_thread():
                stderr_thread.join(timeout=3)

            if self.terminal_info is None:
                self._finish_diagnostics()
                self._finalize_terminal(proc, raw_returncode)

            terminal = self.terminal_info
            if terminal is not None:
                return terminal.signed_exit_code
            return normalize_windows_returncode(raw_returncode) or 0

    def _open_log(self) -> None:
        if not self.log_path:
            return
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self._log_file = open(
            self.log_path,
            "x",
            encoding="utf-8",
            errors="replace",
            newline="",
        )
        self._log_owned = True
        self._write_log("Command:\n" + " ".join(self.cmd) + "\n\n")
        if self.player_cmd:
            self._write_log("Player:\n" + " ".join(self.player_cmd) + "\n\n")
        for consumer in self._stream_consumers:
            self._write_log(
                f"Monitor consumer ({consumer.name}):\n"
                + " ".join(consumer.cmd)
                + "\n\n"
            )

    def _write_log(self, text: str) -> None:
        if not text:
            return
        with self._log_lock:
            log_file = self._log_file
            if log_file is None:
                return
            try:
                log_file.write(text)
                log_file.flush()
            except (OSError, ValueError):
                pass

    def _close_log(self) -> None:
        with self._log_lock:
            log_file = self._log_file
            self._log_file = None
            if log_file is None:
                return
            try:
                log_file.close()
            except OSError:
                pass

    def _feed_ffmpeg_text(self, text: str) -> None:
        if not text:
            return
        self._write_log(text)
        self._stderr_tail.append(text)
        self.stderr_text = self._stderr_tail.getvalue()
        error_probe = (self._error_scan_tail + text).lower()
        if any(token in error_probe for token in _REAL_ERROR_TOKENS):
            self._saw_real_error = True
        overlap = max(len(token) for token in _REAL_ERROR_TOKENS) - 1
        self._error_scan_tail = error_probe[-overlap:]
        if self._diagnostic_parser.feed(text):
            self._emit_diagnostics()

    def _finish_diagnostics(self) -> None:
        if self._diagnostic_parser.finish():
            self._emit_diagnostics()

    def _emit_diagnostics(self) -> None:
        callback = self._on_diagnostics
        if callback is None:
            return
        event = RecorderDiagnosticsEvent(
            recorder_id=self.recorder_id,
            generation=self.generation,
            diagnostics=self.diagnostics,
        )
        try:
            callback(event)
        except Exception as exc:  # noqa: BLE001 - callbacks must not kill capture
            logger.debug("Recorder diagnostics callback failed: %s", exc)

    def _drain_ffmpeg_stderr(self, proc: subprocess.Popen[bytes]) -> None:
        stream = proc.stderr
        try:
            if stream is not None:
                self._consume_ffmpeg_stream(stream)
        finally:
            self._finish_diagnostics()
            try:
                raw_returncode = proc.wait()
            except Exception:
                raw_returncode = proc.poll()
            if raw_returncode is None:
                raw_returncode = -1
            if self._fanout is not None:
                self._finish_fanout()
            else:
                self._stop_player(graceful=True)
            self._finalize_terminal(proc, raw_returncode)

    def _consume_ffmpeg_stream(self, stream: BinaryIO) -> None:
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        while True:
            try:
                chunk = stream.read(4096)
            except (OSError, ValueError):
                break
            if not chunk:
                break
            self._feed_ffmpeg_text(decoder.decode(chunk))
        self._feed_ffmpeg_text(decoder.decode(b"", final=True))

    def _drain_player_stderr(self, player: subprocess.Popen[bytes]) -> None:
        stream = player.stderr
        prefixer = _PrefixedLogBuffer("[ffplay] ")
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        try:
            if stream is not None:
                while True:
                    try:
                        chunk = stream.read(4096)
                    except (OSError, ValueError):
                        break
                    if not chunk:
                        break
                    text = decoder.decode(chunk)
                    self._player_stderr_tail.append(text)
                    for rendered in prefixer.feed(text):
                        self._write_log(rendered)
                final_text = decoder.decode(b"", final=True)
                self._player_stderr_tail.append(final_text)
                for rendered in prefixer.feed(final_text):
                    self._write_log(rendered)
                self._write_log(prefixer.finish())
        finally:
            try:
                returncode = player.wait()
            except Exception:
                returncode = player.poll()
            with self._state_lock:
                self._player_returncode = returncode
                proc = self._proc
                if (
                    proc is not None
                    and proc.poll() is None
                    and not self._stopping
                ):
                    self._player_ended_before_ffmpeg = True

    def _on_stream_consumer_result(self, result: StreamConsumerResult) -> None:
        """Record one auxiliary result without allowing it to abort FFmpeg."""

        with self._state_lock:
            self._consumer_results[result.name] = result
            proc = self._proc
            if result.name == "ffplay":
                self._player_returncode = result.raw_exit_code
                self._player_stderr_tail.append(result.stderr_tail)
                if (
                    result.ended_early
                    and result.signed_exit_code == 0
                    and proc is not None
                    and proc.poll() is None
                    and not self._stopping
                ):
                    self._player_ended_before_ffmpeg = True
        callback = self._on_consumer_result
        if callback is not None:
            try:
                callback(result)
            except Exception:  # noqa: BLE001 - monitor callback cannot kill capture
                logger.debug("Recorder consumer callback failed", exc_info=True)

    def _rollback_after_player_start_failure(
        self, proc: subprocess.Popen[bytes], reason: str
    ) -> None:
        self._close_stream(proc.stdout)
        self._request_ffmpeg_quit(proc)
        raw_returncode = self._wait_or_kill(proc, 2.0)
        if proc.stderr is not None:
            self._consume_ffmpeg_stream(proc.stderr)
        self._finish_diagnostics()
        self._finalize_terminal(
            proc,
            raw_returncode,
            stop_reason_override="player_start_failure",
            failure_reason_override=reason,
            notify_legacy=False,
        )

    @staticmethod
    def _request_ffmpeg_quit(proc: subprocess.Popen[bytes]) -> None:
        try:
            if proc.stdin and proc.poll() is None:
                proc.stdin.write(b"q")
                proc.stdin.flush()
                proc.stdin.close()
        except (OSError, ValueError):
            pass

    def _wait_or_kill(self, proc: subprocess.Popen[bytes], timeout: float) -> int:
        try:
            return proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            self._forced_shutdown = "terminate"
        except Exception:
            self._forced_shutdown = "terminate"
            if proc.poll() is not None:
                return int(proc.poll())
        try:
            proc.terminate()
        except OSError:
            pass
        try:
            return proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            self._forced_shutdown = "kill"
        except Exception:
            self._forced_shutdown = "kill"
            if proc.poll() is not None:
                return int(proc.poll())
        try:
            proc.kill()
        except OSError:
            pass
        try:
            return proc.wait(timeout=3)
        except Exception:
            self._forced_shutdown = "kill_unreaped"
            polled = proc.poll()
            return int(polled) if polled is not None else -1

    def _stop_player(self, *, graceful: bool) -> int | None:
        fanout = self._fanout
        if fanout is not None:
            result = fanout.stop_consumer("ffplay")
            if result is not None:
                with self._state_lock:
                    self._player_returncode = result.raw_exit_code
                return result.raw_exit_code
        with self._state_lock:
            player = self._player
            self._player = None
        if player is None:
            return self._player_returncode

        returncode = player.poll()
        if returncode is None and graceful:
            try:
                returncode = player.wait(timeout=2)
            except subprocess.TimeoutExpired:
                returncode = None
        if returncode is None:
            try:
                player.terminate()
            except OSError:
                pass
            try:
                returncode = player.wait(timeout=3)
            except subprocess.TimeoutExpired:
                try:
                    player.kill()
                except OSError:
                    pass
                try:
                    returncode = player.wait(timeout=2)
                except Exception:
                    returncode = player.poll()

        player_thread = self._player_stderr_thread
        if player_thread and player_thread is not threading.current_thread():
            player_thread.join(timeout=2)
        with self._state_lock:
            if self._player_returncode is None:
                self._player_returncode = returncode
        self._close_stream(player.stderr)
        return returncode

    def _stop_fanout(self) -> None:
        fanout = self._fanout
        self._fanout = None
        if fanout is None:
            return
        try:
            fanout.stop()
        except Exception:
            logger.debug("NUT fan-out teardown failed", exc_info=True)

    def _finish_fanout(self) -> None:
        fanout = self._fanout
        self._fanout = None
        if fanout is None:
            return
        try:
            fanout.finish()
        except Exception:
            logger.debug("NUT fan-out finalization failed", exc_info=True)

    def _finalize_terminal(
        self,
        proc: subprocess.Popen[bytes] | None,
        raw_returncode: int,
        *,
        stop_reason_override: str | None = None,
        failure_reason_override: str | None = None,
        notify_legacy: bool = True,
    ) -> RecorderTerminalInfo:
        signed_returncode = normalize_windows_returncode(raw_returncode)
        if signed_returncode is None:
            signed_returncode = -1

        with self._state_lock:
            existing = self._terminal_info
            if existing is not None:
                return existing

            stderr_tail = self._stderr_tail.getvalue()
            player_tail = self._player_stderr_tail.getvalue()
            player_raw = self._player_returncode
            player_signed = normalize_windows_returncode(player_raw)
            stopped = self._requested_stop_reason is not None
            real_error = self._saw_real_error
            expected_player_pipe_abort = (
                not stopped
                and signed_returncode != 0
                and bool(self.player_cmd)
                and player_signed == 0
                and _is_expected_player_pipe_abort(stderr_tail)
            )

            if stop_reason_override:
                stop_reason = stop_reason_override
            elif stopped:
                stop_reason = self._requested_stop_reason or "user_stop"
            elif self._player_ended_before_ffmpeg or expected_player_pipe_abort:
                stop_reason = "player_exit"
            elif signed_returncode == 0:
                stop_reason = "completed"
            else:
                stop_reason = "ffmpeg_failure"

            if failure_reason_override:
                failed = True
                failure_reason = failure_reason_override
            elif (
                stopped
                and signed_returncode == 0
                and not real_error
                and not self._forced_shutdown
            ):
                failed = False
                failure_reason = None
            elif stopped:
                failed = True
                forced = (
                    f" after forced {self._forced_shutdown}"
                    if self._forced_shutdown
                    else ""
                )
                failure_reason = (
                    f"FFmpeg exited with code {signed_returncode}{forced}"
                )
            elif signed_returncode == 0:
                failed = False
                failure_reason = None
            elif expected_player_pipe_abort:
                failed = False
                failure_reason = None
            elif (
                self._player_ended_before_ffmpeg
                and player_signed in (None, 0)
                and not real_error
            ):
                failed = False
                failure_reason = None
            else:
                failed = True
                failure_reason = f"FFmpeg exited with code {signed_returncode}"

            info = RecorderTerminalInfo(
                recorder_id=self.recorder_id,
                generation=self.generation,
                raw_exit_code=raw_returncode,
                signed_exit_code=signed_returncode,
                stop_reason=stop_reason,
                log_path=self.log_path,
                diagnostics=self.diagnostics,
                stderr_tail=stderr_tail,
                player_raw_exit_code=player_raw,
                player_signed_exit_code=player_signed,
                player_stderr_tail=player_tail,
                failed=failed,
                failure_reason=failure_reason,
            )
            self._terminal_info = info
            self._failed = failed
            if self._proc is proc:
                self._proc = None

            failed_callback = None
            if failed and notify_legacy and not self._failure_notified:
                self._failure_notified = True
                failed_callback = self._on_failed

            ended_callback = None
            if notify_legacy and not stopped and not self._ended_notified:
                self._ended_notified = True
                ended_callback = self._on_ended
            terminal_callback = self._on_terminal

        self._write_log(
            "\n[recorder] terminal "
            f"reason={info.stop_reason} raw_exit={info.raw_exit_code} "
            f"signed_exit={info.signed_exit_code}\n"
            "[recorder] diagnostics "
            f"frame={info.diagnostics.frame_count} "
            f"fps={info.diagnostics.fps} speed={info.diagnostics.speed} "
            f"dup={info.diagnostics.duplicated_frames} "
            f"drop={info.diagnostics.dropped_output_frames} "
            f"decklink_frames_dropped={info.diagnostics.decklink_frames_dropped} "
            f"signal_loss_events={info.diagnostics.signal_loss_events} "
            f"signal_return_events={info.diagnostics.signal_return_events} "
            f"buffer_overruns={info.diagnostics.buffer_overruns}\n"
        )
        self._close_process_streams(proc)
        self._close_log()
        self._terminal_event.set()

        if failed_callback is not None:
            try:
                failed_callback(info.failure_reason or "FFmpeg failed", info.stderr_tail)
            except Exception as exc:  # noqa: BLE001
                logger.debug("Recorder failure callback failed: %s", exc)
        if terminal_callback is not None:
            try:
                terminal_callback(info)
            except Exception as exc:  # noqa: BLE001
                logger.debug("Recorder terminal callback failed: %s", exc)
        if ended_callback is not None:
            try:
                ended_callback(info.signed_exit_code)
            except Exception as exc:  # noqa: BLE001
                logger.debug("Recorder ended callback failed: %s", exc)
        return info

    @classmethod
    def _close_process_streams(cls, proc: subprocess.Popen[bytes] | None) -> None:
        if proc is None:
            return
        cls._close_stream(proc.stdin)
        cls._close_stream(proc.stdout)
        cls._close_stream(proc.stderr)

    @staticmethod
    def _close_stream(stream: object | None) -> None:
        if stream is None:
            return
        try:
            close = getattr(stream, "close")
            close()
        except (AttributeError, OSError, ValueError):
            pass
