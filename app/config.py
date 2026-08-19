"""Application configuration persistence (~/.vrecord-windows.json)."""

from __future__ import annotations

import json
import math
import os
import tempfile
import unicodedata
from dataclasses import asdict, dataclass, fields
from enum import Enum
from pathlib import Path
from typing import Any, Mapping

from app.decklink.constants import (
    AUDIO_CONNECTIONS,
    AUDIO_MAPPINGS,
    DISPLAY_MODES,
    VIDEO_CONNECTIONS,
)
from app.ffmpeg.command_builder import AUDIO_CODECS, CONTAINERS, VIDEO_CODECS


CONFIG_PATH = Path.home() / ".vrecord-windows.json"


class QCToolsMode(str, Enum):
    OFF = "off"
    CONCURRENT = "concurrent"
    AFTER_RECORDING = "after_recording"


class PlaybackView(str, Enum):
    OFF = "Off"
    UNFILTERED = "Unfiltered"
    VISUAL = "Visual"
    AUDIO_VIDEO = "Audio + Video"
    VISUAL_NUMERICAL = "Visual + Numerical"
    COLOR_MATRIX = "Color Matrix"
    BIT_PLANES = "Bit Planes"


class ScopeSignalRange(str, Enum):
    BROADCAST = "Broadcast Range"
    FULL = "Full Range"


class WaveformScale(str, Enum):
    DIGITAL = "digital"
    MILLIVOLTS = "millivolts"
    IRE = "ire"


MAX_TECHNICIAN_LENGTH = 200


def validate_technician(value: str) -> str:
    """Return normalized technician text or reject unsafe log/VTT content."""
    if not isinstance(value, str):
        raise ValueError("technician must be text")
    normalized = value.strip()
    if len(normalized) > MAX_TECHNICIAN_LENGTH:
        raise ValueError(
            f"technician must be at most {MAX_TECHNICIAN_LENGTH} characters"
        )
    if any(unicodedata.category(character) == "Cc" for character in normalized):
        raise ValueError("technician cannot contain control characters or newlines")
    if "-->" in normalized:
        raise ValueError("technician cannot contain the WebVTT cue token '-->'")
    return normalized


@dataclass
class AppConfig:
    device_name: str = ""
    video_connection: str = "SDI"
    audio_connection: str = "SDI Embedded"
    display_mode: str = "NTSC"
    bit_depth: str = "8 bit"
    aspect_ratio: str = "4/3"
    container: str = "Matroska"
    video_codec: str = "FFV1 version 3"
    audio_codec: str = "24-bit PCM"
    audio_mapping: str = "1 Stereo Track (From Channels 1 & 2)"
    output_dir: str = str(Path.home() / "Videos" / "vrecord")
    log_dir: str = ""
    identifier: str = ""
    prefix: str = ""
    duration_seconds: float = 0.0
    ffmpeg_path: str = "ffmpeg"
    enable_format_detection: bool = True
    frame_md5: bool = True
    qctools_mode: QCToolsMode = QCToolsMode.OFF
    access_mp4: bool = False
    timecode_vtt: bool = False
    embed_logs: bool = False
    technician: str = ""
    recording_view: PlaybackView = PlaybackView.UNFILTERED
    passthrough_view: PlaybackView = PlaybackView.UNFILTERED
    monitor_audio: bool = True
    scope_signal_range: ScopeSignalRange = ScopeSignalRange.BROADCAST
    waveform_scale: WaveformScale = WaveformScale.DIGITAL

    def resolved_log_dir(self) -> Path:
        if self.log_dir:
            return Path(self.log_dir)
        return Path(self.output_dir)


_STRING_FIELDS = {
    "device_name",
    "output_dir",
    "log_dir",
    "identifier",
    "prefix",
    "ffmpeg_path",
}

_ENUM_FIELDS: dict[str, tuple[str, ...]] = {
    "video_connection": tuple(label for label, _ in VIDEO_CONNECTIONS),
    "audio_connection": tuple(label for label, _ in AUDIO_CONNECTIONS),
    "display_mode": tuple(DISPLAY_MODES),
    "bit_depth": ("8 bit", "10 bit"),
    "aspect_ratio": ("4/3", "16/9"),
    "container": tuple(CONTAINERS),
    "video_codec": tuple(VIDEO_CODECS),
    "audio_codec": tuple(AUDIO_CODECS),
    "audio_mapping": tuple(AUDIO_MAPPINGS),
}

_TYPED_ENUM_FIELDS: dict[str, type[Enum]] = {
    "qctools_mode": QCToolsMode,
    "recording_view": PlaybackView,
    "passthrough_view": PlaybackView,
    "scope_signal_range": ScopeSignalRange,
    "waveform_scale": WaveformScale,
}

_BOOL_FIELDS = {
    "enable_format_detection",
    "frame_md5",
    "access_mp4",
    "timecode_vtt",
    "embed_logs",
    "monitor_audio",
}

_AUDIO_MAPPING_ALIASES = {
    "2 Stereo Tracks (From Channels 1 & 2 and Channels 3 & 4)":
        "2 Stereo Tracks (Channels 1 & 2 + 3 & 4)",
    "2 Stereo Tracks (Channels 1 & 2 -> 1st Track Stereo, Channels 3 & 4 -> 2nd Track Stereo)":
        "2 Stereo Tracks (Channels 1 & 2 + 3 & 4)",
}

_QCTOOLS_ALIASES = {
    "no": QCToolsMode.OFF,
    "false": QCToolsMode.OFF,
    "yes": QCToolsMode.AFTER_RECORDING,
    "true": QCToolsMode.AFTER_RECORDING,
    "yes, after recording": QCToolsMode.AFTER_RECORDING,
    "after": QCToolsMode.AFTER_RECORDING,
    "yes, concurrent with recording": QCToolsMode.CONCURRENT,
}

_PLAYBACK_ALIASES = {
    "off": PlaybackView.OFF,
    "none": PlaybackView.OFF,
    "unfiltered": PlaybackView.UNFILTERED,
    "visual": PlaybackView.VISUAL,
    "audio + video": PlaybackView.AUDIO_VIDEO,
    "visual + numerical": PlaybackView.VISUAL_NUMERICAL,
    "color matrix": PlaybackView.COLOR_MATRIX,
    "bit planes": PlaybackView.BIT_PLANES,
}


def _coerce_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "on"}:
            return True
        if normalized in {"0", "false", "no", "off"}:
            return False
    return default


def _coerce_duration(value: Any, default: float) -> float:
    if isinstance(value, bool):
        return default
    try:
        duration = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(duration) or duration < 0:
        return default
    return duration


def normalize_config_data(data: Mapping[str, Any]) -> dict[str, Any]:
    """Return known, type-safe configuration values with legacy migration.

    Invalid persisted values fall back field-by-field instead of making startup
    fail.  The removed ``auto_detect_format`` key is honored only when the
    current ``enable_format_detection`` key is absent.
    """
    defaults = AppConfig()
    source = dict(data)
    if (
        "enable_format_detection" not in source
        and "auto_detect_format" in source
    ):
        source["enable_format_detection"] = source["auto_detect_format"]

    legacy_bool_keys = {
        "access_mp4": ("mp4_choice", "generate_access_mp4"),
        "timecode_vtt": ("timecode_sidecars", "timecode_vtt_choice"),
        "embed_logs": ("embed_logs_choice",),
    }
    for current, aliases in legacy_bool_keys.items():
        if current not in source:
            for alias in aliases:
                if alias in source:
                    source[current] = source[alias]
                    break

    if "technician" not in source:
        for alias in ("operator", "technician_name", "TECHNICIAN"):
            if alias in source:
                source["technician"] = source[alias]
                break

    if "qctools_mode" not in source:
        for alias in ("qctools_xml", "qctools_choice"):
            if alias in source:
                source["qctools_mode"] = source[alias]
                break

    if "recording_view" not in source and "playback_view" in source:
        source["recording_view"] = source["playback_view"]
    if "passthrough_view" not in source and "playback_view" in source:
        source["passthrough_view"] = source["playback_view"]

    qctools = source.get("qctools_mode")
    if isinstance(qctools, bool):
        source["qctools_mode"] = (
            QCToolsMode.AFTER_RECORDING if qctools else QCToolsMode.OFF
        )
    elif isinstance(qctools, str):
        source["qctools_mode"] = _QCTOOLS_ALIASES.get(
            qctools.strip().lower(), qctools
        )

    for name in ("recording_view", "passthrough_view"):
        value = source.get(name)
        if isinstance(value, str):
            source[name] = _PLAYBACK_ALIASES.get(value.strip().lower(), value)

    mapping = source.get("audio_mapping")
    if isinstance(mapping, str):
        source["audio_mapping"] = _AUDIO_MAPPING_ALIASES.get(mapping, mapping)

    normalized: dict[str, Any] = {}
    for field in fields(AppConfig):
        name = field.name
        default = getattr(defaults, name)
        value = source.get(name, default)
        if name in _STRING_FIELDS:
            normalized[name] = value if isinstance(value, str) else default
        elif name == "technician":
            try:
                normalized[name] = validate_technician(value)
            except ValueError:
                normalized[name] = default
        elif name in _ENUM_FIELDS:
            normalized[name] = value if value in _ENUM_FIELDS[name] else default
        elif name in _TYPED_ENUM_FIELDS:
            enum_type = _TYPED_ENUM_FIELDS[name]
            try:
                normalized[name] = enum_type(value)
            except (TypeError, ValueError):
                normalized[name] = default
        elif name == "duration_seconds":
            normalized[name] = _coerce_duration(value, default)
        elif name in _BOOL_FIELDS:
            normalized[name] = _coerce_bool(value, default)
        else:
            normalized[name] = default
    return normalized


def validate_config(config: AppConfig) -> AppConfig:
    """Normalize an in-memory configuration through the persistence schema."""
    # Loading an old/malformed file is deliberately forgiving, but values
    # entered for a new capture must be rejected rather than silently erased.
    payload = asdict(config)
    payload["technician"] = validate_technician(config.technician)
    return AppConfig(**normalize_config_data(payload))


def load_config(path: Path | None = None) -> AppConfig:
    cfg_path = path or CONFIG_PATH
    if not cfg_path.is_file():
        return AppConfig()
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return AppConfig()
    if not isinstance(data, dict):
        return AppConfig()
    return AppConfig(**normalize_config_data(data))


def save_config(config: AppConfig, path: Path | None = None) -> None:
    cfg_path = path or CONFIG_PATH
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    normalized = validate_config(config)
    payload = json.dumps(asdict(normalized), indent=2) + "\n"

    # Same-directory replace is atomic on Windows and never exposes a partial
    # JSON document if the app or machine stops during a save.
    fd, temp_name = tempfile.mkstemp(
        prefix=f".{cfg_path.name}.", suffix=".tmp", dir=str(cfg_path.parent)
    )
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_path, cfg_path)
    finally:
        try:
            temp_path.unlink(missing_ok=True)
        except OSError:
            pass
