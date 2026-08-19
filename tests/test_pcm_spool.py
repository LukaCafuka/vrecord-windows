from pathlib import Path

from app.ffmpeg.audio_pcm import AsyncPCMSpool


def test_pcm_spool_writes_raw_audio_without_riff_header(tmp_path: Path) -> None:
    path = tmp_path / "capture.s32le"
    spool = AsyncPCMSpool(path, channels=2, sample_bytes=4)
    spool.start()
    assert spool.write(bytes(range(32)))
    result = spool.stop()

    assert path.read_bytes() == bytes(range(32))
    assert result.sample_frames == 4
    assert result.bytes_written == 32
    assert result.dropped_packets == 0


def test_pcm_spool_refuses_existing_path(tmp_path: Path) -> None:
    path = tmp_path / "capture.s16le"
    path.write_bytes(b"existing")
    spool = AsyncPCMSpool(path, channels=2, sample_bytes=2)

    try:
        spool.start()
    except FileExistsError:
        pass
    else:
        raise AssertionError("existing PCM spool was overwritten")

    assert path.read_bytes() == b"existing"
