from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.config import AppConfig, load_config, save_config
from app.decklink.constants import AUDIO_MAPPINGS, DISPLAY_MODES
from app.ffmpeg.command_builder import (
    audio_layout_for_mapping,
    build_encode_plan,
    build_ffmpeg_input_args,
    build_video_only_plan,
    validate_filename_component,
    with_live_preview_tee,
)
from app.ffmpeg.vrecord_capture import build_grab_input_args, build_record_command


def _plan(root: Path, **overrides):
    values = dict(
        output_dir=root,
        identifier="tape01",
        prefix="",
        container="Matroska",
        video_codec="FFV1 version 3",
        audio_codec="24-bit PCM",
        bit_depth="10 bit",
        display_mode="PAL",
        audio_mapping="2 Stereo Tracks (Channels 1 & 2 + 3 & 4)",
        aspect_ratio="4/3",
        duration_seconds=12.5,
        frame_md5=True,
    )
    values.update(overrides)
    return build_encode_plan(**values)


class DisplayModeAndAudioTests(unittest.TestCase):
    def test_display_mode_specs_preserve_legacy_tuple_and_upstream_values(self):
        pal = DISPLAY_MODES["PAL"]
        self.assertEqual(tuple(pal), (pal.decklink_mode, 720, 576, 25, 1, "tt"))
        self.assertEqual(pal.format_code, "pal ")
        self.assertEqual(pal.ffv1_slices, 24)
        self.assertEqual(pal.colorspace, "bt470bg")

        i60 = DISPLAY_MODES["1080i60"]
        self.assertEqual(i60.format_code, "Hi60")
        self.assertEqual(i60.fps, "30/1")
        self.assertEqual(i60.field_mode, "tff")
        self.assertEqual(i60.ffv1_slices, 128)
        self.assertEqual(DISPLAY_MODES["720p59.94"].ffv1_slices, 64)

    def test_all_eight_audio_layouts_report_delivery_track_channels(self):
        expected = {
            "1 Stereo Track (From Channels 1 & 2)": (2,),
            "1 Stereo Track (From Channels 3 & 4)": (2,),
            "2 Stereo Tracks (Channels 1 & 2 + 3 & 4)": (2, 2),
            "8 Channel Discrete": (8,),
            "Channel 1 -> 1st Track Mono, Channel 2 -> 2nd Track Mono": (1, 1),
            "Channel 2 -> 1st Track Mono, Channel 1 -> 2nd Track Mono": (1, 1),
            "Channel 1 -> Single Track Mono": (1,),
            "Channel 2 -> Single Track Mono": (1,),
        }
        self.assertEqual(set(AUDIO_MAPPINGS), set(expected))
        for label, tracks in expected.items():
            with self.subTest(label=label):
                self.assertEqual(audio_layout_for_mapping(label).track_channels, tracks)


class ConfigMigrationTests(unittest.TestCase):
    def test_load_migrates_old_key_aliases_and_types(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            path.write_text(
                json.dumps(
                    {
                        "auto_detect_format": "false",
                        "frame_md5": "yes",
                        "duration_seconds": "3.5",
                        "display_mode": 123,
                        "audio_mapping": (
                            "2 Stereo Tracks (Channels 1 & 2 -> 1st Track Stereo, "
                            "Channels 3 & 4 -> 2nd Track Stereo)"
                        ),
                        "unknown": "ignored",
                    }
                ),
                encoding="utf-8",
            )
            config = load_config(path)
        self.assertFalse(config.enable_format_detection)
        self.assertTrue(config.frame_md5)
        self.assertEqual(config.duration_seconds, 3.5)
        self.assertEqual(config.display_mode, "NTSC")
        self.assertEqual(
            config.audio_mapping,
            "2 Stereo Tracks (Channels 1 & 2 + 3 & 4)",
        )
        self.assertFalse(hasattr(config, "auto_detect_format"))

    def test_save_is_normalized_and_leaves_no_temporary_file(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "nested" / "settings.json"
            config = AppConfig(duration_seconds=-2, frame_md5=True)
            save_config(config, path)
            saved = json.loads(path.read_text(encoding="utf-8"))
            leftovers = list(path.parent.glob(f".{path.name}.*.tmp"))
        self.assertEqual(saved["duration_seconds"], 0.0)
        self.assertTrue(saved["frame_md5"])
        self.assertNotIn("auto_detect_format", saved)
        self.assertEqual(leftovers, [])


class CommandInvariantTests(unittest.TestCase):
    def test_filename_validation_rejects_paths_and_reserved_names(self):
        for value in ("../escape", "bad:name", "COM1.txt", "trailing."):
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate_filename_component(value)

    def test_delivery_precedes_raw_framemd5_and_tee_select_is_exact(self):
        with tempfile.TemporaryDirectory() as directory:
            plan = _plan(Path(directory))
            args = plan.ffmpeg_args
            delivery = args.index(str(plan.output_path))
            frame_md5 = args.index(str(plan.frame_md5_path))
            self.assertLess(delivery, frame_md5)
            self.assertEqual(args[frame_md5 - 7 : frame_md5], [
                "-map", "0:v:0", "-an", "-c:v", "rawvideo", "-f", "framemd5"
            ])

            tee = with_live_preview_tee(
                args,
                mux_format=plan.mux_format,
                output_path=plan.output_path,
                audio_select=plan.tee_audio_select,
            )
        sink = tee[tee.index("-f") + 2]
        self.assertEqual(sink.count("select=v,a"), 2)
        self.assertNotIn("a:0", sink)
        self.assertIn(str(plan.frame_md5_path), tee)

    def test_direct_duration_is_input_scoped_and_overwrite_is_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            plan = _plan(Path(directory))
            with patch(
                "app.ffmpeg.vrecord_capture.ffmpeg_has_decklink",
                side_effect=AssertionError("capability probe must not be repeated"),
            ):
                command, backend = build_record_command(
                    ffmpeg_path="ffmpeg-ma",
                    plan=plan,
                    device_name="DeckLink Studio 4K",
                    display_mode="PAL",
                    bit_depth="10 bit",
                    video_connection="Component",
                    audio_connection="Analog",
                    live_preview=False,
                    prefer_decklink=True,
                )
        self.assertEqual(backend, "decklink")
        self.assertIn("-n", command[:4])
        self.assertNotIn("-y", command)
        input_index = command.index("-i")
        self.assertEqual(command[input_index - 2 : input_index], ["-t", "12.5"])
        self.assertNotIn("-t", command[input_index + 2 :])

    def test_dshow_duration_is_also_before_input(self):
        args, backend = build_grab_input_args(
            ffmpeg_path="ffmpeg",
            device_name="DeckLink Studio 4K",
            display_mode="PAL",
            bit_depth="8 bit",
            video_connection="Component",
            audio_connection="Analog",
            prefer_decklink=False,
            duration_seconds=4,
        )
        self.assertEqual(backend, "dshow")
        self.assertEqual(args[args.index("-i") - 2 : args.index("-i")], ["-t", "4"])

    def test_video_only_plan_has_no_delivery_audio_and_optional_framemd5(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            delivery = _plan(root)
            sidecar = root / "fallback.framemd5"
            video = build_video_only_plan(
                delivery,
                root / "video.mkv.tmp",
                frame_md5_path=sidecar,
            )
        self.assertNotIn("-c:a", video.ffmpeg_args)
        self.assertNotIn("-filter_complex", video.ffmpeg_args)
        self.assertIn("-vf", video.ffmpeg_args)
        self.assertIn("ffv1", video.ffmpeg_args)
        self.assertEqual(video.ffmpeg_args[-1], str(sidecar))

    def test_video_only_input_declaration_does_not_duplicate_output_map(self):
        with tempfile.TemporaryDirectory() as directory:
            delivery = _plan(Path(directory))
            video = build_video_only_plan(delivery, Path(directory) / "video.mkv.tmp")
            input_args = build_ffmpeg_input_args(video, None)

        self.assertNotIn("-map", input_args)
        self.assertEqual(video.ffmpeg_args.count("-map"), 1)


if __name__ == "__main__":
    unittest.main()
