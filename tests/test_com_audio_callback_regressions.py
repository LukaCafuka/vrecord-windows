from __future__ import annotations

import ctypes
import threading
from types import SimpleNamespace

import pytest

import app.session as session_module
from app.decklink.input_device import (
    AudioInputUnavailableError,
    CapturedFrame,
    DeckLinkInputDevice,
)
from app.session import CaptureSession
from app.session_types import SessionState, SessionStats


class _AudioPacket:
    def __init__(self, payload: bytes, sample_frames: int) -> None:
        self._buffer = ctypes.create_string_buffer(payload)
        self._sample_frames = sample_frames

    def __bool__(self) -> bool:
        return True

    def GetSampleFrameCount(self) -> int:
        return self._sample_frames

    def GetBytes(self) -> int:
        return ctypes.addressof(self._buffer)


class _Spool:
    dropped_packets = 0

    def __init__(self) -> None:
        self.writes: list[bytes] = []

    def write(self, payload: bytes) -> bool:
        self.writes.append(payload)
        return True


def _callback_device() -> DeckLinkInputDevice:
    device = object.__new__(DeckLinkInputDevice)
    device._api = SimpleNamespace(bmdFrameHasNoInputSource=1)
    device._audio_channels = 2
    device._audio_sample_bytes = 4
    device._last_has_signal = True
    device.frame_count = 9
    device._frame_callback = None
    return device


def _callback_session() -> CaptureSession:
    session = object.__new__(CaptureSession)
    session._lock = threading.RLock()
    session._state = SessionState.RECORDING
    session._stats = SessionStats(state=SessionState.RECORDING, frames=7)
    session._encoder = None
    session._audio_spool = None
    session._plan = None
    session._encode_dead = False
    session._encoder_failure = ""
    session._preview_every = 1
    session._preview_cb = None
    session._status_cb = None
    return session


def test_audio_only_decklink_callback_is_preserved_without_video_count() -> None:
    payload = bytes(range(32))
    received: list[CapturedFrame] = []
    device = _callback_device()
    device._frame_callback = received.append

    device._on_frame_arrived(None, _AudioPacket(payload, sample_frames=4))

    assert len(received) == 1
    frame = received[0]
    assert frame.has_video is False
    assert frame.has_audio is True
    assert frame.video_bytes == b""
    assert frame.audio_bytes == payload
    assert frame.audio_sample_frame_count == 4
    assert (frame.width, frame.height, frame.row_bytes) == (0, 0, 0)
    assert device.frame_count == 9


def test_session_spools_audio_only_callback_without_stats_or_preview() -> None:
    session = _callback_session()
    spool = _Spool()
    previews: list[CapturedFrame] = []
    session._audio_spool = spool
    session._preview_cb = previews.append
    frame = CapturedFrame(
        width=0,
        height=0,
        row_bytes=0,
        pixel_format=0,
        video_bytes=b"",
        audio_bytes=b"pcm-only",
        audio_sample_frame_count=1,
        has_signal=True,
        audio_channels=2,
    )

    session._on_frame(frame)

    assert spool.writes == [b"pcm-only"]
    assert session._stats.frames == 7
    assert previews == []


def test_required_audio_connection_selection_failure_is_fatal() -> None:
    class Config:
        def SetInt(self, key: int, _value: int) -> None:
            if key == 2:
                raise RuntimeError("driver rejected Analog")

    device = object.__new__(DeckLinkInputDevice)
    device._api = SimpleNamespace(
        bmdDeckLinkConfigVideoInputConnection=1,
        bmdDeckLinkConfigAudioInputConnection=2,
    )
    device._config = Config()
    device._require_audio = True
    device._prepared = True
    device._audio_enable_error = None

    with pytest.raises(AudioInputUnavailableError, match="Analog"):
        device.configure_connections("Component", "Analog")

    assert device._prepared is False
    assert "driver rejected Analog" in (device.audio_enable_error or "")


def test_mismatched_video_geometry_is_not_enqueued_but_audio_is_spooled() -> None:
    class Encoder:
        dropped_video_frames = 0

        def __init__(self) -> None:
            self.video: list[bytes] = []

        def write_video(self, payload: bytes) -> bool:
            self.video.append(payload)
            return True

    session = _callback_session()
    encoder = Encoder()
    spool = _Spool()
    stop_reasons: list[str] = []
    session._encoder = encoder
    session._audio_spool = spool
    session._plan = SimpleNamespace(width=720, height=576, pix_fmt="uyvy422")
    session.stop_async = (  # type: ignore[method-assign]
        lambda *, reason: stop_reasons.append(reason)
    )
    frame = CapturedFrame(
        width=704,
        height=576,
        row_bytes=1408,
        pixel_format=0,
        video_bytes=b"v" * (1408 * 576),
        audio_bytes=b"pcm-from-mismatch",
        audio_sample_frame_count=1,
        has_signal=True,
        audio_channels=2,
    )

    session._on_frame(frame)

    assert encoder.video == []
    assert spool.writes == [b"pcm-from-mismatch"]
    assert stop_reasons == ["frame_geometry_failure"]
    assert session._encode_dead is True
    assert "704x576" in session._encoder_failure
    assert "720x576" in session._encoder_failure
    assert session._stats.frames == 8


def test_partial_pcm_spool_start_is_owned_by_session_rollback(
    tmp_path, monkeypatch
) -> None:
    class Device:
        audio_channel_count = 2
        audio_sample_bytes = 4

        def __init__(self, _info) -> None:
            self.stop_calls = 0

        def set_frame_callback(self, _callback) -> None:
            pass

        def set_status_callback(self, _callback) -> None:
            pass

        def prepare_input(self, **_kwargs) -> None:
            pass

        def stop_capture(self) -> None:
            self.stop_calls += 1

    spools = []

    class PartialSpool:
        def __init__(self, *_args, **_kwargs) -> None:
            self.stop_calls = 0
            spools.append(self)

        def start(self) -> None:
            raise OSError("partial PCM open failure")

        def stop(self) -> None:
            self.stop_calls += 1

    monkeypatch.setattr(session_module, "DeckLinkInputDevice", Device)
    monkeypatch.setattr(session_module, "AsyncPCMSpool", PartialSpool)

    session = CaptureSession()
    session._generation = 1
    session._write_options_log = lambda *_args: None  # type: ignore[method-assign]
    config = SimpleNamespace(
        display_mode="PAL",
        bit_depth="8 bit",
        video_connection="Component",
        audio_connection="Analog",
        enable_format_detection=True,
        audio_mapping="Stereo (Channels 1 & 2)",
    )
    prepared = SimpleNamespace(
        plan=SimpleNamespace(),
        artifacts=SimpleNamespace(
            audio_pcm=tmp_path / "partial.pcm",
            options_log=tmp_path / "options.log",
        ),
    )
    try:
        with pytest.raises(OSError, match="partial PCM open failure"):
            session._start_com_record(config, object(), prepared, 1)

        assert spools and session._audio_spool is spools[0]
        device = session._device
        session._rollback_resources("startup_failure")
        assert spools[0].stop_calls == 1
        assert device is not None and device.stop_calls == 1
        session._audio_spool = None
    finally:
        session.shutdown()


def test_partial_start_streams_callback_is_cleared_by_stop_capture() -> None:
    callback_iface = object()

    class Callback:
        def QueryInterface(self, _iface):
            return callback_iface

    class Input:
        def __init__(self) -> None:
            self.callbacks = []
            self.stop_calls = 0
            self.video_disable_calls = 0

        def SetCallback(self, callback) -> None:
            self.callbacks.append(callback)

        def StartStreams(self) -> None:
            raise RuntimeError("driver start failure")

        def StopStreams(self) -> None:
            self.stop_calls += 1

        def DisableVideoInput(self) -> None:
            self.video_disable_calls += 1

    input_api = Input()
    device = object.__new__(DeckLinkInputDevice)
    device._api = SimpleNamespace(IDeckLinkInputCallback=object())
    device._input = input_api
    device._callback_cls = lambda _owner: Callback()
    device._callback_obj = None
    device._callback_iface = None
    device._callback_installed = False
    device._capturing = False
    device._prepared = True
    device.audio_enabled = False
    device._require_audio = False
    device._emit_status = lambda *_args: None

    with pytest.raises(RuntimeError, match="driver start failure"):
        device.begin_streams()

    assert input_api.callbacks == [callback_iface]
    assert device._callback_installed is True

    device.stop_capture()

    assert input_api.stop_calls == 1
    assert input_api.callbacks == [callback_iface, None]
    assert input_api.video_disable_calls == 1
    assert device._callback_installed is False
    assert device._callback_iface is None


def test_stale_generation_or_device_callback_cannot_reach_current_spool() -> None:
    session = _callback_session()
    spool = _Spool()
    current_device = object()
    old_device = object()
    session._generation = 5
    session._device = current_device
    session._audio_spool = spool
    frame = CapturedFrame(
        width=0,
        height=0,
        row_bytes=0,
        pixel_format=0,
        video_bytes=b"",
        audio_bytes=b"generation-bound-pcm",
        audio_sample_frame_count=1,
        has_signal=True,
        audio_channels=2,
    )

    session._on_frame(frame, generation=4, device=old_device)
    session._on_frame(frame, generation=5, device=old_device)
    assert spool.writes == []
    assert session._stats.frames == 7

    session._on_frame(frame, generation=5, device=current_device)
    assert spool.writes == [b"generation-bound-pcm"]


def test_old_duration_timer_cannot_stop_a_new_generation() -> None:
    session = _callback_session()
    session._generation = 8
    session._completed_generations = set()
    reasons: list[str] = []
    session.stop_async = lambda *, reason: reasons.append(reason)  # type: ignore[method-assign]

    session._on_duration_elapsed(7)
    assert reasons == []

    session._on_duration_elapsed(8)
    assert reasons == ["duration"]


def test_begin_streams_does_not_reset_synchronous_callback_count() -> None:
    callback_iface = object()

    class Callback:
        def QueryInterface(self, _iface):
            return callback_iface

    class Input:
        def __init__(self, owner: DeckLinkInputDevice) -> None:
            self.owner = owner

        def SetCallback(self, _callback) -> None:
            pass

        def StartStreams(self) -> None:
            # Mirrors a driver invoking its callback before StartStreams returns.
            self.owner.frame_count += 1

    device = object.__new__(DeckLinkInputDevice)
    device._api = SimpleNamespace(IDeckLinkInputCallback=object())
    device._callback_cls = lambda _owner: Callback()
    device._callback_obj = None
    device._callback_iface = None
    device._callback_installed = False
    device._capturing = False
    device._prepared = True
    device.frame_count = 99
    device._emit_status = lambda *_args: None
    device._input = Input(device)

    device.begin_streams()

    assert device.frame_count == 1
    assert device._capturing is True
