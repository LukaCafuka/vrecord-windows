"""Enumerate DeckLink devices (IDeckLinkIterator)."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from comtypes import COMError

from app.decklink import api as decklink_api
from app.decklink.constants import (
    BMDDeckLinkAudioInputConnections,
    BMDDeckLinkVideoInputConnections,
    bmdDeviceSupportsCapture,
)

logger = logging.getLogger(__name__)


@dataclass
class DeviceInfo:
    index: int
    display_name: str
    model_name: str
    supports_format_detection: bool
    available_video_connections: int
    deck_link: Any  # IDeckLink COM pointer
    # Keep this after deck_link so existing positional construction remains valid.
    available_audio_connections: int = 0


def _bstr_to_str(value: Any) -> str:
    if value is None:
        return ""
    return str(value)


def _attr_int(attrs: Any, attr_id: Any, default: int = 0) -> int:
    try:
        result = attrs.GetInt(attr_id)
        if isinstance(result, tuple):
            return int(result[0])
        return int(result)
    except Exception as exc:
        logger.debug("GetInt(%s) failed: %s", attr_id, exc)
        return default


def _attr_flag(attrs: Any, attr_id: Any, default: bool = False) -> bool:
    try:
        result = attrs.GetFlag(attr_id)
        if isinstance(result, tuple):
            return bool(result[0])
        return bool(result)
    except Exception as exc:
        logger.debug("GetFlag(%s) failed: %s", attr_id, exc)
        return default


def list_devices() -> list[DeviceInfo]:
    """Return capture-capable DeckLink devices."""
    try:
        iterator = decklink_api.create_iterator()
    except RuntimeError:
        return []

    api = decklink_api.get_api()
    devices: list[DeviceInfo] = []
    index = 0
    while True:
        try:
            deck_link = iterator.Next()
        except COMError:
            break
        except Exception:
            break
        if deck_link is None:
            break
        # comtypes may return a NULL POINTER object instead of None at end-of-list
        try:
            if not bool(deck_link):
                break
        except Exception:
            break

        try:
            display_name = _bstr_to_str(deck_link.GetDisplayName())
        except ValueError:
            break
        except Exception:
            display_name = f"DeckLink {index}"
        try:
            model_name = _bstr_to_str(deck_link.GetModelName())
        except Exception:
            model_name = display_name

        supports_capture = False
        supports_format_detection = False
        available_video_connections = 0
        available_audio_connections = 0
        try:
            attrs = deck_link.QueryInterface(api.IDeckLinkProfileAttributes)
            io_support = _attr_int(attrs, api.BMDDeckLinkVideoIOSupport, 0)
            supports_capture = bool(io_support & bmdDeviceSupportsCapture)
            supports_format_detection = _attr_flag(
                attrs, api.BMDDeckLinkSupportsInputFormatDetection, False
            )
            available_video_connections = _attr_int(
                attrs,
                getattr(
                    api,
                    "BMDDeckLinkVideoInputConnections",
                    BMDDeckLinkVideoInputConnections,
                ),
                0,
            )
            available_audio_connections = _attr_int(
                attrs,
                getattr(
                    api,
                    "BMDDeckLinkAudioInputConnections",
                    BMDDeckLinkAudioInputConnections,
                ),
                0,
            )
        except Exception as exc:
            logger.debug("Attribute query failed for %s: %s", display_name, exc)
            try:
                deck_link.QueryInterface(api.IDeckLinkInput)
                supports_capture = True
            except Exception:
                supports_capture = False

        if supports_capture:
            devices.append(
                DeviceInfo(
                    index=index,
                    display_name=display_name,
                    model_name=model_name,
                    supports_format_detection=supports_format_detection,
                    available_video_connections=available_video_connections,
                    deck_link=deck_link,
                    available_audio_connections=available_audio_connections,
                )
            )
        index += 1

    return devices


def find_device_by_name(name: str) -> DeviceInfo | None:
    for device in list_devices():
        if device.display_name == name or device.model_name == name:
            return device
    return None


def find_device_by_index(index: int) -> DeviceInfo | None:
    """Find a device by its stable DeckLink iterator index."""

    for device in list_devices():
        if device.index == index:
            return device
    return None
