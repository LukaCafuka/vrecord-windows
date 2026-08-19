from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import patch

from app.decklink.connections import (
    audio_connections_for_mask,
    video_connections_for_mask,
)
from app.decklink.constants import (
    bmdAudioConnectionAnalog,
    bmdAudioConnectionEmbedded,
    bmdDeviceSupportsCapture,
    bmdVideoConnectionComponent,
    bmdVideoConnectionSDI,
)
from app.decklink.discovery import DeviceInfo, list_devices
from app.decklink.input_device import (
    AudioInputUnavailableError,
    DeckLinkInputDevice,
)


class _Attributes:
    def __init__(self, values: dict[int, int], flags: dict[int, bool]) -> None:
        self.values = values
        self.flags = flags

    def GetInt(self, key: int) -> int:
        return self.values[key]

    def GetFlag(self, key: int) -> bool:
        return self.flags[key]


class _DeckLink:
    def __init__(self, name: str, attrs: _Attributes, profile_iface: object) -> None:
        self.name = name
        self.attrs = attrs
        self.profile_iface = profile_iface

    def __bool__(self) -> bool:
        return True

    def GetDisplayName(self) -> str:
        return self.name

    def GetModelName(self) -> str:
        return f"{self.name} model"

    def QueryInterface(self, iface: object) -> object:
        if iface is self.profile_iface:
            return self.attrs
        return object()


class _Iterator:
    def __init__(self, devices: list[_DeckLink]) -> None:
        self.devices = iter(devices)

    def Next(self) -> _DeckLink | None:
        return next(self.devices, None)


class _AudioFailInput:
    def __init__(self) -> None:
        self.video_disabled = False

    def EnableVideoInput(self, *_args: object) -> None:
        pass

    def EnableAudioInput(self, *_args: object) -> None:
        raise RuntimeError("no audio")

    def DisableVideoInput(self) -> None:
        self.video_disabled = True


def _audio_fail_device() -> tuple[DeckLinkInputDevice, _AudioFailInput]:
    api = SimpleNamespace(
        bmdFormat10BitYUV=1,
        bmdFormat8BitYUV=2,
        bmdVideoInputFlagDefault=0,
        bmdVideoInputEnableFormatDetection=1,
        bmdAudioSampleRate48kHz=48000,
        bmdAudioSampleType32bitInteger=32,
        bmdAudioSampleType16bitInteger=16,
    )
    input_api = _AudioFailInput()
    device = object.__new__(DeckLinkInputDevice)
    device._api = api
    device._input = input_api
    device.device = SimpleNamespace(supports_format_detection=False)
    device._capturing = False
    device._prepared = False
    device._pixel_format = api.bmdFormat8BitYUV
    device._requested_pixel_format = device._pixel_format
    device._apply_detected = False
    device._freeze_format = False
    device._require_audio = False
    device._audio_channels = 8
    device._audio_sample_bytes = 4
    device._audio_enable_error = None
    device.audio_enabled = False
    device.configure_connections = lambda *_args: None
    device._emit_status = lambda *_args: None
    return device, input_api


class DeckLinkCapabilityTests(unittest.TestCase):
    def test_connection_masks_preserve_declared_choice_order(self) -> None:
        video = video_connections_for_mask(
            bmdVideoConnectionSDI | bmdVideoConnectionComponent
        )
        audio = audio_connections_for_mask(
            bmdAudioConnectionEmbedded | bmdAudioConnectionAnalog
        )
        self.assertEqual([label for label, _ in video], ["SDI", "Component"])
        self.assertEqual([label for label, _ in audio], ["SDI Embedded", "Analog"])

    def test_discovery_keeps_iterator_index_and_audio_capability_mask(self) -> None:
        profile_iface = object()
        api = SimpleNamespace(
            IDeckLinkProfileAttributes=profile_iface,
            IDeckLinkInput=object(),
            BMDDeckLinkVideoIOSupport=1,
            BMDDeckLinkSupportsInputFormatDetection=2,
            BMDDeckLinkVideoInputConnections=3,
            BMDDeckLinkAudioInputConnections=4,
        )
        non_capture = _DeckLink(
            "Output only",
            _Attributes({1: 0, 3: 0, 4: 0}, {2: False}),
            profile_iface,
        )
        capture = _DeckLink(
            "DeckLink Studio 4K",
            _Attributes(
                {
                    1: bmdDeviceSupportsCapture,
                    3: bmdVideoConnectionComponent,
                    4: bmdAudioConnectionAnalog,
                },
                {2: True},
            ),
            profile_iface,
        )
        iterator = _Iterator([non_capture, capture])
        with (
            patch("app.decklink.discovery.decklink_api.create_iterator", return_value=iterator),
            patch("app.decklink.discovery.decklink_api.get_api", return_value=api),
        ):
            devices = list_devices()

        self.assertEqual(len(devices), 1)
        self.assertEqual(devices[0].index, 1)
        self.assertEqual(devices[0].available_video_connections, bmdVideoConnectionComponent)
        self.assertEqual(devices[0].available_audio_connections, bmdAudioConnectionAnalog)

    def test_device_info_positional_shape_remains_backward_compatible(self) -> None:
        link = object()
        info = DeviceInfo(3, "Display", "Model", True, 7, link)
        self.assertIs(info.deck_link, link)
        self.assertEqual(info.available_audio_connections, 0)

    def test_required_audio_fails_before_streams(self) -> None:
        device, input_api = _audio_fail_device()

        with self.assertRaises(AudioInputUnavailableError):
            device.prepare_input(
                display_mode_label="PAL",
                bit_depth="8 bit",
                video_connection="Component",
                audio_connection="Analog",
                require_audio=True,
            )

        self.assertFalse(device._prepared)
        self.assertTrue(input_api.video_disabled)
        self.assertIn("could not be enabled", device.audio_enable_error or "")

    def test_passthrough_can_observe_audio_failure_and_continue_video_only(self) -> None:
        device, input_api = _audio_fail_device()
        audio_enabled = device.prepare_input(
            display_mode_label="PAL",
            bit_depth="8 bit",
            video_connection="Component",
            audio_connection="Analog",
        )

        self.assertFalse(audio_enabled)
        self.assertTrue(device._prepared)
        self.assertFalse(input_api.video_disabled)
        self.assertFalse(device.audio_enabled)


if __name__ == "__main__":
    unittest.main()
