"""DeckLink input capture device (EnableVideoInput / callback / StartStreams)."""

from __future__ import annotations

import logging
from ctypes import string_at
from dataclasses import dataclass
from typing import Any, Callable, Type

from comtypes import COMObject

from app.decklink import api as decklink_api
from app.decklink.constants import DISPLAY_MODES
from app.decklink.connections import audio_label_to_flag, video_label_to_flag
from app.decklink.discovery import DeviceInfo

logger = logging.getLogger(__name__)

FrameCallback = Callable[["CapturedFrame"], None]
StatusCallback = Callable[[str], None]


@dataclass
class CapturedFrame:
    width: int
    height: int
    row_bytes: int
    pixel_format: int
    video_bytes: bytes
    audio_bytes: bytes
    audio_sample_frame_count: int
    has_signal: bool
    stream_time: int = 0
    audio_channels: int = 8
    stream_duration: int = 0
    time_scale: int = 1_000_000
    timecode_source: str = ""
    timecode: str = ""
    timecode_user_bits: str = ""
    timecode_flags: int = 0

    @property
    def has_video(self) -> bool:
        """Whether this DeckLink callback carried a readable video frame."""

        return bool(self.video_bytes)

    @property
    def has_audio(self) -> bool:
        """Whether this DeckLink callback carried readable PCM samples."""

        return bool(self.audio_bytes)

    @property
    def has_timecode(self) -> bool:
        """Whether DeckLink supplied a usable timecode for this video frame."""

        return bool(self.timecode)


class AudioInputUnavailableError(RuntimeError):
    """Raised when a caller requires DeckLink audio but it cannot be enabled."""


def _ptr_address(ptr: Any) -> int:
    if ptr is None:
        return 0
    try:
        if not bool(ptr):
            return 0
    except Exception:
        return 0
    return int(getattr(ptr, "value", ptr) or 0)


_TIMECODE_PRECEDENCE = (
    ("RP188 High Frame Rate", "bmdTimecodeRP188HighFrameRate"),
    ("RP188 VITC1", "bmdTimecodeRP188VITC1"),
    ("RP188 VITC2", "bmdTimecodeRP188VITC2"),
    ("RP188 LTC", "bmdTimecodeRP188LTC"),
    ("VITC", "bmdTimecodeVITC"),
    ("VITC Field 2", "bmdTimecodeVITCField2"),
    ("Serial", "bmdTimecodeSerial"),
)


def _decklink_frame_timing(video_frame: Any) -> tuple[int, int, int]:
    """Read stream timing using a stable microsecond time base.

    Dynamic ``comtypes`` wrappers return IDL ``[out]`` values as a tuple.  A
    few older generated wrappers expose only the first value, so this helper
    deliberately accepts either shape and falls back to an unknown duration.
    """

    time_scale = 1_000_000
    try:
        value = video_frame.GetStreamTime(time_scale)
    except Exception:
        return 0, 0, time_scale
    if isinstance(value, tuple):
        if len(value) >= 2:
            return int(value[0]), int(value[1]), time_scale
        if value:
            return int(value[0]), 0, time_scale
    try:
        return int(value), 0, time_scale
    except (TypeError, ValueError):
        return 0, 0, time_scale


def _decklink_frame_timecode(
    video_frame: Any, api: Any
) -> tuple[str, str, str, int]:
    """Return the first valid RP188/VITC/LTC/serial timecode on a frame."""

    for source, constant_name in _TIMECODE_PRECEDENCE:
        timecode_format = getattr(api, constant_name, None)
        if timecode_format is None:
            continue
        try:
            timecode = video_frame.GetTimecode(timecode_format)
        except Exception:
            continue
        if timecode is None:
            continue
        try:
            if not bool(timecode):
                continue
        except Exception:
            pass

        value = ""
        try:
            value = str(timecode.GetString() or "").strip()
        except Exception:
            try:
                components = timecode.GetComponents()
                if isinstance(components, tuple) and len(components) >= 4:
                    value = "%02d:%02d:%02d:%02d" % tuple(
                        int(component) for component in components[:4]
                    )
            except Exception:
                value = ""
        if not value:
            continue

        try:
            flags = int(timecode.GetFlags())
        except Exception:
            flags = 0
        try:
            drop_flag = int(getattr(api, "bmdTimecodeIsDropFrame"))
        except Exception:
            drop_flag = 1
        if flags & drop_flag and ";" not in value:
            head, separator, tail = value.rpartition(":")
            if separator:
                value = f"{head};{tail}"

        user_bits = ""
        try:
            raw_user_bits = timecode.GetTimecodeUserBits()
            if isinstance(raw_user_bits, tuple):
                raw_user_bits = raw_user_bits[0] if raw_user_bits else None
            if raw_user_bits is not None:
                user_bits = f"{int(raw_user_bits) & 0xFFFFFFFF:08X}"
        except Exception:
            pass
        return source, value, user_bits, flags
    return "", "", "", 0


def _make_callback_class(api: Any) -> Type[COMObject]:
    """Build COM callback class after typelib load (metaclass needs interfaces at class creation)."""

    class InputCallback(COMObject):
        _com_interfaces_ = [api.IDeckLinkInputCallback]

        def __init__(self, owner: "DeckLinkInputDevice") -> None:
            self._owner = owner
            super().__init__()

        def VideoInputFormatChanged(
            self,
            this: Any,
            notificationEvents: int,
            newDisplayMode: Any,
            detectedSignalFlags: int,
        ) -> int:
            self._owner._on_format_changed(
                int(notificationEvents), newDisplayMode, int(detectedSignalFlags)
            )
            return 0

        def VideoInputFrameArrived(
            self,
            this: Any,
            videoFrame: Any,
            audioPacket: Any,
        ) -> int:
            self._owner._on_frame_arrived(videoFrame, audioPacket)
            return 0

    return InputCallback


class DeckLinkInputDevice:
    """Wraps IDeckLinkInput for capture sessions."""

    def __init__(self, device: DeviceInfo) -> None:
        self.device = device
        self._api = decklink_api.get_api()
        self._deck_link = device.deck_link
        self._input = self._deck_link.QueryInterface(self._api.IDeckLinkInput)
        self._config = self._deck_link.QueryInterface(self._api.IDeckLinkConfiguration)
        self._callback_cls = _make_callback_class(self._api)
        self._callback_obj: Any = None
        self._callback_iface: Any = None
        self._callback_installed = False
        self._capturing = False
        self._frame_callback: FrameCallback | None = None
        self._status_callback: StatusCallback | None = None
        self._pixel_format = int(self._api.bmdFormat8BitYUV)
        self._requested_pixel_format = self._pixel_format
        self._mode_id = 0
        self._width = 720
        self._height = 486
        self._apply_detected = True
        self._freeze_format = False
        self._audio_channels = 8
        self._audio_sample_bytes = 4  # 32-bit PCM by default
        self._audio_enable_error: str | None = None
        self._require_audio = False
        self.audio_enabled = False
        self.frame_count = 0
        self._last_has_signal = False
        self._prepared = False

    @property
    def audio_channel_count(self) -> int:
        return self._audio_channels

    @property
    def audio_sample_bytes(self) -> int:
        return self._audio_sample_bytes

    @property
    def audio_ffmpeg_fmt(self) -> str:
        return "s16le" if self._audio_sample_bytes == 2 else "s32le"

    @property
    def audio_enable_error(self) -> str | None:
        """Last audio-enable failure, suitable for a pre-stream record error."""

        return self._audio_enable_error

    @property
    def is_capturing(self) -> bool:
        return self._capturing

    def set_frame_callback(self, callback: FrameCallback | None) -> None:
        self._frame_callback = callback

    def set_status_callback(self, callback: StatusCallback | None) -> None:
        self._status_callback = callback

    def set_freeze_format(self, freeze: bool) -> None:
        """When True, ignore detected mode changes (required while recording)."""
        self._freeze_format = freeze

    def _emit_status(self, message: str) -> None:
        if self._status_callback:
            self._status_callback(message)

    def _enable_audio(self, audio_channels: int = 8) -> bool:
        """Enable DeckLink audio; returns True on success."""
        self.audio_enabled = False
        self._audio_enable_error = None
        self._audio_sample_bytes = 4
        sample_rate = int(self._api.bmdAudioSampleRate48kHz)
        sample_type = int(self._api.bmdAudioSampleType32bitInteger)
        errors: list[str] = []
        channel_attempts = tuple(dict.fromkeys((audio_channels, 8, 2)))
        for channels in channel_attempts:
            try:
                self._input.EnableAudioInput(sample_rate, sample_type, int(channels))
                self._audio_channels = channels
                self._audio_sample_bytes = 4
                self.audio_enabled = True
                logger.info(
                    "EnableAudioInput ok: rate=%s type=%s ch=%s",
                    sample_rate,
                    sample_type,
                    channels,
                )
                return True
            except Exception as exc:
                errors.append(f"32-bit/{channels}ch: {exc}")
                logger.debug(
                    "EnableAudioInput(rate=%s, type=%s, ch=%s) failed: %s",
                    sample_rate,
                    sample_type,
                    channels,
                    exc,
                )
        sample_type_16 = int(self._api.bmdAudioSampleType16bitInteger)
        for channels in (8, 2):
            try:
                self._input.EnableAudioInput(
                    sample_rate, sample_type_16, int(channels)
                )
                self._audio_channels = channels
                self._audio_sample_bytes = 2
                self.audio_enabled = True
                logger.info(
                    "EnableAudioInput ok (16-bit): rate=%s ch=%s",
                    sample_rate,
                    channels,
                )
                return True
            except Exception as exc:
                errors.append(f"16-bit/{channels}ch: {exc}")
                logger.debug("EnableAudioInput 16-bit ch=%s failed: %s", channels, exc)
        detail = errors[-1] if errors else "driver returned no usable audio mode"
        self._audio_enable_error = f"DeckLink audio input could not be enabled ({detail})"
        return False

    def configure_connections(self, video_label: str, audio_label: str) -> None:
        self._config.SetInt(
            self._api.bmdDeckLinkConfigVideoInputConnection,
            video_label_to_flag(video_label),
        )
        try:
            self._config.SetInt(
                self._api.bmdDeckLinkConfigAudioInputConnection,
                audio_label_to_flag(audio_label),
            )
        except Exception as exc:
            message = (
                f"Could not select DeckLink audio input {audio_label!r}: {exc}"
            )
            self._audio_enable_error = message
            if self._require_audio:
                self._prepared = False
                raise AudioInputUnavailableError(message) from exc
            logger.warning("%s", message)

    def prepare_input(
        self,
        *,
        display_mode_label: str,
        bit_depth: str,
        video_connection: str,
        audio_connection: str,
        enable_format_detection: bool = True,
        audio_channels: int = 8,
        require_audio: bool = False,
    ) -> bool:
        """Enable video/audio I/O without starting streams.

        Returns whether audio was enabled.  Passthrough callers may accept a
        ``False`` result and continue video-only.  Record callers can pass
        ``require_audio=True`` to fail before ``StartStreams`` and before an
        encoder is fed incomplete media.
        """
        if self._capturing:
            raise RuntimeError("Already capturing")

        mode_id, width, height, *_ = DISPLAY_MODES[display_mode_label]
        self._mode_id = int(mode_id)
        self._width = width
        self._height = height
        self._audio_channels = audio_channels
        self._pixel_format = (
            int(self._api.bmdFormat10BitYUV)
            if bit_depth.startswith("10")
            else int(self._api.bmdFormat8BitYUV)
        )
        self._requested_pixel_format = self._pixel_format
        self._apply_detected = (
            enable_format_detection and self.device.supports_format_detection
        )
        self._freeze_format = False
        self._require_audio = require_audio
        self._audio_enable_error = None
        self._prepared = False

        self.configure_connections(video_connection, audio_connection)

        flags = int(self._api.bmdVideoInputFlagDefault)
        if self._apply_detected:
            flags |= int(self._api.bmdVideoInputEnableFormatDetection)

        self._input.EnableVideoInput(self._mode_id, self._pixel_format, flags)

        audio_enabled = self._enable_audio(audio_channels)
        if not audio_enabled:
            message = self._audio_enable_error or "DeckLink audio input could not be enabled"
            if require_audio:
                try:
                    self._input.DisableVideoInput()
                except Exception:
                    pass
                self._prepared = False
                self._emit_status(f"Error: {message}")
                raise AudioInputUnavailableError(message)
            self._emit_status(f"Warning: {message} (video only)")
        self._prepared = True
        return audio_enabled

    def begin_streams(self) -> None:
        """Set callback and StartStreams after encoder is ready."""
        if self._capturing:
            raise RuntimeError("Already capturing")
        if not getattr(self, "_prepared", False):
            raise RuntimeError("Call prepare_input() before begin_streams()")

        self._callback_obj = self._callback_cls(self)
        self._callback_iface = self._callback_obj.QueryInterface(
            self._api.IDeckLinkInputCallback
        )
        # Some drivers synchronously deliver callbacks from StartStreams.
        # Reset before installing/starting so those frames remain counted.
        self.frame_count = 0
        self._input.SetCallback(self._callback_iface)
        self._callback_installed = True
        self._input.StartStreams()

        self._capturing = True
        self._emit_status("Capturing")

    def start_capture(
        self,
        *,
        display_mode_label: str,
        bit_depth: str,
        video_connection: str,
        audio_connection: str,
        enable_format_detection: bool = True,
        audio_channels: int = 8,
        require_audio: bool = False,
    ) -> bool:
        audio_enabled = self.prepare_input(
            display_mode_label=display_mode_label,
            bit_depth=bit_depth,
            video_connection=video_connection,
            audio_connection=audio_connection,
            enable_format_detection=enable_format_detection,
            audio_channels=audio_channels,
            require_audio=require_audio,
        )
        self.begin_streams()
        return audio_enabled

    def stop_capture(self) -> None:
        callback_installed = getattr(self, "_callback_installed", False)
        was_active = (
            self._capturing
            or getattr(self, "_prepared", False)
            or callback_installed
        )
        if not was_active:
            return
        if self._capturing or callback_installed:
            try:
                self._input.StopStreams()
            except Exception as exc:
                logger.debug("StopStreams: %s", exc)
        if callback_installed or getattr(self, "_callback_iface", None) is not None:
            try:
                self._input.SetCallback(None)
            except Exception:
                pass
        if self.audio_enabled:
            try:
                self._input.DisableAudioInput()
            except Exception:
                pass
        try:
            self._input.DisableVideoInput()
        except Exception as exc:
            logger.debug("DisableVideoInput: %s", exc)
        self._callback_iface = None
        self._callback_obj = None
        self._callback_installed = False
        self._capturing = False
        self._prepared = False
        self.audio_enabled = False
        self._require_audio = False
        self._emit_status("Stopped")

    def _on_format_changed(
        self, notification_events: int, new_display_mode: Any, detected_flags: int
    ) -> None:
        if not self._apply_detected:
            return
        try:
            mode_id = int(new_display_mode.GetDisplayMode())
            width = int(new_display_mode.GetWidth())
            height = int(new_display_mode.GetHeight())
        except Exception as exc:
            logger.warning("Format change metadata failed: %s", exc)
            return

        pixel_format = self._pixel_format
        try:
            colorspace_changed = int(self._api.bmdVideoInputColorspaceChanged)
            display_changed = int(self._api.bmdVideoInputDisplayModeChanged)
        except Exception:
            colorspace_changed = 0
            display_changed = 0xFFFFFFFF

        if notification_events & colorspace_changed:
            try:
                rgb = int(self._api.bmdDetectedVideoInputRGB444)
                yuv = int(self._api.bmdDetectedVideoInputYCbCr422)
                if detected_flags & rgb:
                    pixel_format = int(self._api.bmdFormat8BitBGRA)
                elif detected_flags & yuv:
                    pixel_format = self._requested_pixel_format
            except Exception:
                pass

        mode_changed = bool(notification_events & display_changed) and (
            mode_id != self._mode_id
        )
        pix_changed = pixel_format != self._pixel_format
        if not mode_changed and not pix_changed:
            logger.debug(
                "Ignoring format event (no mode/pixel change) %08x %sx%s flags=%s",
                mode_id,
                width,
                height,
                notification_events,
            )
            return

        if self._freeze_format:
            self._emit_status(
                f"Ignored format change {mode_id:08x} {width}x{height} (recording)"
            )
            return

        try:
            self._emit_status(f"Format changed -> {mode_id:08x} {width}x{height}")
            self._input.StopStreams()
            try:
                self._input.FlushStreams()
            except Exception:
                pass
            flags = int(self._api.bmdVideoInputEnableFormatDetection)
            self._input.EnableVideoInput(mode_id, pixel_format, flags)
            # EnableVideoInput can clear audio; restore it.
            if not self._enable_audio(self._audio_channels):
                level = "Error" if self._require_audio else "Warning"
                detail = self._audio_enable_error or "audio re-enable failed"
                self._emit_status(f"{level}: {detail} after format change")
            self._input.StartStreams()
            self._mode_id = mode_id
            self._width = width
            self._height = height
            self._pixel_format = pixel_format
        except Exception as exc:
            logger.warning("Format change handling failed: %s", exc)
            self._emit_status(f"Format change error: {exc}")

    def _on_frame_arrived(self, video_frame: Any, audio_packet: Any) -> None:
        try:
            has_video_packet = video_frame is not None and bool(video_frame)
        except Exception:
            has_video_packet = False
        try:
            has_audio_packet = audio_packet is not None and bool(audio_packet)
        except Exception:
            has_audio_packet = False

        if not has_video_packet and not has_audio_packet:
            return

        width = 0
        height = 0
        row_bytes = 0
        pix = 0
        video_bytes = b""
        has_signal = getattr(self, "_last_has_signal", False)
        stream_time = 0
        stream_duration = 0
        time_scale = 1_000_000
        timecode_source = ""
        timecode_value = ""
        timecode_user_bits = ""
        timecode_flags = 0

        if has_video_packet:
            try:
                flags = int(video_frame.GetFlags())
            except Exception:
                flags = 0
            no_input = int(self._api.bmdFrameHasNoInputSource) & 0xFFFFFFFF
            has_signal = not bool((flags & 0xFFFFFFFF) & no_input)
            self._last_has_signal = has_signal

            try:
                width = int(video_frame.GetWidth())
                height = int(video_frame.GetHeight())
                row_bytes = int(video_frame.GetRowBytes())
                pix = int(video_frame.GetPixelFormat())
            except Exception as exc:
                logger.debug("Frame metadata error: %s", exc)
                has_video_packet = False

        if has_video_packet:
            stream_time, stream_duration, time_scale = _decklink_frame_timing(
                video_frame
            )
            (
                timecode_source,
                timecode_value,
                timecode_user_bits,
                timecode_flags,
            ) = _decklink_frame_timecode(video_frame, self._api)

        if has_video_packet:
            try:
                buffer_iface = video_frame.QueryInterface(
                    self._api.IDeckLinkVideoBuffer
                )
                try:
                    buffer_iface.StartAccess(self._api.bmdBufferAccessRead)
                except Exception:
                    pass
                try:
                    ptr = buffer_iface.GetBytes()
                    address = int(ptr) if isinstance(ptr, int) else _ptr_address(ptr)
                    size = row_bytes * height
                    if address and size > 0:
                        video_bytes = string_at(address, size)
                finally:
                    try:
                        buffer_iface.EndAccess(self._api.bmdBufferAccessRead)
                    except Exception:
                        pass
            except Exception as exc:
                # Audio and video are delivered independently by the DeckLink
                # callback.  A bad/missing video buffer must not discard PCM
                # that arrived in the same callback.
                logger.debug("Video buffer read failed: %s", exc)

        audio_bytes = b""
        sample_frames = 0
        if has_audio_packet:
            try:
                sample_frames = int(audio_packet.GetSampleFrameCount())
                aptr = audio_packet.GetBytes()
                address = int(aptr) if isinstance(aptr, int) else _ptr_address(aptr)
                asize = sample_frames * self._audio_channels * self._audio_sample_bytes
                if address and asize > 0:
                    audio_bytes = string_at(address, asize)
            except Exception as exc:
                logger.debug("Audio packet read failed: %s", exc)

        if not video_bytes and not audio_bytes and sample_frames <= 0:
            return

        if video_bytes:
            self.frame_count += 1
        frame = CapturedFrame(
            width=width,
            height=height,
            row_bytes=row_bytes,
            pixel_format=pix,
            video_bytes=video_bytes,
            audio_bytes=audio_bytes,
            audio_sample_frame_count=sample_frames,
            has_signal=has_signal,
            stream_time=stream_time,
            audio_channels=self._audio_channels,
            stream_duration=stream_duration,
            time_scale=time_scale,
            timecode_source=timecode_source,
            timecode=timecode_value,
            timecode_user_bits=timecode_user_bits,
            timecode_flags=timecode_flags,
        )
        cb = self._frame_callback
        if cb:
            try:
                cb(frame)
            except Exception as exc:
                logger.debug("Frame callback error: %s", exc)
