"""Spawn FFmpeg and feed raw DeckLink video/audio."""

from __future__ import annotations

import logging
import subprocess
import threading
from collections import deque
from pathlib import Path
from queue import Empty, Full, Queue
from typing import Callable

from app.ffmpeg.command_builder import EncodePlan, build_ffmpeg_input_args

logger = logging.getLogger(__name__)


class FFmpegEncoder:
    def __init__(
        self,
        *,
        ffmpeg_path: str,
        plan: EncodePlan,
        audio_pipe_path: str | None,
        log_path: Path | None = None,
        audio_channels_in: int = 8,
        audio_sample_fmt: str = "s32le",
        apply_audio_filter: bool = True,
        on_failed: Callable[[str, str], None] | None = None,
        on_ended: Callable[[int], None] | None = None,
    ) -> None:
        self.ffmpeg_path = ffmpeg_path
        self.plan = plan
        self.audio_pipe_path = audio_pipe_path
        self.audio_channels_in = audio_channels_in
        self.audio_sample_fmt = audio_sample_fmt
        self.apply_audio_filter = apply_audio_filter
        self.log_path = log_path
        self._on_failed = on_failed
        self._on_ended = on_ended
        self._proc: subprocess.Popen[bytes] | None = None
        self._stderr_thread: threading.Thread | None = None
        self._writer_thread: threading.Thread | None = None
        self._log_file = None
        self._log_owned = False
        self._stderr_tail: deque[str] = deque(maxlen=256)
        self._failed = False
        self._fail_logged = False
        self._finished_ok = False
        self._ended_notified = False
        self._ended_lock = threading.Lock()
        self.dropped_video_frames = 0
        # Never block the DeckLink callback on stdin writes.
        self._video_q: Queue[bytes | None] = Queue(maxsize=8)
        self._stop_writer = threading.Event()

    @property
    def running(self) -> bool:
        return (
            self._proc is not None
            and self._proc.poll() is None
            and not self._failed
            and not self._finished_ok
        )

    @property
    def failed(self) -> bool:
        return self._failed

    @property
    def log_owned(self) -> bool:
        return self._log_owned

    @property
    def stderr_text(self) -> str:
        return "".join(self._stderr_tail)

    def start(self) -> None:
        self.plan.output_path.parent.mkdir(parents=True, exist_ok=True)
        if self.log_path:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            self._log_file = open(self.log_path, "x", encoding="utf-8", errors="replace")
            self._log_owned = True

        encode_args = list(self.plan.ffmpeg_args)
        if not self.apply_audio_filter and self.plan.audio_filter:
            # Strip "-af <filter>" inserted by build_encode_plan
            cleaned: list[str] = []
            skip_next = False
            for i, arg in enumerate(encode_args):
                if skip_next:
                    skip_next = False
                    continue
                if arg == "-af":
                    skip_next = True
                    continue
                cleaned.append(arg)
            encode_args = cleaned

        cmd = [
            self.ffmpeg_path,
            "-hide_banner",
            "-n",
            *build_ffmpeg_input_args(
                self.plan,
                self.audio_pipe_path,
                audio_channels_in=self.audio_channels_in,
                audio_sample_fmt=self.audio_sample_fmt,
            ),
            *encode_args,
        ]
        logger.info("Starting FFmpeg: %s", " ".join(cmd))
        if self._log_file:
            self._log_file.write("Command:\n" + " ".join(cmd) + "\n\n")
            self._log_file.flush()

        self._stop_writer.clear()
        try:
            self._proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                bufsize=0,
            )
        except Exception:
            if self._log_file:
                self._log_file.close()
                self._log_file = None
            raise
        self._stderr_thread = threading.Thread(target=self._drain_stderr, daemon=True)
        self._stderr_thread.start()
        self._writer_thread = threading.Thread(
            target=self._write_loop, name="ffmpeg-stdin", daemon=True
        )
        self._writer_thread.start()

    def _mark_failed(self, reason: str) -> None:
        if self._failed:
            return
        self._failed = True
        if not self._fail_logged:
            self._fail_logged = True
            logger.error("FFmpeg pipe failed: %s", reason)
            if self.stderr_text:
                logger.error("FFmpeg stderr (tail): %s", self.stderr_text[-2000:])
            if self._on_failed:
                try:
                    self._on_failed(reason, self.stderr_text)
                except Exception:
                    pass

    def _drain_stderr(self) -> None:
        proc = self._proc
        if proc is None or proc.stderr is None:
            return
        try:
            for line in proc.stderr:
                text = line.decode("utf-8", errors="replace")
                self._stderr_tail.append(text)
                if self._log_file:
                    try:
                        self._log_file.write(text)
                        self._log_file.flush()
                    except ValueError:
                        # log file already closed during stop()
                        pass
        except (ValueError, OSError):
            pass
        try:
            code = proc.wait()
        except OSError:
            code = proc.poll()
        if code not in (None, 0) and not self._failed:
            self._mark_failed(f"FFmpeg exited with code {code}")
        elif code == 0:
            self._finished_ok = True
        self._close_log()
        if code is not None:
            self._notify_ended(code)

    def _notify_ended(self, code: int) -> None:
        with self._ended_lock:
            if self._ended_notified:
                return
            self._ended_notified = True
        if self._on_ended:
            try:
                self._on_ended(code)
            except Exception:
                logger.exception("FFmpeg ended callback failed")

    def _close_log(self) -> None:
        if self._log_file:
            try:
                self._log_file.close()
            except Exception:
                pass
            self._log_file = None

    def _write_loop(self) -> None:
        while True:
            try:
                item = self._video_q.get(timeout=0.2)
            except Empty:
                if self._stop_writer.is_set():
                    break
                proc = self._proc
                if proc is not None and proc.poll() is not None:
                    break
                continue
            if item is None:
                break
            if not self._write_stdin(item):
                break

    def _write_stdin(self, data: bytes) -> bool:
        proc = self._proc
        if self._failed or self._finished_ok or proc is None or not proc.stdin:
            return False
        code = proc.poll()
        if code is not None:
            if code == 0:
                self._finished_ok = True
                return False
            self._mark_failed(f"FFmpeg exited early (code {code})")
            return False
        try:
            proc.stdin.write(data)
            return True
        except (BrokenPipeError, OSError) as exc:
            if proc.poll() == 0:
                self._finished_ok = True
                return False
            self._mark_failed(str(exc))
            return False

    def write_video(self, data: bytes) -> bool:
        """Queue one packed frame (non-blocking). Returns False if encoder is dead."""
        if self._failed or self._finished_ok or not self._proc:
            return False
        code = self._proc.poll()
        if code is not None:
            if code == 0:
                self._finished_ok = True
                return False
            self._mark_failed(f"FFmpeg exited early (code {code})")
            return False
        try:
            self._video_q.put_nowait(data)
            return True
        except Full:
            # Drop frame rather than block DeckLink callback
            self.dropped_video_frames += 1
            return True

    def close_stdin(self, drain_timeout: float = 0.5) -> None:
        """Stop writer and close stdin. Never block forever on close()."""
        forced_abort = False
        try:
            # The sentinel is queued behind every accepted video frame.  This
            # lets finalization drain the queue instead of silently discarding
            # up to eight frames at every normal Stop.
            self._video_q.put(None, timeout=max(0.0, drain_timeout))
        except Full:
            self.dropped_video_frames += self._video_q.qsize()
            self._stop_writer.set()
            forced_abort = True
        if self._writer_thread:
            self._writer_thread.join(timeout=drain_timeout)
            if self._writer_thread.is_alive():
                if not forced_abort:
                    self.dropped_video_frames += self._video_q.qsize()
                self._stop_writer.set()
                try:
                    self._video_q.put_nowait(None)
                except Full:
                    pass
                self._writer_thread.join(timeout=0.2)
            self._writer_thread = None
        proc = self._proc
        if not proc or not proc.stdin:
            return

        def _close() -> None:
            try:
                if proc.stdin:
                    proc.stdin.close()
            except OSError:
                pass

        closer = threading.Thread(target=_close, name="ffmpeg-stdin-close", daemon=True)
        closer.start()
        closer.join(timeout=0.5)
        if closer.is_alive():
            logger.warning("FFmpeg stdin close blocked; terminating process")
            try:
                proc.terminate()
            except OSError:
                pass

    def wait_process(self, timeout: float = 3.0) -> int:
        """Wait for FFmpeg after inputs have been closed; kill if it hangs."""
        proc = self._proc
        if not proc:
            return 0
        try:
            returncode = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            logger.warning("FFmpeg did not exit in %ss; terminating", timeout)
            try:
                proc.terminate()
            except OSError:
                pass
            try:
                returncode = proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                except OSError:
                    pass
                returncode = proc.wait(timeout=2)
        if self._stderr_thread:
            self._stderr_thread.join(timeout=1)
        self._close_log()
        self._notify_ended(returncode)
        self._proc = None
        return returncode

    def stop(self, timeout: float = 5.0) -> int:
        self.close_stdin(drain_timeout=0.5)
        return self.wait_process(timeout=timeout)
