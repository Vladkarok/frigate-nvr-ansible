import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import textwrap
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
WATCHDOG_FILES = REPO_ROOT / "ansible/roles/frigate_watchdog/files"
GROUP_VARS = REPO_ROOT / "ansible/group_vars/all/main.yml"
WATCHDOG_TEMPLATE = REPO_ROOT / "ansible/roles/frigate_watchdog/templates/frigate-recording-watchdog.sh.j2"


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


seg = load("frigate_segment_check", WATCHDOG_FILES / "frigate-segment-check.py")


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


_plugin_loader_ready = False


def render_watchdog(overrides: dict) -> tuple[str, dict]:
    """Render the watchdog template with the real group_vars plus overrides.

    Returns the script text and the resolved variables it was rendered with.
    """
    global _plugin_loader_ready
    from ansible.parsing.dataloader import DataLoader
    from ansible.plugins.loader import init_plugin_loader
    from ansible.template import Templar

    try:
        from ansible.template import trust_as_template
    except ImportError:  # ansible-core < 2.19
        def trust_as_template(value):
            return value

    if not _plugin_loader_ready:
        init_plugin_loader()
        _plugin_loader_ready = True
    loader = DataLoader()
    raw_vars = loader.load_from_file(str(GROUP_VARS), trusted_as_template=True)
    templar = Templar(loader=loader, variables=raw_vars)
    resolved = templar.template(raw_vars)
    resolved.update(overrides)
    templar.available_variables = resolved
    return templar.template(trust_as_template(WATCHDOG_TEMPLATE.read_text())), resolved


# Frame-read failure lines as Frigate prints them, one per camera retry.
LEGACY_OFFLINE_LINE = "[2026-07-05 10:00:{sec:02d}] frigate.video                  ERROR   : {cam}: Unable to read frames from ffmpeg process."
FFMPEG_OFFLINE_LINE = "[2026-12-18 15:25:{sec:02d}] frigate.video.ffmpeg           ERROR   : {cam}: Unable to read frames from ffmpeg process."


def offline_logs(cam: str, count: int, template: str = FFMPEG_OFFLINE_LINE) -> str:
    return "\n".join(template.format(cam=cam, sec=i) for i in range(count))


def _gnu_tools_available() -> bool:
    if not shutil.which("bash"):
        return False
    try:
        grep = subprocess.run(["grep", "-P", r"\d"], input="1", capture_output=True, text=True)
        date = subprocess.run(["date", "-d", "-1 hour"], capture_output=True, text=True)
    except OSError:
        return False
    return grep.returncode == 0 and date.returncode == 0


@unittest.skipUnless(_gnu_tools_available(), "needs bash, GNU grep (-P) and GNU date")
class WatchdogScriptTests(unittest.TestCase):
    """Run the rendered watchdog script against stubbed docker/notify/segment-check."""

    CAMERAS = ("front_door", "back_yard")

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.stub = self.tmp / "stub"
        self.bin = self.tmp / "bin"
        self.state = self.tmp / "state"
        for d in (self.stub, self.bin, self.state):
            d.mkdir()
        self.logs_file = self.stub / "logs.txt"
        self.segment_file = self.stub / "segment.tsv"
        self.segment_rc = self.stub / "segment.rc"
        self.notify_log = self.stub / "notify.log"
        self.logs_file.write_text("")
        self.segment_file.write_text("")
        self.segment_rc.write_text("0")

        self._write_exec(self.bin / "docker", f"""
            #!/usr/bin/env bash
            case "$1" in
              inspect)
                case "$3" in
                  *StartedAt*) date -u -d '-1 hour' +%Y-%m-%dT%H:%M:%S.000000000Z ;;
                  *Running*) echo true ;;
                esac ;;
              logs) cat '{self.logs_file}' ;;
              restart) echo restart >> '{self.stub}/restarts' ;;
              *) exit 1 ;;
            esac
        """)
        notify = self._write_exec(self.stub / "notify", f"""
            #!/usr/bin/env bash
            [ "$1" = --flush ] && exit 0
            printf '%s\\n' "$*" >> '{self.notify_log}'
        """)
        segment = self._write_exec(self.stub / "segment-check", f"""
            #!/usr/bin/env bash
            cat '{self.segment_file}'
            exit "$(cat '{self.segment_rc}')"
        """)

        overrides = {
            "frigate_watchdog_state_dir": str(self.state),
            "frigate_storage_root": str(self.tmp / "storage"),
            "frigate_media_disk_label": "",
            "frigate_watchdog_disk_paths": [str(self.tmp)],
            "frigate_watchdog_disk_threshold_percent": 101,
            "frigate_watchdog_healthcheck_url": "",
            "frigate_cameras": [{"name": c} for c in self.CAMERAS],
        }
        rendered, resolved = render_watchdog(overrides)
        for real, fake in (
            ('notify="/usr/local/bin/frigate-notify"', f'notify="{notify}"'),
            ('segment_check="/usr/local/bin/frigate-segment-check"', f'segment_check="{segment}"'),
        ):
            self.assertEqual(rendered.count(real), 1, real)
            rendered = rendered.replace(real, fake)
        self.script = self.tmp / "watchdog.sh"
        self.script.write_text(rendered)
        self.offline_threshold = int(resolved["frigate_watchdog_offline_threshold"])
        self.segment_offline_threshold = int(resolved["frigate_watchdog_segment_offline_threshold"])

    def tearDown(self):
        self._tmp.cleanup()

    @staticmethod
    def _write_exec(path: Path, body: str) -> Path:
        path.write_text(textwrap.dedent(body).lstrip())
        path.chmod(0o755)
        return path

    def run_watchdog(self, logs: str = "", segment: dict | None = None, segment_rc: int = 0) -> list[str]:
        """Run one watchdog cycle; return the notifications it sent."""
        self.logs_file.write_text(logs + ("\n" if logs else ""))
        rows = segment if segment is not None else {c: ("ok", "00.00.mp4") for c in self.CAMERAS}
        self.segment_file.write_text("".join(f"{c}\t{s}\t{r}\n" for c, (s, r) in rows.items()))
        self.segment_rc.write_text(str(segment_rc))
        before = self.notify_log.read_text().splitlines() if self.notify_log.exists() else []
        env = dict(os.environ, PATH=f"{self.bin}:{os.environ['PATH']}")
        proc = subprocess.run(
            ["bash", str(self.script)], env=env, capture_output=True, text=True, timeout=60
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("unbound variable", proc.stderr)
        self.assertNotIn("syntax error", proc.stderr)
        after = self.notify_log.read_text().splitlines() if self.notify_log.exists() else []
        return after[len(before):]

    def segment(self, **statuses) -> dict:
        rows = {c: ("ok", "00.00.mp4") for c in self.CAMERAS}
        for cam, status in statuses.items():
            reason = "camera_fps is 0 and recordings stopped (latest 01.00.mp4 is 400s old)" if status == "offline" else "00.00.mp4"
            rows[cam] = (status, reason)
        return rows

    def offline_alerts(self, sent, cam):
        return [m for m in sent if m.startswith(f"camera {cam} appears offline")]

    def test_rendered_script_passes_bash_syntax_check(self):
        proc = subprocess.run(["bash", "-n", str(self.script)], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_frigate_018_ffmpeg_sublogger_triggers_offline_alert_and_recovery(self):
        logs = offline_logs("front_door", self.offline_threshold)
        sent = self.run_watchdog(logs, self.segment(front_door="offline"))
        self.assertEqual(len(self.offline_alerts(sent, "front_door")), 1, sent)
        self.assertIn(f"{self.offline_threshold} frame-read failures", sent[0])
        self.assertTrue((self.state / "offline_front_door").exists())

        # Still failing: no repeat alert.
        self.assertEqual(self.run_watchdog(logs, self.segment(front_door="offline")), [])

        # Camera back: logs quiet and segment check healthy -> one recovery.
        sent = self.run_watchdog("", self.segment())
        self.assertEqual(sent, ["camera front_door is back online"])
        self.assertEqual(sorted(p.name for p in self.state.glob("*offline*")), [])
        self.assertEqual(self.run_watchdog("", self.segment()), [])

    def test_legacy_frigate_video_logger_still_matches(self):
        logs = offline_logs("back_yard", self.offline_threshold, LEGACY_OFFLINE_LINE)
        sent = self.run_watchdog(logs, self.segment(back_yard="offline"))
        self.assertEqual(len(self.offline_alerts(sent, "back_yard")), 1, sent)
        self.assertEqual(self.offline_alerts(sent, "front_door"), [])
        self.assertEqual(self.run_watchdog("", self.segment()), ["camera back_yard is back online"])

    def test_below_log_threshold_does_not_alert(self):
        logs = offline_logs("front_door", self.offline_threshold - 1)
        self.assertEqual(self.run_watchdog(logs, self.segment()), [])

    def test_unrelated_logger_and_camera_prefix_do_not_match(self):
        logs = "\n".join(
            [
                offline_logs("front_door", self.offline_threshold).replace("frigate.video.ffmpeg", "frigate.videox    "),
                offline_logs("front_door_2", self.offline_threshold),
            ]
        )
        self.assertEqual(self.run_watchdog(logs, self.segment()), [])

    def test_segment_offline_fallback_alerts_only_after_threshold(self):
        # Logs in a format no regex knows (simulates a future Frigate rename).
        logs = "[2026-12-18 15:25:55] frigate.capture  ERROR : front_door: camera stream lost"
        for _ in range(self.segment_offline_threshold - 1):
            self.assertEqual(self.run_watchdog(logs, self.segment(front_door="offline")), [])
        self.assertEqual(
            (self.state / "segment_offline_front_door").read_text().strip(),
            str(self.segment_offline_threshold - 1),
        )
        sent = self.run_watchdog(logs, self.segment(front_door="offline"))
        self.assertEqual(len(sent), 1, sent)
        self.assertTrue(sent[0].startswith("camera front_door appears offline"))
        self.assertIn(f"{self.segment_offline_threshold} consecutive checks", sent[0])
        # Outage continues: no repeat alert.
        for _ in range(3):
            self.assertEqual(self.run_watchdog(logs, self.segment(front_door="offline")), [])
        # Recovery fires once and clears all offline state.
        self.assertEqual(self.run_watchdog("", self.segment()), ["camera front_door is back online"])
        self.assertEqual(sorted(p.name for p in self.state.glob("*offline*")), [])

    def test_brief_outage_below_segment_threshold_resets_counter(self):
        for _ in range(self.segment_offline_threshold - 1):
            self.assertEqual(self.run_watchdog("", self.segment(front_door="offline")), [])
        self.assertEqual(self.run_watchdog("", self.segment()), [])
        self.assertFalse((self.state / "segment_offline_front_door").exists())
        # A new outage starts counting from zero again.
        for _ in range(self.segment_offline_threshold - 1):
            self.assertEqual(self.run_watchdog("", self.segment(front_door="offline")), [])

    def test_no_double_alert_when_log_alert_fired_first(self):
        logs = offline_logs("front_door", self.offline_threshold)
        sent = self.run_watchdog(logs, self.segment(front_door="offline"))
        self.assertEqual(len(self.offline_alerts(sent, "front_door")), 1)
        for _ in range(self.segment_offline_threshold + 2):
            self.assertEqual(self.run_watchdog(logs, self.segment(front_door="offline")), [])

    def test_no_double_alert_when_segment_fallback_fired_first(self):
        for _ in range(self.segment_offline_threshold):
            sent = self.run_watchdog("", self.segment(front_door="offline"))
        self.assertEqual(len(self.offline_alerts(sent, "front_door")), 1)
        # Frigate's log lines now start matching too: still a single alert.
        logs = offline_logs("front_door", self.offline_threshold + 2)
        self.assertEqual(self.run_watchdog(logs, self.segment(front_door="offline")), [])

    def test_no_recovery_while_segment_check_still_reports_offline(self):
        logs = offline_logs("front_door", self.offline_threshold)
        self.run_watchdog(logs, self.segment(front_door="offline"))
        # Log window went quiet but recordings are still stopped: stay offline.
        for _ in range(3):
            self.assertEqual(self.run_watchdog("", self.segment(front_door="offline")), [])
        self.assertTrue((self.state / "offline_front_door").exists())
        self.assertEqual(self.run_watchdog("", self.segment()), ["camera front_door is back online"])

    def test_no_recovery_while_segment_helper_fails(self):
        logs = offline_logs("front_door", self.offline_threshold)
        self.run_watchdog(logs, self.segment(front_door="offline"))
        self.assertEqual(self.run_watchdog("", segment={}, segment_rc=1), [])
        self.assertTrue((self.state / "offline_front_door").exists())
        self.assertEqual(self.run_watchdog("", self.segment()), ["camera front_door is back online"])

    def test_no_recovery_while_logs_still_report_failures(self):
        for _ in range(self.segment_offline_threshold):
            self.run_watchdog("", self.segment(front_door="offline"))
        # Recordings resumed but frame reads still fail within the window.
        logs = offline_logs("front_door", 1)
        self.assertEqual(self.run_watchdog(logs, self.segment()), [])
        self.assertEqual(self.run_watchdog("", self.segment()), ["camera front_door is back online"])

    def test_record_disabled_camera_recovers_on_logs_alone(self):
        logs = offline_logs("back_yard", self.offline_threshold)
        only_front = {"front_door": ("ok", "00.00.mp4")}
        self.assertEqual(len(self.run_watchdog(logs, only_front)), 1)
        self.assertEqual(self.run_watchdog("", only_front), ["camera back_yard is back online"])

    def test_removed_camera_state_is_cleaned_up_silently(self):
        for name in ("offline_old_cam", "segment_offline_old_cam", "segment_offline_front_door"):
            (self.state / name).write_text("7\n")
        # Old camera keeps showing up in stale logs; it must not alert either.
        logs = offline_logs("old_cam", self.offline_threshold)
        self.assertEqual(self.run_watchdog(logs, self.segment()), [])
        self.assertEqual(sorted(p.name for p in self.state.glob("*offline*")), [])

    def test_two_cameras_are_tracked_independently(self):
        logs = offline_logs("front_door", self.offline_threshold)
        sent = self.run_watchdog(logs, self.segment(front_door="offline", back_yard="offline"))
        self.assertEqual(len(self.offline_alerts(sent, "front_door")), 1)
        self.assertEqual(self.offline_alerts(sent, "back_yard"), [])
        for _ in range(self.segment_offline_threshold - 1):
            sent = self.run_watchdog(logs, self.segment(front_door="offline", back_yard="offline"))
        self.assertEqual(len(sent), 1, sent)
        self.assertTrue(sent[0].startswith("camera back_yard appears offline"), sent)
        sent = self.run_watchdog("", self.segment(back_yard="offline"))
        self.assertEqual(sent, ["camera front_door is back online"])


if __name__ == "__main__":
    unittest.main()
