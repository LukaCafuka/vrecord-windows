from __future__ import annotations

from app.ffmpeg.direct_recorder import DirectFFmpegRecorder


_PIPE_ABORT = """\
[tee @ 000001] Slave muxer #1 failed, aborting.
av_interleaved_write_frame(): Broken pipe
Error writing trailer of pipe:1: Broken pipe
Error closing file pipe:1: Broken pipe
Conversion failed!
"""


def _recorder_with_clean_player_exit(stderr: str) -> DirectFFmpegRecorder:
    recorder = DirectFFmpegRecorder(
        ["ffmpeg"],
        player_cmd=["ffplay"],
        generation=17,
    )
    recorder._player_returncode = 0
    recorder._player_ended_before_ffmpeg = True
    recorder._feed_ffmpeg_text(stderr)
    return recorder


def test_clean_player_pipe_abort_is_a_nonfailed_player_exit() -> None:
    recorder = _recorder_with_clean_player_exit(_PIPE_ABORT)

    terminal = recorder._finalize_terminal(None, 1)

    assert terminal.stop_reason == "player_exit"
    assert terminal.raw_exit_code == 1
    assert terminal.player_signed_exit_code == 0
    assert terminal.failed is False
    assert terminal.failure_reason is None


def test_player_pipe_abort_does_not_mask_unrelated_ffmpeg_error() -> None:
    recorder = _recorder_with_clean_player_exit(
        "Error opening input: Invalid argument\n" + _PIPE_ABORT
    )

    terminal = recorder._finalize_terminal(None, 1)

    assert terminal.stop_reason == "player_exit"
    assert terminal.failed is True
    assert terminal.failure_reason == "FFmpeg exited with code 1"


def test_requested_stop_does_not_mask_a_racing_real_ffmpeg_failure() -> None:
    recorder = DirectFFmpegRecorder(["ffmpeg"], generation=18)
    recorder._requested_stop_reason = "user_stop"
    recorder._feed_ffmpeg_text("Error opening input: Invalid argument\nConversion failed!\n")

    terminal = recorder._finalize_terminal(None, 1)

    assert terminal.stop_reason == "user_stop"
    assert terminal.failed is True
    assert terminal.failure_reason == "FFmpeg exited with code 1"


def test_requested_stop_never_masks_a_hard_kill_without_stderr_token() -> None:
    recorder = DirectFFmpegRecorder(["ffmpeg"], generation=19)
    recorder._requested_stop_reason = "user_stop"
    recorder._forced_shutdown = "kill"

    terminal = recorder._finalize_terminal(None, -9)

    assert terminal.stop_reason == "user_stop"
    assert terminal.failed is True
    assert terminal.failure_reason == "FFmpeg exited with code -9 after forced kill"
