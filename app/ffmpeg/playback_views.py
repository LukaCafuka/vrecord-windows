"""Build capability-aware ffplay monitoring views without touching capture maps.

The archival FFmpeg process emits a NUT monitoring stream on stdout.  Every
filter in this module runs in ffplay, downstream of that stream, so a selected
scope can never change the encoded delivery or FrameMD5 output.
"""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass
from functools import lru_cache
from typing import Iterable, Mapping


PLAYBACK_VIEW_OPTIONS: tuple[str, ...] = (
    "Off",
    "Unfiltered",
    "Visual",
    "Audio + Video",
    "Visual + Numerical",
    "Color Matrix",
    "Bit Planes",
)

SCOPE_SIGNAL_RANGE_OPTIONS: tuple[str, ...] = (
    "Broadcast Range",
    "Full Range",
)

WAVEFORM_SCALE_OPTIONS: tuple[str, ...] = (
    "digital",
    "millivolts",
    "ire",
)


def _choice_value(value: object) -> str:
    """Normalize both plain strings and config's ``str, Enum`` choices."""

    return str(getattr(value, "value", value))


@dataclass(frozen=True)
class PlaybackViewContext:
    """Capture properties needed to construct an honest monitoring graph."""

    width: int = 720
    height: int = 576
    fps: str = "25/1"
    field_order: str = "tt"
    aspect_ratio: str = "4/3"
    bit_depth: str = "8 bit"
    audio_track_channels: tuple[int, ...] = (2,)
    audio_mapping: str = "1 Stereo Track (From Channels 1 & 2)"
    monitor_audio: bool = True
    scope_signal_range: str = "Broadcast Range"
    waveform_scale: str = "digital"

    def __post_init__(self) -> None:
        for name in (
            "fps",
            "field_order",
            "aspect_ratio",
            "bit_depth",
            "audio_mapping",
            "scope_signal_range",
            "waveform_scale",
        ):
            object.__setattr__(self, name, _choice_value(getattr(self, name)))
        object.__setattr__(
            self,
            "audio_track_channels",
            tuple(int(channels) for channels in self.audio_track_channels),
        )
        if self.width <= 0 or self.height <= 0:
            raise ValueError("Playback dimensions must be positive")
        if self.aspect_ratio not in {"4/3", "16/9"}:
            raise ValueError(f"Unsupported playback aspect ratio: {self.aspect_ratio}")
        if self.scope_signal_range not in SCOPE_SIGNAL_RANGE_OPTIONS:
            raise ValueError(
                f"Unsupported scope signal range: {self.scope_signal_range}"
            )
        if self.waveform_scale not in WAVEFORM_SCALE_OPTIONS:
            raise ValueError(f"Unsupported waveform scale: {self.waveform_scale}")
        if not self.audio_track_channels or any(
            channels <= 0 for channels in self.audio_track_channels
        ):
            raise ValueError("Playback audio tracks must have positive channel counts")

    @property
    def interlaced(self) -> bool:
        return self.field_order.lower() in {"tt", "bb", "tff", "bff", "tb", "bt"}

    @property
    def source_bits(self) -> int:
        return 10 if self.bit_depth.startswith("10") else 8

    @property
    def presentation_width(self) -> int:
        numerator, denominator = (4, 3) if self.aspect_ratio == "4/3" else (16, 9)
        return max(1, round(self.height * numerator / denominator))

    @property
    def total_audio_channels(self) -> int:
        return sum(self.audio_track_channels)


@dataclass(frozen=True)
class PlaybackGraph:
    """A player-side graph and the capabilities required to execute it."""

    view: str
    video_filter: str | None = None
    lavfi_input: str | None = None
    required_filters: frozenset[str] = frozenset()
    output_width: int | None = None
    output_height: int | None = None
    uses_audio_analysis: bool = False
    phase_panels: tuple[PhasePanelSpec, ...] = ()


@dataclass(frozen=True)
class PhasePanelSpec:
    """One honest phase-correlation panel in an Audio + Video view."""

    left_channel: int | None
    right_channel: int | None
    label: str
    available: bool


def phase_panels_for_context(
    context: PlaybackViewContext,
) -> tuple[PhasePanelSpec, ...]:
    """Return stereo-pair panels, or one explicit mono-unavailable panel."""

    panels: list[PhasePanelSpec] = []
    channel_offset = 0
    for track_channels in context.audio_track_channels:
        for local_channel in range(0, track_channels - 1, 2):
            left = channel_offset + local_channel
            right = left + 1
            panels.append(
                PhasePanelSpec(
                    left,
                    right,
                    f"Phase Ch. {left + 1}/{right + 1}",
                    True,
                )
            )
        channel_offset += track_channels
    if panels:
        return tuple(panels)
    return (PhasePanelSpec(None, None, "Phase unavailable (mono)", False),)


@dataclass(frozen=True)
class PlaybackFilterCapabilities:
    ffplay_path: str
    filters: frozenset[str]
    error: str = ""

    @property
    def available(self) -> bool:
        return bool(self.ffplay_path) and not self.error


@dataclass(frozen=True)
class PlaybackViewAvailability:
    available: bool
    missing_filters: tuple[str, ...] = ()
    reason: str = ""


_FILTER_LINE_RE = re.compile(
    r"^\s*[A-Z.]{2,8}\s+([A-Za-z0-9_]+)\s+(?:\S+->\S+|\|->\S+|\S+)"
)


def parse_filter_listing(text: str) -> frozenset[str]:
    """Parse ``ffplay -filters`` output from old and current FFmpeg builds."""

    filters: set[str] = set()
    for line in text.splitlines():
        match = _FILTER_LINE_RE.match(line)
        if match:
            filters.add(match.group(1))
            continue
        # Some patched ffplay builds use shorter two-character capability flags.
        parts = line.strip().split()
        if (
            len(parts) >= 3
            and 2 <= len(parts[0]) <= 8
            and set(parts[0]) <= set("ABCDEFGHIJKLMNOPQRSTUVWXYZ.")
            and re.fullmatch(r"[A-Za-z0-9_]+", parts[1])
        ):
            filters.add(parts[1])
    return frozenset(filters)


@lru_cache(maxsize=16)
def probe_ffplay_filter_capabilities(
    ffplay_path: str,
    *,
    timeout: float = 15.0,
) -> PlaybackFilterCapabilities:
    """Return cached player-side filter capabilities for one executable."""

    if not ffplay_path:
        return PlaybackFilterCapabilities("", frozenset(), "ffplay is unavailable")
    try:
        process = subprocess.run(
            [ffplay_path, "-hide_banner", "-filters"],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return PlaybackFilterCapabilities(ffplay_path, frozenset(), str(exc))
    listing = (process.stdout or "") + (process.stderr or "")
    filters = parse_filter_listing(listing)
    if process.returncode != 0:
        return PlaybackFilterCapabilities(
            ffplay_path,
            filters,
            f"ffplay -filters exited with code {process.returncode}",
        )
    if not filters:
        return PlaybackFilterCapabilities(
            ffplay_path,
            filters,
            "ffplay returned no filter capabilities",
        )
    return PlaybackFilterCapabilities(ffplay_path, filters)


_COMMON_VISUAL_FILTERS = frozenset(
    {
        "copy",
        "format",
        "pseudocolor",
        "scale",
        "setsar",
        "signalstats",
        "split",
        "vectorscope",
        "waveform",
        "xstack",
    }
)

_REQUIRED_FILTERS: Mapping[str, frozenset[str]] = {
    "Off": frozenset(),
    "Unfiltered": frozenset(),
    "Visual": _COMMON_VISUAL_FILTERS | {"field"},
    "Audio + Video": _COMMON_VISUAL_FILTERS
    | {
        "anullsink",
        "aphasemeter",
        "amerge",
        "anull",
        "amovie",
        "asplit",
        "avectorscope",
        "color",
        "drawtext",
        "field",
        "overlay",
        "pan",
        "setpts",
        "settb",
        "showspectrum",
        "showvolume",
    },
    "Visual + Numerical": _COMMON_VISUAL_FILTERS
    | {"drawtext", "field", "pad"},
    "Color Matrix": frozenset({"hue", "scale", "setsar", "split", "xstack"}),
    "Bit Planes": frozenset(
        {
            "bitplanenoise",
            "crop",
            "drawgrid",
            "drawtext",
            "format",
            "hstack",
            "lutyuv",
            "scale",
            "split",
        }
    ),
}


def required_filters_for_view(
    view: str,
    context: PlaybackViewContext | None = None,
) -> frozenset[str]:
    view = _choice_value(view)
    try:
        required = _REQUIRED_FILTERS[view]
    except KeyError as exc:
        raise ValueError(f"Unsupported playback view: {view}") from exc
    if view == "Audio + Video" and context is not None:
        phase_available = any(
            panel.available for panel in phase_panels_for_context(context)
        )
        if phase_available:
            return required - {"color"}
        return required - {"anullsink", "aphasemeter"}
    return required


def playback_view_availability(
    filters: Iterable[str] | PlaybackFilterCapabilities,
    context: PlaybackViewContext | None = None,
) -> dict[str, PlaybackViewAvailability]:
    """Describe which view choices a particular ffplay build can execute."""

    capability_error = ""
    if isinstance(filters, PlaybackFilterCapabilities):
        available_filters = filters.filters
        capability_error = filters.error
    else:
        available_filters = frozenset(filters)
    result: dict[str, PlaybackViewAvailability] = {}
    for view in PLAYBACK_VIEW_OPTIONS:
        if view == "Off":
            result[view] = PlaybackViewAvailability(True)
            continue
        if capability_error:
            result[view] = PlaybackViewAvailability(False, reason=capability_error)
            continue
        missing = tuple(
            sorted(required_filters_for_view(view, context) - available_filters)
        )
        result[view] = PlaybackViewAvailability(
            not missing,
            missing,
            "" if not missing else "Missing ffplay filters: " + ", ".join(missing),
        )
    return result


def _range_filter(context: PlaybackViewContext) -> str:
    if context.scope_signal_range == "Full Range":
        return (
            "format=yuv444p,"
            "pseudocolor="
            "if(between(1\\,val\\,amax)+between(val\\,254\\,amax)\\,65\\,-1):"
            "if(between(1\\,val\\,amax)+between(val\\,254\\,amax)\\,100\\,-1):"
            "if(between(1\\,val\\,amax)+between(val\\,254\\,amax)\\,212\\,-1)"
        )
    return "signalstats=out=brng"


def _waveform_filter(context: PlaybackViewContext) -> str:
    return (
        "format=yuv422p,"
        f"waveform=scale={context.waveform_scale}:intensity=0.1:mode=column:"
        "mirror=1:c=1:f=lowpass:e=instant:graticule=green:flags=numbers+dots,"
        "scale=512:256"
    )


def _vectorscope_filter() -> str:
    return (
        "format=yuv422p,"
        "vectorscope=i=0.04:mode=color2:c=1:envelope=instant:"
        "graticule=green:flags=name,scale=512:512"
    )


def _presentation_filter(context: PlaybackViewContext) -> str:
    return f"scale={context.presentation_width}:{context.height},setsar=1"


def _visual_graph(context: PlaybackViewContext, *, numerical: bool = False) -> str:
    waveform = _waveform_filter(context)
    vectorscope = _vectorscope_filter()
    range_filter = _range_filter(context)
    presentation = _presentation_filter(context)

    if context.interlaced:
        split_count = 6 if numerical else 5
        labels = "[main][top][bottom][range][vector]" + ("[numbers]" if numerical else "")
        graph = (
            f"split={split_count}{labels};"
            f"[main]{presentation}[picture];"
            f"[top]field=top,{waveform}[topwave];"
            f"[bottom]field=bottom,{waveform}[bottomwave];"
            f"[range]{range_filter},scale=512:{context.height}[rangeview];"
            f"[vector]{vectorscope}[vectorview];"
        )
        stack_inputs = "[picture][topwave][bottomwave][rangeview][vectorview]"
        layout = "0_0|0_h0|0_h0+h1|w0_0|w0_h0"
        input_count = 5
    else:
        split_count = 5 if numerical else 4
        labels = "[main][wave][range][vector]" + ("[numbers]" if numerical else "")
        graph = (
            f"split={split_count}{labels};"
            f"[main]{presentation}[picture];"
            f"[wave]{waveform}[framewave];"
            f"[range]{range_filter},scale=512:{context.height}[rangeview];"
            f"[vector]{vectorscope}[vectorview];"
        )
        stack_inputs = "[picture][framewave][rangeview][vectorview]"
        layout = "0_0|0_h0|w0_0|w0_h0"
        input_count = 4

    if numerical:
        metadata_text = (
            "Y %{metadata\\:lavfi.signalstats.YLOW}/"
            "%{metadata\\:lavfi.signalstats.YAVG}/"
            "%{metadata\\:lavfi.signalstats.YHIGH}\\n"
            "U %{metadata\\:lavfi.signalstats.ULOW}/"
            "%{metadata\\:lavfi.signalstats.UAVG}/"
            "%{metadata\\:lavfi.signalstats.UHIGH}\\n"
            "V %{metadata\\:lavfi.signalstats.VLOW}/"
            "%{metadata\\:lavfi.signalstats.VAVG}/"
            "%{metadata\\:lavfi.signalstats.VHIGH}\\n"
            "SAT %{metadata\\:lavfi.signalstats.SATLOW}/"
            "%{metadata\\:lavfi.signalstats.SATAVG}/"
            "%{metadata\\:lavfi.signalstats.SATHIGH}\\n"
            "HUE %{metadata\\:lavfi.signalstats.HUEAVG}  "
            "TOUT %{metadata\\:lavfi.signalstats.TOUT}\\n"
            "VREP %{metadata\\:lavfi.signalstats.VREP}  "
            "BRNG %{metadata\\:lavfi.signalstats.BRNG}"
        )
        graph += (
            "[numbers]signalstats=stat=brng+vrep+tout,"
            f"scale=320:{context.height},pad=320:{context.height}:color=black,"
            "drawtext=font='monospace':fontcolor=white:fontsize=18:"
            f"x=12:y=12:text='{metadata_text}'[numberview];"
        )
        stack_inputs = "[numberview]" + stack_inputs
        layout = (
            "0_0|w0_0|w0_h1|w0_h1+h2|w0+w1_0|w0+w1_h1"
            if context.interlaced
            else "0_0|w0_0|w0_h1|w0+w1_0|w0+w1_h1"
        )
        input_count += 1

    return graph + f"{stack_inputs}xstack=inputs={input_count}:layout={layout}[outv]"


def _movie_audio_source(context: PlaybackViewContext) -> tuple[str, str]:
    """Return lavfi movie source and a normalized multichannel ``[aud]`` pad."""

    count = len(context.audio_track_channels)
    stream_spec = "v\\:0" + "".join(f"+a\\:{index}" for index in range(count))
    pads = "[vid]" + "".join(f"[aud{index}]" for index in range(count))
    source = f"amovie='pipe\\:0':format_name=nut:streams='{stream_spec}'{pads};"
    if count == 1:
        source += "[aud0]anull[aud];"
    else:
        inputs = "".join(f"[aud{index}]" for index in range(count))
        source += f"{inputs}amerge=inputs={count}[aud];"
    return source, "[aud]"


def _speaker_pan(context: PlaybackViewContext) -> str:
    channels = context.total_audio_channels
    if channels == 1:
        return "pan=stereo|c0=c0|c1=c0"
    return "pan=stereo|c0=c0|c1=c1"


def _audio_vector_pairs(context: PlaybackViewContext) -> tuple[tuple[int, int], ...]:
    if context.total_audio_channels == 1:
        return ((0, 0),)
    return tuple(
        (left, min(left + 1, context.total_audio_channels - 1))
        for left in range(0, context.total_audio_channels, 2)
    )


def _audio_video_graph(context: PlaybackViewContext) -> str:
    source, audio_pad = _movie_audio_source(context)
    presentation = _presentation_filter(context)
    waveform = _waveform_filter(context)
    vectorscope = _vectorscope_filter()
    range_filter = _range_filter(context)
    vector_pairs = _audio_vector_pairs(context)
    phase_panels = phase_panels_for_context(context)
    available_phase_panels = tuple(
        panel for panel in phase_panels if panel.available
    )
    audio_split = (
        2
        + len(vector_pairs)
        + len(available_phase_panels)
        + (1 if context.monitor_audio else 0)
    )
    branches = ["[vol]", "[spec]"]
    branches.extend(f"[pair{index}]" for index in range(len(vector_pairs)))
    branches.extend(
        f"[phasein{index}]" for index in range(len(available_phase_panels))
    )
    if context.monitor_audio:
        branches.append("[listen]")
    graph = source
    graph += f"{audio_pad}asplit={audio_split}{''.join(branches)};"
    graph += (
        f"[vol]showvolume=t=0:h=24:w=640:dm=5400:rate={context.fps},"
        "settb=AVTB,setpts=PTS-STARTPTS[volume];"
        "[spec]"
        + _speaker_pan(context)
        + f",showspectrum=s=1024x180:fps={context.fps}:color=rainbow:legend=1,"
        "settb=AVTB,setpts=PTS-STARTPTS[spectrum];"
    )
    for index, (left, right) in enumerate(vector_pairs):
        graph += (
            f"[pair{index}]pan=stereo|c0=c{left}|c1=c{right},"
            f"avectorscope=s=320x240:rate={context.fps},"
            f"settb=AVTB,setpts=PTS-STARTPTS[pairscope{index}];"
        )
    for index, panel in enumerate(phase_panels):
        if panel.available:
            assert panel.left_channel is not None and panel.right_channel is not None
            graph += (
                f"[phasein{index}]pan=stereo|c0=c{panel.left_channel}|"
                f"c1=c{panel.right_channel},"
                f"aphasemeter=size=320x240:rate={context.fps}"
                f"[phaseaudio{index}][phaseraw{index}];"
                f"[phaseaudio{index}]anullsink;"
                f"[phaseraw{index}]drawtext=font='monospace':fontcolor=white:"
                "fontsize=16:box=1:boxcolor=black@0.55:x=8:y=8:"
                f"text='{panel.label}',settb=AVTB,setpts=PTS-STARTPTS"
                f"[phasepanel{index}];"
            )
        else:
            graph += (
                f"color=c=black:s=320x240:r={context.fps},"
                "drawtext=font='monospace':fontcolor=white:fontsize=16:"
                "x=(w-text_w)/2:y=(h-text_h)/2:"
                f"text='{panel.label}',settb=AVTB,setpts=PTS-STARTPTS"
                f"[phasepanel{index}];"
            )
    if context.monitor_audio:
        graph += f"[listen]{_speaker_pan(context)}[outa];"

    if context.interlaced:
        graph += (
            "[vid]split=5[main][top][bottom][range][vector];"
            f"[main]{presentation}[picture];"
            f"[top]field=top,{waveform}[topwave];"
            f"[bottom]field=bottom,{waveform}[bottomwave];"
            f"[range]{range_filter},scale=512:{context.height}[rangeview];"
            f"[vector]{vectorscope}[vectorview];"
            "[picture][volume]overlay=10:10[picturevolume];"
            "[picturevolume][topwave][bottomwave][rangeview][vectorview]"
            "xstack=inputs=5:layout=0_0|0_h0|0_h0+h1|w0_0|w0_h0,"
            "settb=AVTB,setpts=PTS-STARTPTS[visual];"
        )
    else:
        graph += (
            "[vid]split=4[main][wave][range][vector];"
            f"[main]{presentation}[picture];"
            f"[wave]{waveform}[framewave];"
            f"[range]{range_filter},scale=512:{context.height}[rangeview];"
            f"[vector]{vectorscope}[vectorview];"
            "[picture][volume]overlay=10:10[picturevolume];"
            "[picturevolume][framewave][rangeview][vectorview]"
            "xstack=inputs=4:layout=0_0|0_h0|w0_0|w0_h0,"
            "settb=AVTB,setpts=PTS-STARTPTS[visual];"
        )
    phase_pads = "".join(
        f"[phasepanel{index}]" for index in range(len(phase_panels))
    )
    pair_pads = "".join(
        f"[pairscope{index}]" for index in range(len(vector_pairs))
    )
    lower_inputs = 2 + len(phase_panels) + len(vector_pairs)
    layout = "0_0|w0_0" + "".join(
        f"|w0+w1_{index * 240}" for index in range(len(phase_panels))
    ) + "".join(
        f"|w0+w1+w2_{index * 240}" for index in range(len(vector_pairs))
    )
    graph += (
        f"[visual][spectrum]{phase_pads}{pair_pads}"
        f"xstack=inputs={lower_inputs}:shortest=1:layout={layout}[out0]"
    )
    if context.monitor_audio:
        graph += ";[outa]anull[out1]"
    return graph


def _color_matrix_graph(context: PlaybackViewContext) -> str:
    width = max(2, context.presentation_width // 3)
    height = max(2, context.height // 3)
    return (
        f"scale={width}:{height},setsar=1,"
        "split=9[center][hm][hp][sm][sp][hmsm][hmsp][hpsm][hpsp];"
        "[hm]hue=h=-20[hm1];[hp]hue=h=20[hp1];"
        "[sm]hue=s=0.7[sm1];[sp]hue=s=1.3[sp1];"
        "[hmsm]hue=h=-20:s=0.7[hmsm1];"
        "[hmsp]hue=h=-20:s=1.3[hmsp1];"
        "[hpsm]hue=h=20:s=0.7[hpsm1];"
        "[hpsp]hue=h=20:s=1.3[hpsp1];"
        "[hpsm1][hp1][hpsp1][sm1][center][sp1][hmsm1][hm1][hmsp1]"
        "xstack=inputs=9:layout=0_0|w0_0|w0+w1_0|0_h0|w0_h1|"
        "w0+w1_h2|0_h0+h3|w0_h1+h4|w0+w1_h2+h5[outv]"
    )


def _bit_planes_graph(context: PlaybackViewContext) -> str:
    planes = tuple(range(context.source_bits, 0, -1))
    count = len(planes)
    width = max(96, context.width // count)
    height = max(96, context.height // 2)
    labels = "".join(f"[bit{index}]" for index in range(count))
    pixel_format = "yuv422p10le" if context.source_bits == 10 else "yuv422p"
    graph = f"format={pixel_format},split={count}{labels};"
    outputs: list[str] = []
    for index, plane in enumerate(planes):
        output = f"[plane{index}]"
        outputs.append(output)
        graph += (
            f"[bit{index}]bitplanenoise=bitplane={plane},"
            f"lutyuv=u=maxval/2:v=maxval/2:y=bitand(val\\,pow(2\\,{plane - 1}))*"
            f"pow(2\\,{context.source_bits + 1 - plane}),"
            f"scale={width}:{height},"
            "drawtext=font='monospace':fontcolor=white:fontsize=16:"
            f"x=4:y=4:box=1:boxcolor=black@0.5:text='Bit {plane}',"
            "drawtext=font='monospace':fontcolor=white:fontsize=12:"
            f"x=4:y=25:text='Y %{{metadata\\:lavfi.bitplanenoise.0.{plane}}}',"
            "drawtext=font='monospace':fontcolor=white:fontsize=12:"
            f"x=4:y=41:text='U %{{metadata\\:lavfi.bitplanenoise.1.{plane}}}',"
            "drawtext=font='monospace':fontcolor=white:fontsize=12:"
            f"x=4:y=57:text='V %{{metadata\\:lavfi.bitplanenoise.2.{plane}}}'"
            f"{output};"
        )
    return (
        graph
        + "".join(outputs)
        + f"hstack=inputs={count},drawgrid=w=iw/{count}:h=ih:t=2:c=green@0.5[outv]"
    )


def build_playback_graph(view: str, context: PlaybackViewContext) -> PlaybackGraph:
    """Construct one player-side monitoring graph."""

    view = _choice_value(view)
    required = required_filters_for_view(view, context)
    if view in {"Off", "Unfiltered"}:
        return PlaybackGraph(view=view, required_filters=required)
    if view == "Visual":
        graph = _visual_graph(context)
        return PlaybackGraph(
            view,
            video_filter=graph,
            required_filters=required,
            output_width=context.presentation_width + 512,
            output_height=max(context.height, 512),
        )
    if view == "Visual + Numerical":
        graph = _visual_graph(context, numerical=True)
        return PlaybackGraph(
            view,
            video_filter=graph,
            required_filters=required,
            output_width=320 + context.presentation_width + 512,
            output_height=max(context.height, 512),
        )
    if view == "Audio + Video":
        return PlaybackGraph(
            view,
            lavfi_input=_audio_video_graph(context),
            required_filters=required,
            uses_audio_analysis=True,
            phase_panels=phase_panels_for_context(context),
        )
    if view == "Color Matrix":
        return PlaybackGraph(
            view,
            video_filter=_color_matrix_graph(context),
            required_filters=required,
            output_width=context.presentation_width,
            output_height=context.height,
        )
    if view == "Bit Planes":
        return PlaybackGraph(
            view,
            video_filter=_bit_planes_graph(context),
            required_filters=required,
            output_width=max(96, context.width // context.source_bits) * context.source_bits,
            output_height=max(96, context.height // 2),
        )
    raise ValueError(f"Unsupported playback view: {view}")


def build_ffplay_playback_command(
    ffplay_path: str,
    view: str,
    context: PlaybackViewContext,
    *,
    window_title: str = "vrecord monitor",
) -> list[str] | None:
    """Build ffplay argv; return ``None`` for the explicit Off view."""

    graph = build_playback_graph(view, context)
    if view == "Off":
        return None
    command = [
        ffplay_path,
        "-hide_banner",
        "-autoexit",
        "-framedrop",
        "-sync",
        "video",
        "-window_title",
        window_title,
    ]
    if graph.lavfi_input:
        command += ["-f", "lavfi", "-i", graph.lavfi_input]
    else:
        command += ["-i", "-"]
        if graph.video_filter:
            command += ["-vf", graph.video_filter]
        if not context.monitor_audio:
            command += ["-an"]
    return command


__all__ = [
    "PLAYBACK_VIEW_OPTIONS",
    "SCOPE_SIGNAL_RANGE_OPTIONS",
    "WAVEFORM_SCALE_OPTIONS",
    "PlaybackFilterCapabilities",
    "PlaybackGraph",
    "PhasePanelSpec",
    "PlaybackViewAvailability",
    "PlaybackViewContext",
    "build_ffplay_playback_command",
    "build_playback_graph",
    "parse_filter_listing",
    "phase_panels_for_context",
    "playback_view_availability",
    "probe_ffplay_filter_capabilities",
    "required_filters_for_view",
]
