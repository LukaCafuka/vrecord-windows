from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pytest

from app.ffmpeg.access import (
    access_profile_for_mode,
    access_video_filter,
    build_post_capture_access_command,
    expected_access_geometry,
    expected_access_rate,
)
from app.ffmpeg.capabilities import (
    FFmpegCapabilities,
    parse_ffmpeg_filters,
    probe_ffmpeg_capabilities,
    validate_encode_combination,
)
from app.ffmpeg.command_builder import (
    build_encode_plan,
    build_timecode_metadata_output_args,
    with_access_mp4_output,
    with_live_preview_tee,
)
from app.ffmpeg.timecode import parse_ffmpeg_timecode_log_file
from app.ffmpeg.validation import mp4_has_faststart, verify_access_mp4
from app.ffmpeg.vrecord_capture import build_record_command


_TWO_STEREO = "2 Stereo Tracks (Channels 1 & 2 + 3 & 4)"


def _plan(root: Path, *, mode: str = "PAL"):
    return build_encode_plan(
        output_dir=root,
        identifier="access-test",
        prefix="",
        container="Matroska",
        video_codec="FFV1 version 3",
        audio_codec="24-bit PCM",
        bit_depth="8 bit",
        display_mode=mode,
        audio_mapping=_TWO_STEREO,
        aspect_ratio="4/3",
        frame_md5=True,
    )


def _box(name: bytes, payload: bytes = b"") -> bytes:
    return (8 + len(payload)).to_bytes(4, "big") + name + payload


class AccessProfileTests(unittest.TestCase):
    def test_sd_filters_crop_and_deinterlace_at_field_cadence(self):
        ntsc = access_video_filter("NTSC", "4/3")
        self.assertIn("crop=w=720:h=480:x=0:y=4", ntsc)
        self.assertIn("bwdif=mode=send_field:parity=bff", ntsc)
        self.assertIn("format=yuv420p", ntsc)
        self.assertIn("color_primaries=smpte170m", ntsc)
        self.assertEqual(expected_access_geometry("NTSC"), (720, 480))
        self.assertEqual(expected_access_rate("NTSC"), "60000/1001")

        pal = access_video_filter("PAL", "16/9")
        self.assertIn("bwdif=mode=send_field:parity=tff", pal)
        self.assertIn("setdar=16/9", pal)
        self.assertIn("colorspace=bt470bg", pal)
        self.assertEqual(expected_access_geometry("PAL"), (720, 576))
        self.assertEqual(expected_access_rate("PAL"), "50/1")
        self.assertEqual(access_profile_for_mode("PAL").bitrate, "3500k")

    def test_hd_profiles_and_progressive_cadence(self):
        self.assertEqual(access_profile_for_mode("1080i50").bitrate, "10000k")
        self.assertEqual(access_profile_for_mode("1080i60").level, "4.2")
        self.assertEqual(access_profile_for_mode("720p50").bitrate, "5000k")
        progressive = access_video_filter("720p59.94", "16/9")
        self.assertNotIn("bwdif", progressive)
        self.assertEqual(expected_access_rate("720p59.94"), "60000/1001")


class AccessCommandTests(unittest.TestCase):
    def test_branch_is_inserted_before_unchanged_raw_framemd5(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            plan = _plan(root)
            preservation = list(plan.ffmpeg_args)
            partial = root / "access.partial.mp4"
            args = with_access_mp4_output(
                preservation, plan=plan, output_partial=partial
            )

        frame_start = preservation.index("-map", preservation.index(str(plan.output_path)))
        self.assertEqual(args[:frame_start], preservation[:frame_start])
        self.assertEqual(args[-8:], preservation[frame_start:])
        self.assertLess(args.index(str(plan.output_path)), args.index("[access_v]"))
        self.assertLess(args.index("[access_v]"), args.index(str(plan.frame_md5_path)))
        access_graph = args[frame_start + 1]
        self.assertIn("[access_a0]", access_graph)
        self.assertIn("[access_a1]", access_graph)
        self.assertEqual(args[frame_start:].count("[access_a0]"), 1)
        self.assertEqual(args[frame_start:].count("[access_a1]"), 1)
        sink = next(arg for arg in args if "onfail=ignore" in arg)
        self.assertIn("onfail=ignore", sink)
        self.assertEqual(sink.count("select=v,a"), 1)
        self.assertNotIn("select=v,a:", sink)

    def test_preview_and_access_tees_keep_windows_safe_selectors(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            plan = _plan(root)
            preview = with_live_preview_tee(
                plan.ffmpeg_args,
                mux_format=plan.mux_format,
                output_path=plan.output_path,
                audio_select=plan.tee_audio_select,
            )
            args = with_access_mp4_output(
                preview, plan=plan, output_partial=root / "access.partial.mp4"
            )
        sinks = [arg for arg in args if "select=v,a" in arg]
        self.assertEqual(sum(arg.count("select=v,a") for arg in sinks), 3)
        self.assertTrue(all("a:0" not in arg for arg in sinks))

    def test_record_command_puts_access_then_framemd5_then_raw_timecode(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            plan = _plan(root)
            access = root / "access.partial.mp4"
            timecodes = root / "timecodes.partial.txt"
            command, backend = build_record_command(
                ffmpeg_path="ffmpeg-ma",
                plan=plan,
                device_name="DeckLink Studio 4K",
                display_mode="PAL",
                bit_depth="8 bit",
                video_connection="Component",
                audio_connection="Analog",
                prefer_decklink=True,
                access_mp4_partial=access,
                timecode_log_partial=timecodes,
            )

        self.assertEqual(backend, "decklink")
        input_index = command.index("-i")
        self.assertLess(command.index("-timecode_format"), input_index)
        self.assertLess(command.index(str(plan.output_path)), command.index(str(plan.frame_md5_path)))
        self.assertLess(command.index("[access_v]"), command.index(str(plan.frame_md5_path)))
        metadata_index = next(
            index for index, value in enumerate(command) if value.startswith("metadata=mode=print")
        )
        self.assertEqual(command[metadata_index - 3 : metadata_index], ["0:v:0", "-an", "-vf"])
        self.assertIn("timecodes.partial.txt", command[metadata_index])

    def test_post_capture_helper_maps_each_delivery_audio_track(self):
        command = build_post_capture_access_command(
            ffmpeg_path="ffmpeg",
            source_path=Path("preservation.mkv"),
            output_partial=Path("access.partial.mp4"),
            display_mode="PAL",
            aspect_ratio="4/3",
            audio_track_channels=(2, 2),
        )
        self.assertIn("0:a:0", command)
        self.assertIn("0:a:1", command)
        self.assertEqual(command.count("-map"), 3)
        self.assertEqual(command[command.index("-movflags") + 1], "+write_colr+faststart")
        self.assertEqual(command[-3:], ["-f", "mp4", "access.partial.mp4"])


class AccessCapabilityTests(unittest.TestCase):
    def _capabilities(self, *, x264: bool = True) -> FFmpegCapabilities:
        encoders = {"ffv1", "pcm_s24le", "aac"}
        if x264:
            encoders.add("libx264")
        return FFmpegCapabilities(
            "ffmpeg-ma",
            frozenset(encoders),
            frozenset({"matroska", "mp4", "tee"}),
            frozenset({"decklink"}),
            filters=frozenset({"bwdif", "format", "metadata", "setparams"}),
        )

    def test_access_requires_capture_x264_and_non_mp4_preservation(self):
        supported = validate_encode_combination(
            self._capabilities(),
            container="Matroska",
            video_codec="FFV1 version 3",
            audio_codec="24-bit PCM",
            bit_depth="8 bit",
            access_mp4=True,
        )
        self.assertTrue(supported.ok)
        self.assertTrue(self._capabilities().supports_access_mp4)

        missing = validate_encode_combination(
            self._capabilities(x264=False),
            container="Matroska",
            video_codec="FFV1 version 3",
            audio_codec="24-bit PCM",
            bit_depth="8 bit",
            access_mp4=True,
        )
        self.assertFalse(missing.ok)
        self.assertIn("libx264", missing.message)

        primary_mp4 = validate_encode_combination(
            self._capabilities(),
            container="MP4",
            video_codec="h264",
            audio_codec="AAC",
            bit_depth="8 bit",
            access_mp4=True,
        )
        self.assertFalse(primary_mp4.ok)
        self.assertIn("MP4 preservation", primary_mp4.message)

        self.assertTrue(self._capabilities().supports_timecode_metadata)

    def test_selected_timecode_output_requires_metadata_filter(self):
        capabilities = self._capabilities()
        unsupported = FFmpegCapabilities(
            capabilities.ffmpeg_path,
            capabilities.encoders,
            capabilities.muxers,
            capabilities.devices,
            filters=frozenset({"bwdif", "format"}),
        )
        result = validate_encode_combination(
            unsupported,
            container="Matroska",
            video_codec="FFV1 version 3",
            audio_codec="24-bit PCM",
            bit_depth="8 bit",
            timecode_vtt=True,
        )
        self.assertFalse(result.ok)
        self.assertIn("metadata", result.message)

    def test_filter_capability_parser_accepts_ffmpeg_listing_flags(self):
        filters = parse_ffmpeg_filters(
            " TS. bwdif V->V Deinterlace\n"
            " ... format V->V Convert pixel formats\n"
            " .. setparams V->V Set frame metadata\n"
        )
        self.assertEqual(filters, {"bwdif", "format", "setparams"})


class AccessValidationTests(unittest.TestCase):
    def _probe(self, *, audio_tracks: int = 2) -> subprocess.CompletedProcess[str]:
        streams = [
            {
                "codec_type": "video",
                "codec_name": "h264",
                "pix_fmt": "yuv420p",
                "width": 720,
                "height": 576,
                "r_frame_rate": "50/1",
                "avg_frame_rate": "50/1",
                "display_aspect_ratio": "4:3",
                "field_order": "progressive",
                "color_primaries": "bt470bg",
                "color_transfer": "bt709",
                "color_space": "bt470bg",
                "color_range": "tv",
            },
            *(
                {"codec_type": "audio", "codec_name": "aac", "channels": 2}
                for _ in range(audio_tracks)
            ),
        ]
        return subprocess.CompletedProcess([], 0, json.dumps({"streams": streams}), "")

    def test_validator_checks_streams_and_faststart_atom_order(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "access.mp4"
            path.write_bytes(_box(b"ftyp") + _box(b"moov") + _box(b"mdat"))
            with patch("app.ffmpeg.validation.subprocess.run", return_value=self._probe()):
                result = verify_access_mp4(
                    "ffprobe",
                    path,
                    display_mode="PAL",
                    aspect_ratio="4/3",
                    expected_audio_channels=(2, 2),
                )
        self.assertTrue(result.valid, result.errors)

    def test_validator_rejects_wrong_audio_topology_and_non_faststart(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "access.mp4"
            path.write_bytes(_box(b"ftyp") + _box(b"mdat") + _box(b"moov"))
            self.assertFalse(mp4_has_faststart(path))
            with patch(
                "app.ffmpeg.validation.subprocess.run",
                return_value=self._probe(audio_tracks=1),
            ):
                result = verify_access_mp4(
                    "ffprobe",
                    path,
                    display_mode="PAL",
                    aspect_ratio="4/3",
                    expected_audio_channels=(2, 2),
                )
        self.assertFalse(result.valid)
        self.assertTrue(any("audio track(s)" in error for error in result.errors))
        self.assertTrue(any("faststart" in error for error in result.errors))


@pytest.mark.integration
class AccessSyntheticIntegrationTests(unittest.TestCase):
    def test_metadata_print_output_preserves_raw_frame_timecode(self):
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            self.skipTest("FFmpeg is not installed")
        capabilities = probe_ffmpeg_capabilities(ffmpeg)
        if not capabilities.supports_timecode_metadata:
            self.skipTest("FFmpeg lacks the metadata filter")

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "timecodes.partial.txt"
            graph = (
                "testsrc2=size=64x64:rate=25:duration=0.12,"
                "metadata=mode=add:key=timecode:value='10\\:00\\:00\\:00'"
            )
            command = [
                ffmpeg,
                "-hide_banner",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                graph,
                *build_timecode_metadata_output_args(path),
            ]
            proc = subprocess.run(
                command, capture_output=True, text=True, timeout=30
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            report = parse_ffmpeg_timecode_log_file(path)

        self.assertEqual(len(report.entries), 3)
        self.assertEqual(report.issues, ())
        self.assertEqual(
            [entry.timecode for entry in report.timecode_entries],
            ["10:00:00:00", "10:00:00:00", "10:00:00:00"],
        )

    def test_pal_two_stereo_access_branch_with_real_ffmpeg(self):
        ffmpeg = shutil.which("ffmpeg")
        ffprobe = shutil.which("ffprobe")
        if not ffmpeg or not ffprobe:
            self.skipTest("FFmpeg/ffprobe are not installed")
        capabilities = probe_ffmpeg_capabilities(ffmpeg)
        if not capabilities.supports_access_mp4:
            self.skipTest("FFmpeg lacks the Access MP4 encoder/filter set")

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            plan = _plan(root)
            access = root / "access.partial.mp4"
            timecode_log = root / "timecodes.partial.txt"
            output_args = with_access_mp4_output(
                plan.ffmpeg_args, plan=plan, output_partial=access
            )
            output_args.extend(build_timecode_metadata_output_args(timecode_log))
            graph = (
                "testsrc2=size=720x576:rate=25,format=uyvy422[out0];"
                "anullsrc=channel_layout=7.1:sample_rate=48000[out1]"
            )
            command = [
                ffmpeg,
                "-hide_banner",
                "-v",
                "error",
                "-n",
                "-f",
                "lavfi",
                "-t",
                "0.20",
                "-i",
                graph,
                *output_args,
            ]
            proc = subprocess.run(
                command, capture_output=True, text=True, timeout=60
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue(timecode_log.is_file())
            result = verify_access_mp4(
                ffprobe,
                access,
                display_mode="PAL",
                aspect_ratio="4/3",
                expected_audio_channels=(2, 2),
            )
            post_access = root / "post-access.partial.mp4"
            post_command = build_post_capture_access_command(
                ffmpeg_path=ffmpeg,
                source_path=plan.output_path,
                output_partial=post_access,
                display_mode="PAL",
                aspect_ratio="4/3",
                audio_track_channels=(2, 2),
            )
            post_proc = subprocess.run(
                post_command, capture_output=True, text=True, timeout=60
            )
            self.assertEqual(post_proc.returncode, 0, post_proc.stderr)
            post_result = verify_access_mp4(
                ffprobe,
                post_access,
                display_mode="PAL",
                aspect_ratio="4/3",
                expected_audio_channels=(2, 2),
            )
        self.assertTrue(result.valid, result.errors)
        self.assertTrue(post_result.valid, post_result.errors)


if __name__ == "__main__":
    unittest.main()
