"""Bounded COM raw-video/PCM monitor bridge to external ffplay."""

from __future__ import annotations

import codecs
import logging
import subprocess
import threading
from collections import deque
from dataclasses import dataclass
from queue import Empty, Full, Queue
from typing import Callable

from app.ffmpeg.audio_socket import AudioSocketWriter
from app.ffmpeg.command_builder import audio_layout_for_mapping
from app.ffmpeg.process_utils import normalize_windows_returncode

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class MonitorBridgeResult:
    ffmpeg_raw_exit_code: int | None
    ffmpeg_signed_exit_code: int | None
    player_raw_exit_code: int | None
    player_signed_exit_code: int | None
    video_queue_drops: int = 0
    audio_queue_drops: int = 0
    stderr_tail: str = ""
    player_stderr_tail: str = ""
    start_error: str = ""

    @property
    def succeeded(self) -> bool:
        return not self.start_error and self.ffmpeg_signed_exit_code in (None, 0)


def build_com_monitor_command(
    *,
    ffmpeg_path: str,
    audio_url: str,
    width: int,
    height: int,
    fps: str,
    pix_fmt: str,
    audio_channels_in: int,
    audio_sample_fmt: str,
    audio_mapping: str,
    aspect_ratio: str = "4/3",
) -> list[str]:
    """Build the raw COM-to-NUT monitor command with explicit stream maps."""

    if pix_fmt == "v210":
        video_input = [
            "-f",
            "v210",
            "-video_size",
            f"{width}x{height}",
            "-framerate",
            fps,
            "-i",
            "pipe:0",
        ]
        monitor_pix_fmt = "yuv422p10le"
    else:
        video_input = [
            "-f",
            "rawvideo",
            "-pixel_format",
            pix_fmt,
            "-video_size",
            f"{width}x{height}",
            "-framerate",
            fps,
            "-i",
            "pipe:0",
        ]
        monitor_pix_fmt = pix_fmt

    cmd = [
        ffmpeg_path,
        "-hide_banner",
        "-loglevel",
        "warning",
        *video_input,
    ]
    if audio_channels_in > 0:
        cmd += [
            "-thread_queue_size",
            "512",
            "-f",
            audio_sample_fmt,
            "-ar",
            "48000",
            "-ac",
            str(audio_channels_in),
            "-i",
            audio_url,
        ]
        layout = audio_layout_for_mapping(audio_mapping)
        if layout.filter_complex:
            cmd += [
                "-filter_complex",
                layout.filter_complex.replace("0:a:0", "1:a:0"),
                "-map",
                "0:v:0",
            ]
            for label in layout.map_labels:
                cmd += ["-map", label]
        else:
            cmd += ["-map", "0:v:0", "-map", "1:a:0"]
    else:
        cmd += ["-map", "0:v:0"]
    cmd += [
        "-c:v",
        "rawvideo",
        "-pix_fmt",
        monitor_pix_fmt,
        "-aspect",
        aspect_ratio.replace("/", ":"),
    ]
    if audio_channels_in > 0:
        cmd += ["-c:a", "pcm_s32le"]
    cmd += [
        "-f",
        "nut",
        "pipe:1",
    ]
    return cmd


class COMMonitorBridge:
    """Feed copied DeckLink callback data to a disposable monitor pipeline.

    Both write paths are non-blocking.  Failure only disables monitoring; the
    archival encoder and PCM spool remain independent.
    """

    def __init__(
        self,
        *,
        ffmpeg_path: str,
        player_cmd: list[str],
        width: int,
        height: int,
        fps: str,
        pix_fmt: str,
        audio_channels_in: int,
        audio_sample_fmt: str,
        audio_mapping: str,
        aspect_ratio: str = "4/3",
        on_player_exit: Callable[[int | None, str], None] | None = None,
        on_monitor_failure: Callable[[str], None] | None = None,
    ) -> None:
        self.ffmpeg_path = ffmpeg_path
        self.player_cmd = list(player_cmd)
        self.width = width
        self.height = height
        self.fps = fps
        self.pix_fmt = pix_fmt
        self.audio_channels_in = audio_channels_in
        self.audio_sample_fmt = audio_sample_fmt
        self.audio_mapping = audio_mapping
        self.aspect_ratio = aspect_ratio
        self._on_player_exit = on_player_exit
        self._on_monitor_failure = on_monitor_failure

        self._audio = AudioSocketWriter() if audio_channels_in > 0 else None
        self._video: Queue[bytes | None] = Queue(maxsize=8)
        self._proc: subprocess.Popen[bytes] | None = None
        self._player: subprocess.Popen[bytes] | None = None
        self._writer: threading.Thread | None = None
        self._stderr: threading.Thread | None = None
        self._player_stderr: threading.Thread | None = None
        self._player_waiter: threading.Thread | None = None
        self._stopping = threading.Event()
        self._lock = threading.RLock()
        self._stderr_tail: deque[str] = deque(maxlen=256)
        self._player_tail: deque[str] = deque(maxlen=256)
        self.video_queue_drops = 0
        self._result: MonitorBridgeResult | None = None

    @property
    def running(self) -> bool:
        with self._lock:
            return self._proc is not None and self._proc.poll() is None

    @property
    def result(self) -> MonitorBridgeResult | None:
        with self._lock:
            return self._result

    def start(self) -> None:
        audio_url = self._audio.start() if self._audio is not None else ""
        cmd = build_com_monitor_command(
            ffmpeg_path=self.ffmpeg_path,
            audio_url=audio_url,
            width=self.width,
            height=self.height,
            fps=self.fps,
            pix_fmt=self.pix_fmt,
            audio_channels_in=self.audio_channels_in,
            audio_sample_fmt=self.audio_sample_fmt,
            audio_mapping=self.audio_mapping,
            aspect_ratio=self.aspect_ratio,
        )
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=0,
            )
        except Exception:
            if self._audio is not None:
                self._audio.stop()
            raise
        self._proc = proc
        try:
            assert proc.stdout is not None
            player = subprocess.Popen(
                self.player_cmd,
                stdin=proc.stdout,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                bufsize=0,
            )
        except Exception:
            self._terminate(proc)
            if self._audio is not None:
                self._audio.stop()
            raise
        self._player = player
        proc.stdout.close()
        self._writer = threading.Thread(
            target=self._write_video, name="monitor-video", daemon=True
        )
        self._stderr = threading.Thread(
            target=self._drain_ffmpeg_stderr, name="monitor-ffmpeg-stderr", daemon=True
        )
        self._player_stderr = threading.Thread(
            target=self._drain_player_stderr, name="monitor-ffplay-stderr", daemon=True
        )
        self._player_waiter = threading.Thread(
            target=self._wait_player, name="monitor-ffplay-wait", daemon=True
        )
        for thread in (
            self._writer,
            self._stderr,
            self._player_stderr,
            self._player_waiter,
        ):
            thread.start()

    def write_video(self, data: bytes) -> bool:
        if self._stopping.is_set() or not self.running:
            return False
        try:
            self._video.put_nowait(data)
            return True
        except Full:
            self.video_queue_drops += 1
            return False

    def write_audio(self, data: bytes) -> bool:
        return self._audio.write(data) if self._audio is not None else False

    def stop(self, timeout: float = 4.0) -> MonitorBridgeResult:
        with self._lock:
            if self._result is not None:
                return self._result
        self._stopping.set()
        try:
            self._video.put_nowait(None)
        except Full:
            pass
        writer = self._writer
        if writer is not None and writer is not threading.current_thread():
            writer.join(timeout=1)
        if self._audio is not None:
            self._audio.stop()
        proc = self._proc
        player = self._player
        ffmpeg_raw = self._wait_or_terminate(proc, timeout)
        player_raw = self._wait_or_terminate(player, 2)
        for thread in (self._stderr, self._player_stderr, self._player_waiter):
            if thread is not None and thread is not threading.current_thread():
                thread.join(timeout=1)
        result = MonitorBridgeResult(
            ffmpeg_raw_exit_code=ffmpeg_raw,
            ffmpeg_signed_exit_code=normalize_windows_returncode(ffmpeg_raw),
            player_raw_exit_code=player_raw,
            player_signed_exit_code=normalize_windows_returncode(player_raw),
            video_queue_drops=self.video_queue_drops,
            audio_queue_drops=(self._audio.dropped_packets if self._audio else 0),
            stderr_tail="".join(self._stderr_tail),
            player_stderr_tail="".join(self._player_tail),
        )
        with self._lock:
            self._result = result
            self._proc = None
            self._player = None
        return result

    def _write_video(self) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None:
            return
        try:
            while not self._stopping.is_set():
                try:
                    item = self._video.get(timeout=0.2)
                except Empty:
                    if proc.poll() is not None:
                        break
                    continue
                if item is None:
                    break
                try:
                    proc.stdin.write(item)
                except (BrokenPipeError, OSError, ValueError):
                    break
        finally:
            try:
                proc.stdin.close()
            except (OSError, ValueError):
                pass

    def _drain_ffmpeg_stderr(self) -> None:
        proc = self._proc
        if proc is None:
            return
        self._drain(proc.stderr, self._stderr_tail)
        code = proc.poll()
        if (
            code not in (None, 0)
            and not self._stopping.is_set()
            and self._on_monitor_failure is not None
        ):
            self._on_monitor_failure(
                f"Monitor FFmpeg exited with code {normalize_windows_returncode(code)}"
            )

    def _drain_player_stderr(self) -> None:
        player = self._player
        if player is not None:
            self._drain(player.stderr, self._player_tail)

    def _wait_player(self) -> None:
        player = self._player
        if player is None:
            return
        try:
            code = player.wait()
        except OSError:
            code = player.poll()
        if self._stopping.is_set():
            return
        callback = self._on_player_exit
        monitor_running = self._proc is not None and self._proc.poll() is None
        # A zero ffplay exit while the bridge is still producing data is the
        # user's normal window-close gesture.  If monitor FFmpeg died first,
        # ffplay's resulting zero exit is not a request to stop the archive.
        if callback is not None and (code not in (None, 0) or monitor_running):
            callback(normalize_windows_returncode(code), "".join(self._player_tail))

    @staticmethod
    def _drain(stream: object | None, target: deque[str]) -> None:
        if stream is None:
            return
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        try:
            while True:
                chunk = stream.read(4096)  # type: ignore[attr-defined]
                if not chunk:
                    break
                target.append(decoder.decode(chunk))
            target.append(decoder.decode(b"", final=True))
        except (OSError, ValueError):
            pass

    @staticmethod
    def _wait_or_terminate(
        process: subprocess.Popen[bytes] | None, timeout: float
    ) -> int | None:
        if process is None:
            return None
        try:
            return process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            return COMMonitorBridge._terminate(process)

    @staticmethod
    def _terminate(process: subprocess.Popen[bytes]) -> int | None:
        try:
            process.terminate()
        except OSError:
            pass
        try:
            return process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            try:
                process.kill()
            except OSError:
                pass
            try:
                return process.wait(timeout=2)
            except Exception:
                return process.poll()
