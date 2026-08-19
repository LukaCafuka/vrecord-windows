# vrecord for Windows (DeckLink-only)

Native Windows rewrite of [amiaopensource/vrecord](https://github.com/amiaopensource/vrecord) for **Blackmagic DeckLink** capture. The original Bash/gtkdialog project remains in [`vrecord/`](vrecord/) as the upstream behavior reference.

Recording prefers a single DeckLink-enabled `ffmpeg-ma` process. Passthrough uses the Desktop Video COM SDK and an in-app Qt preview. If FFmpeg has no DeckLink input, recording falls back to COM video/audio capture followed by a lossless remux.

## Requirements

- Windows 10 or 11 x64
- Python 3.11 or later
- [Blackmagic Desktop Video](https://www.blackmagicdesign.com/support) and supported DeckLink/UltraStudio hardware
- Recommended: DeckLink-enabled [`ffmpeg-ma`](https://github.com/LukaCafuka/ffmpeg-ma-windows)
- Optional: stock FFmpeg and ffprobe on `PATH` for COM fallback and post-capture Access MP4 generation
- Optional: stock `ffplay` when `ffplay-ma` is unavailable; filtered playback views require the corresponding ffplay filters
- Optional: QCTools `qcli.exe` for QCTools reports, compressed XML, and the automatic built-in QC graph JPEG
- Optional: MKVToolNix `mkvpropedit.exe` and `mkvmerge.exe` for verified Matroska log attachments

The driver major version should match the SDK used to build `ffmpeg-ma`. SDK headers used during development live in [`SDKs/`](SDKs/); do not redistribute Blackmagic binaries.

Optional executables are discovered asynchronously and cached. The UI disables products or playback views whose required executable, encoder, muxer, or filter is unavailable, and its tooltip explains the missing capability. A stale configuration that still requests QCTools or log embedding is rejected before the DeckLink input or any capture artifact is opened.

The app can combine Scoop `ffmpeg-ma` with an independently installed stock FFmpeg/ffprobe and ffplay. QCTools becomes selectable when `qcli` and Qt JPEG writing are available; **Embed digitization logs** becomes selectable when both required MKVToolNix executables are discovered. Availability is always reported from the current machine rather than assumed from the capture FFmpeg installation.

## Install and run

```powershell
cd C:\dev\vrecord-windows
python -m pip install -r requirements.txt
python -m app
```

Development dependencies and tests:

```powershell
python -m pip install -r requirements-dev.txt
python -m pytest
```

Settings are stored atomically in `%USERPROFILE%\.vrecord-windows.json`.

### ffmpeg-ma (recommended)

```powershell
scoop bucket add ffmpeg-ma https://github.com/LukaCafuka/ffmpeg-ma-windows
scoop install ffmpeg-ma
ffmpeg-ma -hide_banner -devices
```

The last command should list `decklink`. Local bucket and build tooling are in [`ffmpeg-ma-windows/`](ffmpeg-ma-windows/).

## Capture paths

### Direct record (preferred)

The app resolves `ffmpeg-ma`, opens the selected device with `-f decklink`, encodes once, and uses FFmpeg's tee muxer for the delivery file and a NUT preview stream. Delivery streams are explicitly mapped. Both tee legs intentionally use `select=v,a`; Windows FFmpeg must not receive an audio selector containing a colon here.

The NUT stream is displayed by a separately resolved player. A normal stock `ffplay` works when `ffplay-ma` is not installed. Closing the player stops the capture cleanly. If no player is available, recording can continue without live video.

During direct recording, the **Qt preview is intentionally blank**: video is shown in the external ffplay window. This is expected and does not mean that the recorded file is blank.

### Passthrough

Passthrough opens the DeckLink COM input and displays frames in Qt. PAL is presented at the selected 4:3 or 16:9 display aspect without resizing or otherwise modifying the 720x576 captured pixels. The selected passthrough view also runs in an external ffplay monitor when available; an external monitor failure does not stop COM passthrough or capture.

### COM recording fallback

When the selected FFmpeg has no DeckLink input, COM callbacks feed video to FFmpeg and audio to an asynchronous raw PCM spool. Raw PCM avoids the classic RIFF/WAV 4 GiB limit. At stop or configured duration, FFmpeg remuxes the video and PCM with the selected audio mapping and codec.

Fallback video and PCM intermediates are deleted only after a successful remux and validation. FrameMD5 and logs remain as normal capture sidecars; on failure, the video and PCM intermediates remain with them as recovery material. If DeckLink audio cannot be enabled, recording fails before any capture data is written.

## Files, safety, and diagnostics

- A blank identifier becomes a timestamp such as `20260808_190027`.
- Windows filename rules are validated before capture.
- Existing delivery files, logs, FrameMD5 sidecars, and fallback intermediates are never overwritten. FFmpeg is launched with `-n`.
- FrameMD5 is enabled by default. The `.framemd5` sidecar hashes raw captured video and is checked for timestamp gaps or non-monotonic PTS after capture.
- The app warns when the destination has less than 40 GiB free. Duration-based storage planning includes selected Access, QCTools, and timecode products. A duration-limited uncompressed capture is blocked only when its estimated minimum cannot fit.
- Complete FFmpeg and ffplay output is streamed to `*_vrecord_input.log`; the UI retains a bounded diagnostic tail and offers an **Open Log** action after capture.
- Capture-options logs include end time, output size, raw and signed process exit codes, frame/drop/duplicate/overrun totals, validation, and FrameMD5 results.
- Windows may display a signed FFmpeg error as an unsigned number. For example, `4294967274` normalizes to `-22`; inspect the input log for the preceding FFmpeg error.

Startup and shutdown are transactional. FFmpeg, ffplay, DeckLink, encoder, or audio startup failure rolls back already-started resources. Stop, Escape, repeated Stop, player close, duration expiry, and window close share an idempotent background finalization path, leaving completion or failure status visible instead of immediately replacing it with `Idle`.

## Playback and scope views

Recording and passthrough views both default to **Unfiltered**. Audio monitoring defaults on, the signal-range view defaults to **Broadcast Range**, and waveform labels default to **digital**. The available choices are:

- **Off**: do not start an external player.
- **Unfiltered**: display the presentation-corrected picture without scopes.
- **Visual**: picture, separate field waveforms for interlaced input, vectorscope, and broadcast/full-range indication.
- **Audio + Video**: the Visual displays plus level, spectrum, per-pair audio vectorscopes, and separate phase-correlation panels for each stereo delivery pair. Mono delivery shows an explicit `Phase unavailable (mono)` panel instead of inventing a stereo correlation. Two Stereo remains two distinct stereo streams in the NUT monitor and archival file.
- **Visual + Numerical**: Visual plus per-frame signal statistics.
- **Color Matrix**: a nine-cell hue/saturation comparison.
- **Bit Planes**: planes 8 through 1 for 8-bit input or 10 through 1 for 10-bit input.

All filters run in ffplay downstream of the capture NUT stream; they cannot change delivery maps, encoded pixels, FrameMD5, or the preservation file. The graph models progressive versus interlaced input, 4:3/16:9 presentation, source bit depth, and the selected delivery audio layout. If ffplay or a required filter is missing, that view is unavailable and capture can still run with **Off** or without a live player. Filtered views use more CPU/GPU than Unfiltered, so use Unfiltered or Off on a marginal capture workstation.

For preferred native DeckLink recording, the Qt preview remains intentionally blank and the selected view is shown in ffplay. For COM passthrough, the aspect-correct Qt picture remains available alongside the optional external view. Closing native recording's ffplay window requests a clean stop; closing a disposable COM monitor only disables that monitor.

## Sidecars, QC, and recording metadata

Only FrameMD5 is enabled by default. QCTools, Access MP4, Timecode VTT, and log embedding default off.

| Option | Result | Capability and behavior |
| --- | --- | --- |
| **FrameMD5** | `<stem>.framemd5` | Default on. Hashes raw video and is checked for gaps and non-monotonic PTS. |
| **QCTools: concurrent** | `<delivery-name>.qctools.mkv`, `.qctools.xml.gz`, and `<stem>_QC_output_graphs.jpeg` | Requires `qcli` and Qt JPEG support. Preferred direct capture fans NUT out to qcli without changing the archival tee. If concurrent analysis is incomplete or invalid, it is retried after recording from the validated master. COM fallback automatically uses after-recording analysis. The validated XML is rendered into a 1920x1080 seven-panel QC graph JPEG. |
| **QCTools: after recording** | The same validated report, compressed XML, and QC graph JPEG | Requires `qcli`; analyzes the validated master and reports saturation, clipped-audio, and broadcast-range warnings using the first delivery audio stream. The graph JPEG is generated automatically with PySide6 after XML validation and remains a sidecar. |
| **Create Access MP4** | `<stem>_access.mp4` | H.264 Main/yuv420p plus AAC, progressive with PAL/NTSC/HD color and DAR metadata and the selected delivery audio topology. It is generated concurrently only when the capture FFmpeg has all required capabilities; otherwise a suitable stock FFmpeg/ffprobe creates and validates it from the master after capture. An MP4 preservation master cannot also request an Access MP4. |
| **Create Timecode VTT** | `<stem>_frame_timecodes.txt` and `<stem>.timecode.vtt` | Built in; no qcli, MKVToolNix, or ffprobe dependency. Records DeckLink frame timecode, emits FADGI-style WebVTT, and reports discontinuities. If the source supplies no DeckLink timecode, no empty sidecars are published. |
| **Embed digitization logs** | Attachments inside the Matroska master | Matroska only; requires both `mkvpropedit` and `mkvmerge`. Attaches the input and capture-options logs, inventories the attachments, and validates the master afterward. Sidecar logs remain present. |
| **Technician** | Capture-options log and Timecode VTT metadata | Optional operator name. It is type/length/control-character validated before saving. |

Auxiliary work runs during background finalization so the Qt window remains responsive. The UI shows the active stage and leaves the final success, warning, or failure result visible. Access, QCTools, Timecode, and embedding commands and validation summaries are appended to the logs. Partial auxiliary products are never promoted under their final names unless validation succeeds, and useful partials are retained after a warning or failure.

## Encoding behavior

The default PAL archival path is 720x576 at 25 fps, top-field-first, limited range, and PAL BT.601 metadata (`bt470bg` primaries, `bt709` transfer, `bt470bg` matrix). FFV1 uses level 3, GOP 1, 24 slices, and slice CRC. Audio defaults to 24-bit PCM.

**2 Stereo** always means exactly two separate stereo delivery tracks:

1. DeckLink channels 1 and 2
2. DeckLink channels 3 and 4

It is not one four-channel track. Mono mappings can produce channels 1 and 2 as separate mono tracks, the reversed 2/1 pair, or a single mono track from channel 1 or channel 2. `8 Channel Discrete` remains a labeled Windows extension for configuration compatibility.

Unavailable encoders and muxers are disabled by capability probing; the exact selected codec/container combination must also pass a cached synthetic preflight before capture. In particular, H.264 is unavailable when the selected `ffmpeg-ma` has no `libx264` encoder.

## Smoke-test checklist

1. **No hardware:** the app launches and reports that no DeckLink device is available.
2. **ffmpeg-ma and drivers:** status identifies DeckLink FFmpeg and device discovery completes without freezing the UI.
3. **PAL passthrough:** Component/Analog PAL displays true 4:3 in the Qt preview; Stop and Escape release the input.
4. **Direct record:** record a short PAL FFV1 Matroska capture. Verify the external ffplay picture, delivery file, input log, options log, and FrameMD5 sidecar. Repeat once without ffplay installed.
5. **Validation:** `ffprobe` reports 720x576/25, top-field-first FFV1, PAL color tags, PCM 24-bit audio, and exactly two stereo audio tracks for **2 Stereo**.
6. **Fallback:** select stock FFmpeg, record briefly, and verify automatic raw-PCM remux. Force a remux failure and confirm all recovery intermediates remain.
7. **Views:** exercise Unfiltered, Visual, Audio + Video, Visual + Numerical, Color Matrix, and 8/10-bit Bit Planes. Confirm PAL is 4:3 and the delivery probe is unchanged by the selected view.
8. **Auxiliary products:** with the relevant tools installed, test concurrent and after-recording QCTools and verify the report, compressed XML, and 1920x1080 `_QC_output_graphs.jpeg`; force the Access branch to use stock FFmpeg, capture source timecode, and verify Matroska attachment inventory. Repeat with each tool missing and confirm its choice is disabled or preflight is blocked without opening capture files.

## Upstream mapping

| Upstream concept | Windows implementation |
| --- | --- |
| `vrecord -p` | Passthrough |
| `vrecord -r IDENTIFIER` | Record; blank identifier uses a timestamp |
| `ffmpeg-ma -f decklink` | Preferred direct capture |
| gtkdialog preferences | Main window controls and menus |
| `~/.vrecord.conf` | `~/.vrecord-windows.json` |
| QCTools concurrent/after | Capability-gated qcli fan-out or validated post-process, followed by a built-in seven-panel QC graph JPEG |
| Access MP4 | Isolated simultaneous branch or stock-FFmpeg post-process fallback |
| Frame timecode log | DeckLink metadata log plus FADGI-style WebVTT |
| Embedded digitization logs | Verified MKVToolNix attachments in Matroska |
| Technician/operator | Capture-options and Timecode VTT metadata |
| Playback scopes | Capability-aware external ffplay graphs |

This v1 tranche still excludes DV ingest, MediaConch, benchmarking, JPEG2000, phase inversion on ingest, selectable SAR, caption extraction/sidecars, RS-422 deck control, and scopes beyond the listed fixed views.

## License

Application code follows the spirit of upstream vrecord ([CC BY 4.0](vrecord/LICENSE.txt)). DeckLink SDK materials remain under Blackmagic's EULA.
