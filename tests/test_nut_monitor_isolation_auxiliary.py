from __future__ import annotations

import io
import subprocess
import sys
import threading
from pathlib import Path

from app.ffmpeg.monitor_bridge import COMMonitorBridge, build_com_monitor_command
from app.ffmpeg.nut_fanout import NUTStreamFanout, StreamConsumerSpec


class _FakeSink:
    def __init__(self, process: "_FakeConsumerProcess") -> None:
        self.process = process
        self.data = bytearray()
        self.closed = False

    def write(self, data: bytes) -> int:
        if self.closed:
            raise ValueError("closed")
        self.data.extend(data)
        return len(data)

    def flush(self) -> None:
        pass

    def close(self) -> None:
        self.closed = True
        self.process._set_returncode(0)


class _FakeConsumerProcess:
    def __init__(self, command: list[str]) -> None:
        self.command = command
        self.returncode: int | None = None
        self._done = threading.Event()
        self.stdin = _FakeSink(self)
        self.stderr = io.BytesIO()

    def _set_returncode(self, code: int) -> None:
        if self.returncode is None:
            self.returncode = code
            self._done.set()

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        if self.returncode is None and not self._done.wait(timeout):
            raise subprocess.TimeoutExpired(self.command, timeout)
        assert self.returncode is not None
        return self.returncode

    def terminate(self) -> None:
        self._set_returncode(-15)


def test_pal_two_stereo_monitor_command_has_explicit_stream_topology() -> None:
    command = build_com_monitor_command(
        ffmpeg_path="ffmpeg",
        audio_url="tcp://127.0.0.1:32123",
        width=720,
        height=576,
        fps="25",
        pix_fmt="v210",
        audio_channels_in=8,
        audio_sample_fmt="s32le",
        audio_mapping="2 Stereo Tracks (Channels 1 & 2 + 3 & 4)",
        aspect_ratio="4/3",
    )

    assert command[:4] == ["ffmpeg", "-hide_banner", "-loglevel", "warning"]
    assert command[command.index("-video_size") + 1] == "720x576"
    assert command[command.index("-framerate") + 1] == "25"
    assert command[command.index("-f") + 1] == "v210"
    assert command[command.index("-pix_fmt") + 1] == "yuv422p10le"
    assert command[command.index("-aspect") + 1] == "4:3"
    filter_graph = command[command.index("-filter_complex") + 1]
    assert filter_graph == (
        "[1:a:0]pan=stereo|c0=c0|c1=c1[stereo1];"
        "[1:a:0]pan=stereo|c0=c2|c1=c3[stereo2]"
    )
    maps = [command[index + 1] for index, value in enumerate(command) if value == "-map"]
    assert maps == ["0:v:0", "[stereo1]", "[stereo2]"]
    assert command[-4:] == ["pcm_s32le", "-f", "nut", "pipe:1"]


def test_video_only_monitor_has_no_audio_input_or_codec() -> None:
    command = build_com_monitor_command(
        ffmpeg_path="ffmpeg",
        audio_url="",
        width=1920,
        height=1080,
        fps="30000/1001",
        pix_fmt="uyvy422",
        audio_channels_in=0,
        audio_sample_fmt="s32le",
        audio_mapping="1 Stereo Track (From Channels 1 & 2)",
    )
    assert command.count("-i") == 1
    assert command[command.index("-pixel_format") + 1] == "uyvy422"
    assert "-c:a" not in command
    maps = [command[index + 1] for index, value in enumerate(command) if value == "-map"]
    assert maps == ["0:v:0"]


def test_monitor_video_queue_drop_is_nonblocking_and_keeps_bridge_running() -> None:
    class _RunningProcess:
        def poll(self) -> None:
            return None

    bridge = COMMonitorBridge(
        ffmpeg_path="ffmpeg",
        player_cmd=["ffplay", "-"],
        width=720,
        height=576,
        fps="25",
        pix_fmt="uyvy422",
        audio_channels_in=0,
        audio_sample_fmt="s32le",
        audio_mapping="1 Stereo Track (From Channels 1 & 2)",
    )
    bridge._proc = _RunningProcess()  # type: ignore[assignment]
    for _ in range(bridge._video.maxsize):
        bridge._video.put_nowait(b"frame")

    assert bridge.write_video(b"dropped frame") is False
    assert bridge.video_queue_drops == 1
    assert bridge.running is True
    assert bridge._video.qsize() == bridge._video.maxsize


def test_slow_nut_consumer_is_dropped_without_losing_fast_consumer_bytes() -> None:
    processes: dict[str, _FakeConsumerProcess] = {}

    def factory(command: list[str], **_kwargs) -> _FakeConsumerProcess:
        process = _FakeConsumerProcess(command)
        processes[command[0]] = process
        return process

    payload = b"complete archival monitor payload"
    fanout = NUTStreamFanout(
        io.BytesIO(payload),
        (
            StreamConsumerSpec("slow", ("slow",), queue_limit_bytes=4),
            StreamConsumerSpec("fast", ("fast",), queue_limit_bytes=1024),
        ),
        popen_factory=factory,  # type: ignore[arg-type]
    )
    fanout.start()
    results = {result.name: result for result in fanout.finish(timeout=2)}

    assert fanout.source_ended
    assert results["slow"].queue_overrun
    assert results["slow"].dropped_bytes >= len(payload)
    assert not results["slow"].succeeded
    assert results["fast"].succeeded
    assert not results["fast"].queue_overrun
    assert bytes(processes["fast"].stdin.data) == payload


def test_consumer_specs_reject_unbounded_or_unlaunchable_definitions() -> None:
    for kwargs in (
        {"name": "", "cmd": ("ffplay",)},
        {"name": "ffplay", "cmd": ()},
        {"name": "ffplay", "cmd": ("ffplay",), "queue_limit_bytes": 0},
    ):
        try:
            StreamConsumerSpec(**kwargs)  # type: ignore[arg-type]
        except ValueError:
            pass
        else:
            raise AssertionError(f"Expected invalid consumer definition: {kwargs}")


def test_clean_consumer_exit_is_published_before_a_delayed_source_ends() -> None:
    class _DelayedSource:
        def __init__(self) -> None:
            self.closed = threading.Event()

        def read(self, _size: int) -> bytes:
            self.closed.wait(2)
            return b""

        def close(self) -> None:
            self.closed.set()

    source = _DelayedSource()
    seen = threading.Event()
    results = []
    fanout = NUTStreamFanout(
        source,  # type: ignore[arg-type]
        (
            StreamConsumerSpec(
                "ffplay",
                (sys.executable, "-c", "raise SystemExit(0)"),
                clean_exit_stops_capture=True,
            ),
        ),
        on_result=lambda result: (results.append(result), seen.set()),
    )
    fanout.start()
    try:
        assert seen.wait(1), "consumer exit must not wait for the source EOF"
        assert len(results) == 1
        assert results[0].signed_exit_code == 0
        assert results[0].ended_early
        assert not results[0].source_ended
    finally:
        fanout.stop(timeout=1)


def test_fanout_escalates_to_kill_and_reaps_stubborn_consumer() -> None:
    class Sink:
        def write(self, data: bytes) -> int:
            return len(data)

        def flush(self) -> None:
            pass

        def close(self) -> None:
            pass

    class StubbornProcess:
        def __init__(self) -> None:
            self.stdin = Sink()
            self.stderr = io.BytesIO()
            self.returncode = None
            self.done = threading.Event()
            self.terminated = False
            self.killed = False

        def poll(self):
            return self.returncode

        def wait(self, timeout=None):
            if timeout is None:
                self.done.wait(5)
            elif not self.done.wait(0):
                raise subprocess.TimeoutExpired(["stubborn"], timeout)
            return self.returncode

        def terminate(self) -> None:
            self.terminated = True

        def kill(self) -> None:
            self.killed = True
            self.returncode = -9
            self.done.set()

    process = StubbornProcess()
    fanout = NUTStreamFanout(
        io.BytesIO(b"payload"),
        (StreamConsumerSpec("stubborn", ("stubborn",)),),
        popen_factory=lambda *_args, **_kwargs: process,  # type: ignore[arg-type]
    )

    fanout.start()
    results = fanout.finish(timeout=0.05)

    assert process.terminated
    assert process.killed
    assert process.poll() == -9
    assert len(results) == 1
    assert results[0].raw_exit_code == -9
