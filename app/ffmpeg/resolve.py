"""Locate ffmpeg-ma / ffmpeg for vrecord-windows."""

from __future__ import annotations

import shutil
from pathlib import Path


def _is_runnable(path: str) -> bool:
    """True if path is an existing file or resolves on PATH."""
    if not path:
        return False
    p = Path(path)
    if p.is_file():
        return True
    # Bare names like ffmpeg-ma / ffmpeg
    return shutil.which(path) is not None


def _candidate_paths() -> list[str]:
    home = Path.home()
    return [
        "ffmpeg-ma",
        "ffmpeg-ma.exe",
        str(home / "scoop" / "apps" / "ffmpeg-ma" / "current" / "ffmpeg-ma.exe"),
        str(home / "scoop" / "shims" / "ffmpeg-ma.exe"),
        r"C:\tools\ffmpeg-ma\bin\ffmpeg-ma.exe",
        "ffmpeg",
        "ffmpeg.exe",
    ]


def resolve_ffmpeg_path(configured: str | None = None) -> str:
    """Pick a usable FFmpeg binary, preferring DeckLink-capable ffmpeg-ma.

    Search order:
      1. Configured path when it exists / is on PATH (unless bare default \"ffmpeg\")
      2. ffmpeg-ma on PATH / Scoop / C:\\tools\\ffmpeg-ma
      3. Stock ffmpeg
    """
    configured = (configured or "").strip()

    # Explicit user choice (full path or non-default name) wins when runnable.
    if configured and configured not in ("ffmpeg", "ffmpeg.exe"):
        if _is_runnable(configured):
            resolved = shutil.which(configured) if not Path(configured).is_file() else configured
            return resolved or configured

    for candidate in _candidate_paths():
        if _is_runnable(candidate):
            if Path(candidate).is_file():
                return str(Path(candidate).resolve())
            found = shutil.which(candidate)
            if found:
                return found

    # Last resort: keep configured default or "ffmpeg"
    if configured and _is_runnable(configured):
        return shutil.which(configured) or configured
    return configured or "ffmpeg"


def _companion_search_context(
    ffmpeg_path: str | None,
) -> tuple[list[Path], bool]:
    """Return likely sibling directories and whether the FFmpeg build is MA."""

    ffmpeg_path = (ffmpeg_path or "").strip()
    search_dirs: list[Path] = []
    prefer_ma = False

    if ffmpeg_path:
        ff = Path(ffmpeg_path)
        resolved = ff if ff.is_file() else Path(shutil.which(ffmpeg_path) or "")
        if resolved.is_file():
            prefer_ma = "ffmpeg-ma" in resolved.stem.lower()
            search_dirs.append(resolved.parent)
            # Follow a Scoop shim to the package's current directory as well.
            shim = resolved.with_suffix(".shim")
            if not shim.is_file() and resolved.suffix.lower() == ".exe":
                shim = Path(str(resolved)[: -len(resolved.suffix)] + ".shim")
            if shim.is_file():
                try:
                    for line in shim.read_text(encoding="utf-8", errors="replace").splitlines():
                        if line.lower().startswith("path"):
                            _, _, value = line.partition("=")
                            target = Path(value.strip().strip('"'))
                            if target.is_file():
                                prefer_ma = "ffmpeg-ma" in target.stem.lower()
                                search_dirs.insert(0, target.parent)
                            break
                except OSError:
                    pass
    return search_dirs, prefer_ma


def _resolve_companion_path(
    ffmpeg_path: str | None,
    *,
    ma_names: tuple[str, ...],
    regular_names: tuple[str, ...],
    global_candidates: tuple[str, ...],
) -> str | None:
    search_dirs, prefer_ma = _companion_search_context(ffmpeg_path)

    sibling_names = (
        (*ma_names, *regular_names)
        if prefer_ma
        else (*regular_names, *ma_names)
    )
    seen: set[str] = set()
    for directory in search_dirs:
        for name in sibling_names:
            candidate = directory / name
            key = str(candidate).lower()
            if key in seen:
                continue
            seen.add(key)
            if candidate.is_file():
                return str(candidate.resolve())

    for candidate in global_candidates:
        if Path(candidate).is_file():
            return str(Path(candidate).resolve())
        found = shutil.which(candidate)
        if found:
            return found
    return None


def resolve_ffplay_path(ffmpeg_path: str | None = None) -> str | None:
    """Locate ffplay-ma/ffplay beside FFmpeg, in Scoop, or on PATH."""

    home = Path.home()
    return _resolve_companion_path(
        ffmpeg_path,
        ma_names=("ffplay-ma.exe", "ffplay-ma"),
        regular_names=("ffplay.exe", "ffplay"),
        global_candidates=(
            "ffplay-ma",
            "ffplay-ma.exe",
            str(
                home
                / "scoop"
                / "apps"
                / "ffmpeg-ma"
                / "current"
                / "ffplay-ma.exe"
            ),
            str(home / "scoop" / "shims" / "ffplay-ma.exe"),
            r"C:\tools\ffmpeg-ma\bin\ffplay-ma.exe",
            "ffplay",
            "ffplay.exe",
        ),
    )


def resolve_ffprobe_path(ffmpeg_path: str | None = None) -> str | None:
    """Locate ffprobe-ma/ffprobe matching the configured FFmpeg when possible."""

    home = Path.home()
    return _resolve_companion_path(
        ffmpeg_path,
        ma_names=("ffprobe-ma.exe", "ffprobe-ma"),
        regular_names=("ffprobe.exe", "ffprobe"),
        global_candidates=(
            "ffprobe-ma",
            "ffprobe-ma.exe",
            str(
                home
                / "scoop"
                / "apps"
                / "ffmpeg-ma"
                / "current"
                / "ffprobe-ma.exe"
            ),
            str(home / "scoop" / "shims" / "ffprobe-ma.exe"),
            r"C:\tools\ffmpeg-ma\bin\ffprobe-ma.exe",
            "ffprobe",
            "ffprobe.exe",
        ),
    )


def build_ffplay_command(
    ffplay_path: str,
    *,
    window_title: str = "vrecord record",
) -> list[str]:
    """Upstream-style ffplay reading NUT from stdin (`-i -`)."""
    return [
        ffplay_path,
        "-hide_banner",
        "-autoexit",
        "-window_title",
        window_title,
        "-i",
        "-",
    ]


def ffmpeg_capture_label(ffmpeg_path: str, *, has_decklink: bool) -> str:
    """Short status label for the UI."""
    name = Path(ffmpeg_path).name.lower() if ffmpeg_path else "ffmpeg"
    kind = "decklink" if has_decklink else "COM capture"
    if "ffmpeg-ma" in name:
        return f"FFmpeg: ffmpeg-ma ({kind})"
    return f"FFmpeg: {name or 'ffmpeg'} ({kind})"
