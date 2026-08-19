"""Small, platform-neutral helpers for child-process return codes."""

from __future__ import annotations


def normalize_windows_returncode(code: int | None) -> int | None:
    """Interpret a Windows DWORD process status as a signed 32-bit value.

    ``subprocess`` can expose native Windows statuses such as ``0xFFFFFFEA`` as
    the unsigned decimal value ``4294967274``.  FFmpeg reports the same status
    as ``-22`` on POSIX, and the signed form is considerably more useful in
    diagnostics.  Already-signed values and values outside a DWORD are left
    unchanged.
    """

    if code is None:
        return None
    if 0x80000000 <= code <= 0xFFFFFFFF:
        return code - 0x100000000
    return code
