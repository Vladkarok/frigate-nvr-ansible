import importlib.util
import os
from pathlib import Path
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1] / "ansible/roles/frigate_watchdog/files"


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


seg = load("frigate_segment_check", ROOT / "frigate-segment-check.py")


class EvaluateProbeTests(unittest.TestCase):
    def test_healthy_hevc_aac_segment_passes(self):
        probe = {
            "format": {"duration": "12.019133"},
            "streams": [
                {"codec_type": "video", "codec_name": "hevc", "start_time": "0.000000", "duration": "12.019133"},
                {"codec_type": "audio", "codec_name": "aac", "start_time": "0.097000", "duration": "11.922000"},
            ],
        }
        self.assertIsNone(seg.evaluate_probe(probe))

    def test_video_only_segment_passes(self):
        probe = {
            "format": {"duration": "10.000000"},
            "streams": [
                {"codec_type": "video", "codec_name": "h264", "start_time": "0.000000", "duration": "10.000000"},
            ],
        }
        self.assertIsNone(seg.evaluate_probe(probe, expect_audio=False))

    def test_detects_missing_expected_audio_stream(self):
        probe = {
            "format": {"duration": "10.000000"},
            "streams": [
                {"codec_type": "video", "codec_name": "hevc", "start_time": "0.000000", "duration": "10.000000"},
            ],
        }
        problem = seg.evaluate_probe(probe, expect_audio=True)
        self.assertEqual(problem, "missing expected audio stream")

    def test_detects_partial_audio_in_long_segment(self):
        # 1.1s audio in a 10s video must fail proportional coverage (>= 50%).
        probe = {
            "format": {"duration": "10.000000"},
            "streams": [
                {"codec_type": "video", "codec_name": "hevc", "start_time": "0.000000", "duration": "10.000000"},
                {"codec_type": "audio", "codec_name": "aac", "start_time": "0.000000", "duration": "1.100000"},
            ],
        }
        problem = seg.evaluate_probe(probe, expect_audio=True)
        self.assertIsNotNone(problem)
        self.assertIn("truncated audio", problem)

    def test_detects_one_frame_audio_hole(self):
        # Exact signature that triggers a Chrome hls.js stall loop.
        probe = {
            "format": {"duration": "12.019133"},
            "streams": [
                {"codec_type": "video", "codec_name": "hevc", "start_time": "0.000000", "duration": "12.019133"},
                {"codec_type": "audio", "codec_name": "aac", "start_time": "0.000000", "duration": "0.000063"},
            ],
        }
        problem = seg.evaluate_probe(probe)
        self.assertIsNotNone(problem)
        self.assertIn("truncated audio", problem)

    def test_detects_one_frame_audio_hole_in_short_segment(self):
        probe = {
            "format": {"duration": "3.500000"},
            "streams": [
                {"codec_type": "video", "codec_name": "hevc", "start_time": "0.000000", "duration": "3.500000"},
                {"codec_type": "audio", "codec_name": "aac", "start_time": "0.000000", "duration": "0.000063"},
            ],
        }
        problem = seg.evaluate_probe(probe)
        self.assertIsNotNone(problem)
        self.assertIn("truncated audio", problem)

    def test_detects_pts_blowup_container_duration(self):
        # Exact signature after repeated go2rtc EOFs (+23h audio start).
        probe = {
            "format": {"duration": "82918.155000"},
            "streams": [
                {"codec_type": "video", "codec_name": "hevc", "start_time": "0.000000", "duration": "0.041100"},
                {"codec_type": "audio", "codec_name": "aac", "start_time": "82914.315000", "duration": "3.840000"},
            ],
        }
        problem = seg.evaluate_probe(probe)
        self.assertIsNotNone(problem)
        self.assertIn("container duration", problem)

    def test_detects_short_video_duration(self):
        probe = {
            "format": {"duration": "4.000000"},
            "streams": [
                {"codec_type": "video", "codec_name": "hevc", "start_time": "0.000000", "duration": "0.041100"},
                {"codec_type": "audio", "codec_name": "aac", "start_time": "0.000000", "duration": "3.900000"},
            ],
        }
        problem = seg.evaluate_probe(probe)
        self.assertIsNotNone(problem)
        self.assertIn("video duration too short", problem)

    def test_detects_missing_video_stream(self):
        probe = {
            "format": {"duration": "10.000000"},
            "streams": [
                {"codec_type": "audio", "codec_name": "aac", "start_time": "0.000000", "duration": "10.000000"},
            ],
        }
        self.assertEqual(seg.evaluate_probe(probe), "missing video stream")

    def test_detects_large_av_start_offset(self):
        probe = {
            "format": {"duration": "25.000000"},
            "streams": [
                {"codec_type": "video", "codec_name": "hevc", "start_time": "0.000000", "duration": "10.000000"},
                {"codec_type": "audio", "codec_name": "aac", "start_time": "15.000000", "duration": "10.000000"},
            ],
        }
        problem = seg.evaluate_probe(probe)
        self.assertIsNotNone(problem)
        self.assertIn("timestamp offset", problem)


class CheckCamerasTests(unittest.TestCase):
    def _touch(self, path: Path, mtime: float) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"mp4")
        os.utime(path, (mtime, mtime))
        return path

    def test_finds_newest_segment_across_dates_and_hours(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._touch(root / "2026-12-15/23/outdoor_cam/59.50.mp4", 1000)
            newest = self._touch(root / "2026-12-16/00/outdoor_cam/00.10.mp4", 1020)
            self._touch(root / "2026-12-16/00/outdoor_cam/00.00.mp4", 1010)
            self._touch(root / "not-a-date/99/outdoor_cam/99.99.mp4", 2000)
            self.assertEqual(seg.find_latest_segment(root, "outdoor_cam"), newest)

    def test_skips_unsettled_file_modified_within_five_seconds(self):
        now = 1_800_000_000.0
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settled = self._touch(root / "2026-12-16/19/outdoor_cam/10.00.mp4", now - 12)
            self._touch(root / "2026-12-16/19/outdoor_cam/10.10.mp4", now - 1)
            self.assertEqual(seg.find_latest_segment(root, "outdoor_cam", now=now), settled)

    def test_skips_offline_and_disabled_and_flags_stale_and_corrupt(self):
        now = 1_800_000_000.0
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._touch(root / "2026-12-16/19/indoor_cam/10.00.mp4", now - 15)
            self._touch(root / "2026-12-16/19/outdoor_cam/05.00.mp4", now - 400)
            self._touch(root / "2026-12-16/19/corrupt_cam/10.00.mp4", now - 10)
            self._touch(root / "2026-12-16/19/EventCam/01.00.mp4", now - 900)
            self._touch(root / "2026-12-16/19/StalledDetect/10.00.mp4", now - 15)
            self._touch(root / "2026-12-16/19/OfflineCam/01.00.mp4", now - 400)

            config = {
                "cameras": {
                    "indoor_cam": {"enabled": True, "record": {"enabled": True, "continuous": {"days": 11}}, "detect": {"enabled": True}, "ffmpeg": {"output_args": {"record": "preset-record-generic-audio-copy"}}},
                    "outdoor_cam": {"enabled": True, "record": {"enabled": True, "continuous": {"days": 11}}, "detect": {"enabled": True}},
                    "corrupt_cam": {"enabled": True, "record": {"enabled": True, "continuous": {"days": 11}}, "detect": {"enabled": True}},
                    "EventCam": {"enabled": True, "record": {"enabled": True, "continuous": {"days": 0}}, "detect": {"enabled": True}},
                    "StalledDetect": {"enabled": True, "record": {"enabled": True, "continuous": {"days": 11}}, "detect": {"enabled": True}},
                    "MissingStats": {"enabled": True, "record": {"enabled": True, "continuous": {"days": 11}}, "detect": {"enabled": True}},
                    "OfflineCam": {"enabled": True, "record": {"enabled": True, "continuous": {"days": 11}}, "detect": {"enabled": True}},
                    "DisabledCam": {"enabled": False, "record": {"enabled": True, "continuous": {"days": 11}}, "detect": {"enabled": True}},
                    "NoRecordCam": {"enabled": True, "record": {"enabled": False, "continuous": {"days": 0}}, "detect": {"enabled": True}},
                }
            }
            stats = {
                "cameras": {
                    "indoor_cam": {"camera_fps": 7.0},
                    "outdoor_cam": {"camera_fps": 6.0},
                    "corrupt_cam": {"camera_fps": 5.0},
                    "EventCam": {"camera_fps": 5.0},
                    "StalledDetect": {"camera_fps": 0.0},
                    "OfflineCam": {"camera_fps": 0.0},
                }
            }

            def fake_probe(rel):
                if rel.endswith(("indoor_cam/10.00.mp4", "EventCam/01.00.mp4", "StalledDetect/10.00.mp4")):
                    return {
                        "format": {"duration": "10.0"},
                        "streams": [
                            {"codec_type": "video", "start_time": "0.0", "duration": "10.0"},
                            {"codec_type": "audio", "start_time": "0.1", "duration": "9.9"},
                        ],
                    }
                return {
                    "format": {"duration": "10.0"},
                    "streams": [
                        {"codec_type": "video", "start_time": "0.0", "duration": "10.0"},
                        {"codec_type": "audio", "start_time": "0.0", "duration": "0.000063"},
                    ],
                }

            results = seg.check_cameras(
                container="frigate",
                recordings_root=root,
                now=now,
                config=config,
                stats=stats,
                probe_fn=fake_probe,
            )

            self.assertEqual(
                set(results.keys()),
                {"indoor_cam", "outdoor_cam", "corrupt_cam", "EventCam", "StalledDetect", "MissingStats", "OfflineCam"},
            )
            self.assertEqual(results["indoor_cam"]["status"], "ok")
            self.assertEqual(results["EventCam"]["status"], "ok")
            self.assertEqual(results["outdoor_cam"]["status"], "bad")
            self.assertIn("stale", results["outdoor_cam"]["reason"])
            self.assertEqual(results["corrupt_cam"]["status"], "bad")
            self.assertIn("truncated audio", results["corrupt_cam"]["reason"])
            self.assertEqual(results["StalledDetect"]["status"], "bad")
            self.assertIn("detect stream stalled", results["StalledDetect"]["reason"])
            self.assertEqual(results["MissingStats"]["status"], "bad")
            self.assertIn("missing from /api/stats", results["MissingStats"]["reason"])
            self.assertEqual(results["OfflineCam"]["status"], "offline")

    def test_detect_disabled_with_detect_role_input_still_tracks_offline_and_stall(self):
        now = 1_800_000_000.0
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._touch(root / "2026-12-16/19/OfflineCam/01.00.mp4", now - 400)
            self._touch(root / "2026-12-16/19/StalledCam/10.00.mp4", now - 15)
            config = {
                "cameras": {
                    "OfflineCam": {
                        "enabled": True,
                        "detect": {"enabled": False},
                        "record": {"enabled": True, "continuous": {"days": 14}},
                        "ffmpeg": {"inputs": [{"roles": ["record"]}, {"roles": ["detect"]}]},
                    },
                    "StalledCam": {
                        "enabled": True,
                        "detect": {"enabled": False},
                        "record": {"enabled": True, "continuous": {"days": 14}},
                        "ffmpeg": {"inputs": [{"roles": ["record"]}, {"roles": ["detect"]}]},
                    },
                }
            }
            stats = {"cameras": {"OfflineCam": {"camera_fps": 0.0}, "StalledCam": {"camera_fps": 0.0}}}
            good_probe = lambda rel: {
                "format": {"duration": "10.0"},
                "streams": [
                    {"codec_type": "video", "start_time": "0.0", "duration": "10.0"},
                    {"codec_type": "audio", "start_time": "0.1", "duration": "9.9"},
                ],
            }
            results = seg.check_cameras(
                container="frigate",
                recordings_root=root,
                now=now,
                config=config,
                stats=stats,
                probe_fn=good_probe,
            )
            self.assertEqual(results["OfflineCam"]["status"], "offline")
            self.assertEqual(results["StalledCam"]["status"], "bad")
            self.assertIn("detect stream stalled", results["StalledCam"]["reason"])

    def test_newly_offline_camera_before_max_age_reports_offline_not_detect_stall(self):
        # Regression: with max_age=240s and a 60s watchdog interval, a camera that
        # went offline 1-3 minutes ago used to trip 3 consecutive "detect stream
        # stalled" checks before age > 240s switched it to offline.
        now = 1_800_000_000.0
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._touch(root / "2026-12-17/10/indoor_cam/32.11.mp4", now - 90)
            config = {
                "cameras": {
                    "indoor_cam": {
                        "enabled": True,
                        "detect": {"enabled": False},
                        "record": {"enabled": True, "continuous": {"days": 14}},
                        "ffmpeg": {"inputs": [{"roles": ["record"]}, {"roles": ["detect"]}]},
                    }
                }
            }
            stats = {"cameras": {"indoor_cam": {"camera_fps": 0.0}}}
            probe_called = False

            def should_not_probe(_rel):
                nonlocal probe_called
                probe_called = True
                return {}

            results = seg.check_cameras(
                container="frigate",
                recordings_root=root,
                max_age=240.0,
                now=now,
                config=config,
                stats=stats,
                probe_fn=should_not_probe,
            )
            self.assertEqual(results["indoor_cam"]["status"], "offline")
            self.assertIn("recordings stopped", results["indoor_cam"]["reason"])
            self.assertFalse(probe_called)


if __name__ == "__main__":
    unittest.main()
