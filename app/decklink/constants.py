"""DeckLink FourCC / attribute constants from DeckLink SDK 16.0 IDL."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterator


def fourcc(tag: str) -> int:
    if len(tag) != 4:
        raise ValueError(f"FourCC must be 4 chars, got {tag!r}")
    return (ord(tag[0]) << 24) | (ord(tag[1]) << 16) | (ord(tag[2]) << 8) | ord(tag[3])


# BMDDisplayMode
bmdModeNTSC = fourcc("ntsc")
bmdModePAL = fourcc("pal ")
bmdModeHD1080p2398 = fourcc("23ps")
bmdModeHD1080p24 = fourcc("24ps")
bmdModeHD1080p25 = fourcc("Hp25")
bmdModeHD1080p2997 = fourcc("Hp29")
bmdModeHD1080p30 = fourcc("Hp30")
bmdModeHD1080p50 = fourcc("Hp50")
bmdModeHD1080p5994 = fourcc("Hp59")
bmdModeHD1080p6000 = fourcc("Hp60")
bmdModeHD1080i50 = fourcc("Hi50")
bmdModeHD1080i5994 = fourcc("Hi59")
bmdModeHD1080i6000 = fourcc("Hi60")
bmdModeHD720p50 = fourcc("hp50")
bmdModeHD720p5994 = fourcc("hp59")
bmdModeHD720p60 = fourcc("hp60")

# BMDPixelFormat
bmdFormat8BitYUV = fourcc("2vuy")
bmdFormat10BitYUV = fourcc("v210")
bmdFormat8BitARGB = fourcc("ARGB")
bmdFormat8BitBGRA = fourcc("BGRA")

# BMDVideoConnection (bit flags)
bmdVideoConnectionUnspecified = 0
bmdVideoConnectionSDI = 1 << 0
bmdVideoConnectionHDMI = 1 << 1
bmdVideoConnectionOpticalSDI = 1 << 2
bmdVideoConnectionComponent = 1 << 3
bmdVideoConnectionComposite = 1 << 4
bmdVideoConnectionSVideo = 1 << 5
bmdVideoConnectionEthernet = 1 << 6
bmdVideoConnectionOpticalEthernet = 1 << 7

# BMDAudioConnection
bmdAudioConnectionEmbedded = 1 << 0
bmdAudioConnectionAESEBU = 1 << 1
bmdAudioConnectionAnalog = 1 << 2

# Configuration IDs
bmdDeckLinkConfigVideoInputConnection = fourcc("vicn")
bmdDeckLinkConfigAudioInputConnection = fourcc("aicn")

# Attribute IDs (FourCC tags from DeckLinkAPITypes.idl)
BMDDeckLinkVideoIOSupport = fourcc("vios")
BMDDeckLinkSupportsInputFormatDetection = fourcc("infd")
BMDDeckLinkVideoInputConnections = fourcc("vicn")
BMDDeckLinkAudioInputConnections = fourcc("aicn")

# Video IO support flags
bmdDeviceSupportsCapture = 1 << 0

# Video input flags
bmdVideoInputFlagDefault = 0
bmdVideoInputEnableFormatDetection = 1 << 0

# Audio sample type
bmdAudioSampleType16bitInteger = 0x73693136  # 'si16'
bmdAudioSampleType32bitInteger = 0x73693332  # 'si32'

# Conversion / support
bmdNoVideoInputConversion = 0x6E696E63  # 'ninc'
bmdSupportedVideoModeDefault = 0

# Frame flags
bmdFrameHasNoInputSource = 1 << 31

# COM
CLSID_CDeckLinkIterator = "{BA6C6F44-6DA5-4DCE-94AA-EE2D1372A676}"
IID_IDeckLinkIterator = "{50FB36CD-3063-4B73-BDBB-958087F2D8BA}"
DECKLINK_TYPELIB = "{D864517A-EDD5-466D-867D-C819F1C052BB}"

VIDEO_CONNECTIONS = [
    ("SDI", bmdVideoConnectionSDI),
    ("HDMI", bmdVideoConnectionHDMI),
    ("Optical SDI", bmdVideoConnectionOpticalSDI),
    ("Component", bmdVideoConnectionComponent),
    ("Composite", bmdVideoConnectionComposite),
    ("S-Video", bmdVideoConnectionSVideo),
]

AUDIO_CONNECTIONS = [
    ("SDI Embedded", bmdAudioConnectionEmbedded),
    ("AES/EBU", bmdAudioConnectionAESEBU),
    ("Analog", bmdAudioConnectionAnalog),
]


@dataclass(frozen=True)
class DisplayModeSpec:
    """DeckLink/FFmpeg properties for one selectable video standard.

    ``__iter__`` preserves the original six-item tuple contract used by the COM
    capture code while named fields keep format codes, colors, and FFV1 slice
    counts from drifting between command builders.
    """

    decklink_mode: int
    format_code: str
    width: int
    height: int
    fps_num: int
    fps_den: int
    field_order: str  # progressive | tt | bb
    color_primaries: str
    color_trc: str
    colorspace: str
    ffv1_slices: int

    @property
    def fps(self) -> str:
        return f"{self.fps_num}/{self.fps_den}"

    @property
    def field_mode(self) -> str:
        return {
            "tt": "tff",
            "bb": "bff",
            "progressive": "prog",
        }[self.field_order]

    def legacy_tuple(self) -> tuple[int, int, int, int, int, str]:
        return (
            self.decklink_mode,
            self.width,
            self.height,
            self.fps_num,
            self.fps_den,
            self.field_order,
        )

    def __iter__(self) -> Iterator[int | str]:
        return iter(self.legacy_tuple())

    def __len__(self) -> int:
        return 6

    def __getitem__(self, index):
        return self.legacy_tuple()[index]


# UI label -> full DeckLink/encoding specification.  DeckLink format codes and
# field order follow upstream vrecord.  SD uses BT.601 metadata; HD uses BT.709.
DISPLAY_MODES: dict[str, DisplayModeSpec] = {
    "NTSC": DisplayModeSpec(
        bmdModeNTSC, "ntsc", 720, 486, 30000, 1001, "bb",
        "smpte170m", "bt709", "smpte170m", 24,
    ),
    "PAL": DisplayModeSpec(
        bmdModePAL, "pal ", 720, 576, 25, 1, "tt",
        "bt470bg", "bt709", "bt470bg", 24,
    ),
    "1080p23.98": DisplayModeSpec(
        bmdModeHD1080p2398, "23ps", 1920, 1080, 24000, 1001, "progressive",
        "bt709", "bt709", "bt709", 128,
    ),
    "1080p24": DisplayModeSpec(
        bmdModeHD1080p24, "24ps", 1920, 1080, 24, 1, "progressive",
        "bt709", "bt709", "bt709", 128,
    ),
    "1080p25": DisplayModeSpec(
        bmdModeHD1080p25, "Hp25", 1920, 1080, 25, 1, "progressive",
        "bt709", "bt709", "bt709", 128,
    ),
    "1080p29.97": DisplayModeSpec(
        bmdModeHD1080p2997, "Hp29", 1920, 1080, 30000, 1001, "progressive",
        "bt709", "bt709", "bt709", 128,
    ),
    "1080p30": DisplayModeSpec(
        bmdModeHD1080p30, "Hp30", 1920, 1080, 30, 1, "progressive",
        "bt709", "bt709", "bt709", 128,
    ),
    "1080p50": DisplayModeSpec(
        bmdModeHD1080p50, "Hp50", 1920, 1080, 50, 1, "progressive",
        "bt709", "bt709", "bt709", 128,
    ),
    "1080p59.94": DisplayModeSpec(
        bmdModeHD1080p5994, "Hp59", 1920, 1080, 60000, 1001, "progressive",
        "bt709", "bt709", "bt709", 128,
    ),
    "1080p60": DisplayModeSpec(
        bmdModeHD1080p6000, "Hp60", 1920, 1080, 60, 1, "progressive",
        "bt709", "bt709", "bt709", 128,
    ),
    "1080i50": DisplayModeSpec(
        bmdModeHD1080i50, "Hi50", 1920, 1080, 25, 1, "tt",
        "bt709", "bt709", "bt709", 128,
    ),
    "1080i59.94": DisplayModeSpec(
        bmdModeHD1080i5994, "Hi59", 1920, 1080, 30000, 1001, "tt",
        "bt709", "bt709", "bt709", 128,
    ),
    "1080i60": DisplayModeSpec(
        bmdModeHD1080i6000, "Hi60", 1920, 1080, 30, 1, "tt",
        "bt709", "bt709", "bt709", 128,
    ),
    "720p50": DisplayModeSpec(
        bmdModeHD720p50, "hp50", 1280, 720, 50, 1, "progressive",
        "bt709", "bt709", "bt709", 64,
    ),
    "720p59.94": DisplayModeSpec(
        bmdModeHD720p5994, "hp59", 1280, 720, 60000, 1001, "progressive",
        "bt709", "bt709", "bt709", 64,
    ),
    "720p60": DisplayModeSpec(
        bmdModeHD720p60, "hp60", 1280, 720, 60, 1, "progressive",
        "bt709", "bt709", "bt709", 64,
    ),
}

AUDIO_MAPPINGS = [
    "1 Stereo Track (From Channels 1 & 2)",
    "1 Stereo Track (From Channels 3 & 4)",
    "2 Stereo Tracks (Channels 1 & 2 + 3 & 4)",
    "8 Channel Discrete",
    "Channel 1 -> 1st Track Mono, Channel 2 -> 2nd Track Mono",
    "Channel 2 -> 1st Track Mono, Channel 1 -> 2nd Track Mono",
    "Channel 1 -> Single Track Mono",
    "Channel 2 -> Single Track Mono",
]
