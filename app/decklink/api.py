"""Load DeckLink COM typelib via comtypes (requires Desktop Video drivers)."""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any

from app.decklink.constants import CLSID_CDeckLinkIterator, DECKLINK_TYPELIB

logger = logging.getLogger(__name__)

_api: Any = None
_load_error: str | None = None

_DLL_CANDIDATES = [
    Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
    / "Blackmagic Design"
    / "Blackmagic Desktop Video"
    / "DeckLinkAPI64.dll",
    Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"))
    / "Blackmagic Design"
    / "Blackmagic Desktop Video"
    / "DeckLinkAPI.dll",
]


def get_load_error() -> str | None:
    return _load_error


def is_available() -> bool:
    try:
        get_api()
        return True
    except Exception:
        return False


def _try_get_module(source: str | Path) -> Any:
    import comtypes.client

    comtypes.client.GetModule(str(source))
    from comtypes.gen import DeckLinkAPI as api  # type: ignore

    return api


def get_api() -> Any:
    """Return generated DeckLinkAPI module, loading typelib on first use."""
    global _api, _load_error
    if _api is not None:
        return _api

    errors: list[str] = []
    # Prefer embedded typelib in the installed DeckLinkAPI DLL (reliable on Windows).
    for dll in _DLL_CANDIDATES:
        if not dll.is_file():
            continue
        try:
            _api = _try_get_module(dll)
            _load_error = None
            logger.info("Loaded DeckLink typelib from %s", dll)
            return _api
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{dll}: {exc}")

    try:
        _api = _try_get_module(DECKLINK_TYPELIB)
        _load_error = None
        return _api
    except Exception as exc:  # noqa: BLE001
        errors.append(f"typelib {DECKLINK_TYPELIB}: {exc}")

    _load_error = (
        "DeckLink COM typelib not available. Install Blackmagic Desktop Video "
        "drivers, then retry. Tried:\n- " + "\n- ".join(errors)
    )
    logger.warning(_load_error)
    raise RuntimeError(_load_error)


def create_iterator() -> Any:
    """CoCreateInstance CLSID_CDeckLinkIterator (SDK manual §2.3.1)."""
    import comtypes.client

    api = get_api()
    iterator = comtypes.client.CreateObject(CLSID_CDeckLinkIterator)
    return iterator.QueryInterface(api.IDeckLinkIterator)
