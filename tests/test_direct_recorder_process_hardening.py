from __future__ import annotations

import subprocess
import sys
import threading
from pathlib import Path

import pytest

from app.ffmpeg.direct_recorder import DirectFFmpegRecorder
from app.ffmpeg.process_utils import normalize_windows_returncode
from app.ffmpeg.recorder_diagnostics import (
    BoundedTextTail,
    FFmpegDiagnosticsParser,
)


def _python_command(source: str) -> list[str]:
    return [sys.executable, "-u", "-c", source]


def test_normalizes_unsigned_windows_return_codes() -> None:
    assert normalize_windows_returncode(4294967274) == -22
    assert normalize_windows_returncode(0xFFFFFFFF) == -1
    assert normalize_windows_returncode(-22) == -22
    assert normalize_windows_returncode(0) == 0
    assert normalize_windows_returncode(None) is None


def test_diagnostics_parser_handles_fragmented_cr_progress_and_decklink_events() -> None:
    parser = FFmpegDiagnosticsParser()
    parser.feed("frame=   12 fps=24.5 dup=1 dr")
    parser.feed("op=2 speed=0.98x\r[decklink] No input signal detected - Frames dropped 3\n")
    parser.feed("[decklink] Input returned - Frames dropped 4\n")
    parser.feed("Decklink input buffer overrun!\n")

    diagnostics = parser.snapshot()
    assert diagnostics.frame_count == 12
    assert diagnostics.fps == 24.5
    assert diagnostics.speed == 0.98
    assert diagnostics.duplicated_frames == 1
    assert diagnostics.dropped_output_frames == 2
    assert diagnostics.signal_loss_events == 1
    assert diagnostics.signal_return_events == 1
    assert diagnostics.decklink_frames_dropped == 4
    assert diagnostics.buffer_overruns == 1
    assert diagnostics.signal_present is True


def test_bounded_tail_keeps_only_latest_text() -> None:
    tail = BoundedTextTail(10)
    tail.append("abcdef")
    tail.append("ghijkl")
    assert tail.getvalue() == "cdefghijkl"
    tail.append("0123456789ABC")
    assert tail.getvalue() == "3456789ABC"


def test_natural_end_logs_both_processes_and_emits_structured_terminal(
    tmp_path: Path,
) -> None:
    producer = _python_command(
        "import sys;"
        "sys.stderr.write('frame= 42 fps=25.0 dup=1 drop=2 speed=1.01x\\r');"
        "sys.stderr.write('[decklink] No input signal detected - Frames dropped 3\\n');"
        "sys.stderr.write('[decklink] Input returned - Frames dropped 4\\n');"
        "sys.stderr.write('Decklink input buffer overrun!\\n');"
        "sys.stderr.flush();"
        "sys.stdout.buffer.write(b'nut-data');sys.stdout.buffer.flush()"
    )
    player = _python_command(
        "import sys;"
        "sys.stdin.buffer.read();"
        "sys.stderr.write('preview complete\\n');sys.stderr.flush()"
    )
    log_path = tmp_path / "native_input.log"
    terminal_events = []
    terminal_called = threading.Event()
    ended_codes: list[int] = []

    def on_terminal(info) -> None:
        terminal_events.append(info)
        terminal_called.set()

    recorder = DirectFFmpegRecorder(
        producer,
        player_cmd=player,
        log_path=log_path,
        generation=7,
        stderr_tail_chars=96,
        on_terminal=on_terminal,
        on_ended=ended_codes.append,
    )
    recorder.start()

    assert terminal_called.wait(10)
    terminal = recorder.wait(1)
    assert terminal is not None
    assert terminal is recorder.terminal_info
    assert terminal.recorder_id == recorder.recorder_id
    assert terminal.generation == 7
    assert terminal.raw_exit_code == 0
    assert terminal.signed_exit_code == 0
    assert terminal.stop_reason == "completed"
    assert terminal.failed is False
    assert terminal.diagnostics.frame_count == 42
    assert terminal.diagnostics.decklink_frames_dropped == 4
    assert terminal.diagnostics.buffer_overruns == 1
    assert len(terminal.stderr_tail) <= 96
    assert terminal.player_signed_exit_code == 0
    assert terminal_events == [terminal]
    assert ended_codes == [0]
    assert recorder.running is False

    log_text = log_path.read_text(encoding="utf-8")
    assert "frame= 42" in log_text
    assert "[ffplay] preview complete" in log_text
    assert "reason=completed raw_exit=0 signed_exit=0" in log_text


def test_stop_is_idempotent_and_terminal_callback_is_one_shot(tmp_path: Path) -> None:
    producer = _python_command(
        "import sys;"
        "sys.stderr.write('ready\\n');sys.stderr.flush();"
        "sys.stdin.buffer.read(1)"
    )
    terminal_events = []
    recorder = DirectFFmpegRecorder(
        producer,
        log_path=tmp_path / "stop_input.log",
        on_terminal=terminal_events.append,
    )
    recorder.start()

    first = recorder.stop(reason="test_stop")
    second = recorder.stop(reason="ignored_second_reason")

    assert first == 0
    assert second == first
    assert len(terminal_events) == 1
    assert terminal_events[0].stop_reason == "test_stop"
    assert terminal_events[0].failed is False
    assert recorder.running is False


def test_player_spawn_failure_rolls_back_ffmpeg_and_reports_terminal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.ffmpeg.direct_recorder as direct_module

    real_popen = subprocess.Popen
    ffmpeg_processes: list[subprocess.Popen[bytes]] = []

    def fail_second_popen(*args, **kwargs):
        if not ffmpeg_processes:
            proc = real_popen(*args, **kwargs)
            ffmpeg_processes.append(proc)
            return proc
        raise OSError("preview executable vanished")

    monkeypatch.setattr(direct_module.subprocess, "Popen", fail_second_popen)
    terminal_events = []
    recorder = DirectFFmpegRecorder(
        _python_command("import sys; sys.stdin.buffer.read(1)"),
        player_cmd=["missing-preview"],
        log_path=tmp_path / "player_failure_input.log",
        on_terminal=terminal_events.append,
    )

    with pytest.raises(OSError, match="preview executable vanished"):
        recorder.start()

    assert len(ffmpeg_processes) == 1
    assert ffmpeg_processes[0].poll() is not None
    assert len(terminal_events) == 1
    terminal = terminal_events[0]
    assert terminal.stop_reason == "player_start_failure"
    assert terminal.failed is True
    assert "preview executable vanished" in (terminal.failure_reason or "")
    assert recorder.running is False


def test_existing_log_is_never_overwritten(tmp_path: Path) -> None:
    log_path = tmp_path / "existing_input.log"
    log_path.write_text("keep me", encoding="utf-8")
    terminal_events = []
    recorder = DirectFFmpegRecorder(
        _python_command("raise SystemExit(0)"),
        log_path=log_path,
        on_terminal=terminal_events.append,
    )

    with pytest.raises(FileExistsError):
        recorder.start()

    assert log_path.read_text(encoding="utf-8") == "keep me"
    assert len(terminal_events) == 1
    assert terminal_events[0].stop_reason == "log_start_failure"
    assert terminal_events[0].failed is True


def test_unreapable_process_returns_structured_forced_kill_code() -> None:
    class StubbornProcess:
        def wait(self, timeout=None):
            raise subprocess.TimeoutExpired(["ffmpeg"], timeout)

        def terminate(self) -> None:
            pass

        def kill(self) -> None:
            pass

        def poll(self):
            return None

    recorder = DirectFFmpegRecorder(["ffmpeg"])

    code = recorder._wait_or_kill(StubbornProcess(), 0.01)  # type: ignore[arg-type]

    assert code == -1
    assert recorder._forced_shutdown == "kill_unreaped"
