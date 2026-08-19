"""Video/audio connection helpers."""

from __future__ import annotations

from app.decklink.constants import AUDIO_CONNECTIONS, VIDEO_CONNECTIONS


def _connections_for_mask(
    connections: list[tuple[str, int]], available_mask: int
) -> list[tuple[str, int]]:
    """Return supported choices in the stable order used by the UI.

    Some older DeckLink drivers do not expose a capability mask.  A zero or
    otherwise unavailable mask therefore keeps the historical behavior of
    offering every known connection rather than presenting an empty list.
    """

    if available_mask <= 0:
        return list(connections)
    return [(label, flag) for label, flag in connections if available_mask & flag]


def video_connections_for_mask(available_mask: int) -> list[tuple[str, int]]:
    return _connections_for_mask(VIDEO_CONNECTIONS, available_mask)


def audio_connections_for_mask(available_mask: int) -> list[tuple[str, int]]:
    return _connections_for_mask(AUDIO_CONNECTIONS, available_mask)


def audio_connections_available(available_mask: int = 0) -> list[tuple[str, int]]:
    """Backward-compatible alias for callers that previously had no mask."""

    return audio_connections_for_mask(available_mask)


def connection_label_to_flag(label: str, table: list[tuple[str, int]]) -> int:
    for name, flag in table:
        if name == label:
            return flag
    raise KeyError(label)


def video_label_to_flag(label: str) -> int:
    return connection_label_to_flag(label, VIDEO_CONNECTIONS)


def audio_label_to_flag(label: str) -> int:
    return connection_label_to_flag(label, AUDIO_CONNECTIONS)
