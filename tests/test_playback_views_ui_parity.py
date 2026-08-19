from __future__ import annotations

import os
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from app.ffmpeg.playback_views import (
    PLAYBACK_VIEW_OPTIONS,
    PlaybackFilterCapabilities,
    PlaybackViewContext,
    build_ffplay_playback_command,
    build_playback_graph,
    parse_filter_listing,
    phase_panels_for_context,
    playback_view_availability,
    required_filters_for_view,
)


def test_filter_listing_and_per_view_availability() -> None:
    filters = parse_filter_listing(
        """
         TS. scale             V->V       Scale video.
         ..C drawtext          V->V       Draw text on top of video frames.
         ... waveform          V->V       Video waveform monitor.
        """
    )
    assert filters == frozenset({"scale", "drawtext", "waveform"})

    availability = playback_view_availability(filters)
    assert availability["Off"].available
    assert availability["Unfiltered"].available
    assert not availability["Visual"].available
    assert "vectorscope" in availability["Visual"].missing_filters

    failed_probe = playback_view_availability(
        PlaybackFilterCapabilities("", frozenset(), "ffplay is unavailable")
    )
    assert failed_probe["Off"].available
    assert not failed_probe["Unfiltered"].available
    assert failed_probe["Visual"].reason == "ffplay is unavailable"


def test_visual_graph_models_pal_fields_aspect_range_and_scale() -> None:
    pal = PlaybackViewContext(
        width=720,
        height=576,
        field_order="tt",
        aspect_ratio="4/3",
        scope_signal_range="Full Range",
        waveform_scale="ire",
    )
    graph = build_playback_graph("Visual", pal)
    assert graph.video_filter is not None
    assert "scale=768:576,setsar=1" in graph.video_filter
    assert "field=top" in graph.video_filter
    assert "field=bottom" in graph.video_filter
    assert "pseudocolor=" in graph.video_filter
    assert "waveform=scale=ire" in graph.video_filter

    progressive = build_playback_graph(
        "Visual",
        PlaybackViewContext(field_order="progressive", aspect_ratio="16/9"),
    )
    assert progressive.video_filter is not None
    assert "scale=1024:576,setsar=1" in progressive.video_filter
    assert "field=top" not in progressive.video_filter
    assert "field=bottom" not in progressive.video_filter

    enum_context = PlaybackViewContext(
        scope_signal_range=ScopeSignalRange.FULL,
        waveform_scale=WaveformScale.IRE,
    )
    enum_graph = build_playback_graph(PlaybackView.VISUAL, enum_context)
    assert enum_graph.view == "Visual"
    assert "waveform=scale=ire" in (enum_graph.video_filter or "")


def test_audio_view_preserves_two_delivery_tracks_for_analysis() -> None:
    context = PlaybackViewContext(
        audio_track_channels=(2, 2),
        audio_mapping="2 Stereo Tracks (Channels 1 & 2 + 3 & 4)",
    )
    graph = build_playback_graph("Audio + Video", context)
    assert graph.lavfi_input is not None
    assert "streams='v\\:0+a\\:0+a\\:1'" in graph.lavfi_input
    assert "[aud0][aud1]amerge=inputs=2[aud]" in graph.lavfi_input
    assert "pan=stereo|c0=c0|c1=c1" in graph.lavfi_input
    assert "pan=stereo|c0=c2|c1=c3" in graph.lavfi_input
    assert graph.lavfi_input.count("aphasemeter=") == 2
    assert "[phasepanel0]" in graph.lavfi_input
    assert "[phasepanel1]" in graph.lavfi_input
    assert "[pairscope0]" in graph.lavfi_input
    assert "[pairscope1]" in graph.lavfi_input
    assert tuple(panel.label for panel in graph.phase_panels) == (
        "Phase Ch. 1/2",
        "Phase Ch. 3/4",
    )
    assert all(panel.available for panel in graph.phase_panels)
    assert "[out1]" in graph.lavfi_input

    muted = build_playback_graph(
        "Audio + Video",
        PlaybackViewContext(audio_track_channels=(2, 2), monitor_audio=False),
    )
    assert muted.lavfi_input is not None
    assert "[out1]" not in muted.lavfi_input


@pytest.mark.parametrize("track_channels", ((1,), (1, 1)))
def test_audio_view_has_honest_separate_mono_phase_panel(
    track_channels: tuple[int, ...],
) -> None:
    context = PlaybackViewContext(
        audio_track_channels=track_channels,
        audio_mapping="mono delivery",
        monitor_audio=False,
    )
    panels = phase_panels_for_context(context)
    assert len(panels) == 1
    assert not panels[0].available
    assert panels[0].left_channel is None
    assert panels[0].right_channel is None
    assert panels[0].label == "Phase unavailable (mono)"

    graph = build_playback_graph("Audio + Video", context)
    lavfi = graph.lavfi_input or ""
    assert "Phase unavailable (mono)" in lavfi
    assert "color=c=black:s=320x240" in lavfi
    assert "aphasemeter=" not in lavfi
    assert "avectorscope=" in lavfi
    assert "[phasepanel0]" in lavfi
    assert "[pairscope0]" in lavfi
    if track_channels == (1,):
        assert "pan=stereo|c0=c0|c1=c0" in lavfi


def test_phase_filter_requirements_follow_selected_audio_layout() -> None:
    stereo = PlaybackViewContext(audio_track_channels=(2, 2))
    mono = PlaybackViewContext(audio_track_channels=(1, 1))

    stereo_required = required_filters_for_view("Audio + Video", stereo)
    mono_required = required_filters_for_view("Audio + Video", mono)
    assert {"aphasemeter", "anullsink", "drawtext"} <= stereo_required
    assert "color" not in stereo_required
    assert {"color", "drawtext"} <= mono_required
    assert "aphasemeter" not in mono_required
    assert "anullsink" not in mono_required

    mono_only_filters = mono_required
    assert playback_view_availability(mono_only_filters, mono)[
        "Audio + Video"
    ].available
    stereo_state = playback_view_availability(mono_only_filters, stereo)[
        "Audio + Video"
    ]
    assert not stereo_state.available
    assert "aphasemeter" in stereo_state.missing_filters


def test_bit_plane_depth_and_ffplay_command_modes() -> None:
    eight = build_playback_graph(
        "Bit Planes", PlaybackViewContext(bit_depth="8 bit")
    )
    ten = build_playback_graph(
        "Bit Planes", PlaybackViewContext(bit_depth="10 bit")
    )
    assert eight.video_filter is not None
    assert ten.video_filter is not None
    assert "split=8" in eight.video_filter
    assert "format=yuv422p,split=8" in eight.video_filter
    assert "text='Bit 8'" in eight.video_filter
    assert "text='Bit 1'" in eight.video_filter
    assert "text='Bit 9'" not in eight.video_filter
    for plane in range(8, 0, -1):
        for component in range(3):
            assert f"lavfi.bitplanenoise.{component}.{plane}" in eight.video_filter
    assert "split=10" in ten.video_filter
    assert "text='Bit 1'" in ten.video_filter
    for plane in range(10, 0, -1):
        for component in range(3):
            assert f"lavfi.bitplanenoise.{component}.{plane}" in ten.video_filter

    context = PlaybackViewContext(monitor_audio=False)
    assert build_ffplay_playback_command("ffplay", "Off", context) is None
    unfiltered = build_ffplay_playback_command("ffplay", "Unfiltered", context)
    assert unfiltered is not None
    assert unfiltered[-3:] == ["-i", "-", "-an"]
    visual = build_ffplay_playback_command("ffplay", "Visual", context)
    assert visual is not None
    assert "-vf" in visual
    audio = build_ffplay_playback_command(
        "ffplay", "Audio + Video", PlaybackViewContext()
    )
    assert audio is not None
    assert audio[audio.index("-f") + 1] == "lavfi"

    assert set(PLAYBACK_VIEW_OPTIONS) == {
        "Off",
        "Unfiltered",
        "Visual",
        "Audio + Video",
        "Visual + Numerical",
        "Color Matrix",
        "Bit Planes",
    }
    assert "bitplanenoise" in required_filters_for_view("Bit Planes")


pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication, QScrollArea

import app.main_window as window_module
from app.config import (
    AppConfig,
    PlaybackView,
    QCToolsMode,
    ScopeSignalRange,
    WaveformScale,
)
from app.ffmpeg.toolchain import ProcessingFFmpegCapabilities, ToolchainPaths
from app.main_window import MainWindow
from app.session_types import SessionState


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


@pytest.fixture
def parity_window(tmp_path: Path, monkeypatch, qapp):
    config = AppConfig(
        output_dir=str(tmp_path),
        qctools_mode=QCToolsMode.AFTER_RECORDING,
        access_mp4=True,
        timecode_vtt=True,
        embed_logs=True,
        technician="Operator One",
        recording_view=PlaybackView.VISUAL,
        passthrough_view=PlaybackView.COLOR_MATRIX,
        monitor_audio=False,
        scope_signal_range=ScopeSignalRange.FULL,
        waveform_scale=WaveformScale.IRE,
    )
    monkeypatch.setattr(window_module, "load_config", lambda: config)
    monkeypatch.setattr(window_module, "resolve_ffmpeg_path", lambda value: value)
    monkeypatch.setattr(MainWindow, "_refresh_devices", lambda self: None)
    widget = MainWindow()
    yield widget
    widget._preview_worker.stop()
    widget.session.shutdown()
    widget.deleteLater()
    qapp.processEvents()


def test_scrollable_settings_and_config_round_trip(parity_window: MainWindow) -> None:
    window = parity_window
    assert isinstance(window.settings_scroll, QScrollArea)
    assert window.settings_scroll.widgetResizable()
    assert window.playback_box.title() == "Playback"
    assert window.sidecars_box.title() == "Sidecars & QC"
    assert window.metadata_box.title() == "Recording Metadata"

    assert window.qctools_mode.currentData() == QCToolsMode.AFTER_RECORDING.value
    assert window.recording_view.currentText() == PlaybackView.VISUAL.value
    assert window.passthrough_view.currentText() == PlaybackView.COLOR_MATRIX.value
    assert window.scope_signal_range.currentText() == ScopeSignalRange.FULL.value
    assert window.waveform_scale.currentText() == WaveformScale.IRE.value
    assert window.technician.text() == "Operator One"

    config = window._ui_to_config()
    assert config.qctools_mode is QCToolsMode.AFTER_RECORDING
    assert config.recording_view is PlaybackView.VISUAL
    assert config.passthrough_view is PlaybackView.COLOR_MATRIX
    assert config.scope_signal_range is ScopeSignalRange.FULL
    assert config.waveform_scale is WaveformScale.IRE
    assert not config.monitor_audio
    assert config.access_mp4 and config.timecode_vtt and config.embed_logs


def test_new_groups_lock_and_filter_choices_explain_unavailability(
    parity_window: MainWindow,
) -> None:
    window = parity_window
    window._playback_filter_capabilities = PlaybackFilterCapabilities(
        "ffplay", frozenset({"scale"})
    )
    window._apply_playback_capability_choices()

    unfiltered = window.recording_view.model().item(
        window.recording_view.findText("Unfiltered")
    )
    visual = window.recording_view.model().item(
        window.recording_view.findText("Visual")
    )
    assert unfiltered.isEnabled()
    assert not visual.isEnabled()
    assert "Missing ffplay filters" in visual.toolTip()

    for state in (
        SessionState.STARTING,
        SessionState.RECORDING,
        SessionState.STOPPING,
        SessionState.FINALIZING,
    ):
        window._set_session_ui(state)
        assert not window.playback_box.isEnabled()
        assert not window.sidecars_box.isEnabled()
        assert not window.metadata_box.isEnabled()


def test_optional_tool_capabilities_disable_only_unavailable_products(
    parity_window: MainWindow,
) -> None:
    window = parity_window
    window._toolchain = ToolchainPaths(None, None, None, None, None, None)
    window._apply_tool_capability_choices()
    assert window.qctools_mode.model().item(0).isEnabled()
    assert not window.qctools_mode.model().item(1).isEnabled()
    assert not window.access_mp4.isEnabled()
    assert window.timecode_vtt.isEnabled()
    assert "built-in" in window.timecode_vtt.toolTip()
    assert not window.embed_logs.isEnabled()

    window._toolchain = ToolchainPaths(
        "qcli",
        None,
        None,
        None,
        None,
        None,
        qctools_graph_jpeg=False,
    )
    window._apply_tool_capability_choices()
    assert not window.qctools_mode.model().item(1).isEnabled()
    assert "JPEG" in window.qctools_mode.model().item(1).toolTip()

    processing = ProcessingFFmpegCapabilities(
        "processing-ffmpeg",
        frozenset({"libx264", "aac"}),
        frozenset({"mp4"}),
        frozenset({"bwdif", "format"}),
    )
    window._toolchain = ToolchainPaths(
        "qcli",
        "mkvpropedit",
        "mkvmerge",
        "processing-ffmpeg",
        "processing-ffprobe",
        processing,
    )
    window._apply_tool_capability_choices()
    assert window.qctools_mode.model().item(1).isEnabled()
    assert window.access_mp4.isEnabled()
    assert window.timecode_vtt.isEnabled()
    assert window.embed_logs.isEnabled()
    assert "QCTools: available" in window.tool_status_label.text()
    assert "graph" in window.qctools_mode.model().item(1).toolTip()


def test_audio_view_phase_capability_and_tooltip_follow_mapping(
    parity_window: MainWindow,
) -> None:
    window = parity_window
    mono_mapping = "Channel 1 -> Single Track Mono"
    stereo_mapping = "2 Stereo Tracks (Channels 1 & 2 + 3 & 4)"
    mono_context = PlaybackViewContext(audio_track_channels=(1,))
    mono_filters = required_filters_for_view("Audio + Video", mono_context)
    window._playback_filter_capabilities = PlaybackFilterCapabilities(
        "ffplay", mono_filters
    )

    window.audio_map.setCurrentText(mono_mapping)
    window._apply_playback_capability_choices()
    audio_item = window.recording_view.model().item(
        window.recording_view.findText("Audio + Video")
    )
    assert audio_item.isEnabled()
    assert "Phase unavailable (mono)" in audio_item.toolTip()
    assert "vectorscope" in audio_item.toolTip()

    window.audio_map.setCurrentText(stereo_mapping)
    window._apply_playback_capability_choices()
    assert not audio_item.isEnabled()
    assert "aphasemeter" in audio_item.toolTip()

    window._playback_filter_capabilities = PlaybackFilterCapabilities(
        "ffplay", required_filters_for_view("Audio + Video")
    )
    window._apply_playback_capability_choices()
    assert audio_item.isEnabled()
    assert "separate phase-correlation" in audio_item.toolTip()
    assert "Phase Ch. 1/2" in audio_item.toolTip()
