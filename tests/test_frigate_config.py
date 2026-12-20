"""Validate rendered Frigate config.yml for camera stream and recording settings."""

import importlib.util
from pathlib import Path
import unittest
from unittest.mock import patch

from ansible.parsing.dataloader import DataLoader
from ansible.plugins.loader import init_plugin_loader
from ansible.template import Templar
try:
    from ansible.template import trust_as_template
except ImportError:
    def trust_as_template(value):
        return value
import yaml

init_plugin_loader()

REPO_ROOT = Path(__file__).resolve().parents[1]
GROUP_VARS = REPO_ROOT / "ansible/group_vars/all/main.yml"
CONFIG_TEMPLATE = REPO_ROOT / "ansible/roles/frigate/templates/config.yml.j2"
COMPOSE_TEMPLATE = REPO_ROOT / "ansible/roles/frigate/templates/docker-compose.yml.j2"
NOTIFY_TEMPLATE = REPO_ROOT / "ansible/roles/frigate/templates/parking-notifier.json.j2"
SEGMENT_CHECK = REPO_ROOT / "ansible/roles/frigate_watchdog/files/frigate-segment-check.py"


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


seg = load_module("frigate_segment_check_cfg_test", SEGMENT_CHECK)


def render_template_text(template_path: Path, env_overrides: dict[str, str]) -> str:
    loader = DataLoader()
    raw_vars = loader.load_from_file(str(GROUP_VARS), trusted_as_template=True)
    templar = Templar(loader=loader, variables=raw_vars)
    with patch.dict("os.environ", env_overrides, clear=False):
        resolved = templar.template(raw_vars)
        templar.available_variables = resolved
        return templar.template(trust_as_template(template_path.read_text()))


def render_template(template_path: Path, env_overrides: dict[str, str]) -> dict:
    return yaml.safe_load(render_template_text(template_path, env_overrides))


def render_frigate_config(env_overrides: dict[str, str]) -> dict:
    return render_template(CONFIG_TEMPLATE, env_overrides)


class FrigateConfigTemplateTests(unittest.TestCase):
    def test_outdoor_and_indoor_cameras_render_expected_streams_and_record_args(self):
        cfg = render_frigate_config(
            {
                "FRIGATE_HOSTNAME": "frigate.example.test",
                "FRIGATE_CAMERA_1_LOGIN": "user1",
                "FRIGATE_CAMERA_1_PASSWORD": "pass1",
                "FRIGATE_CAMERA_1_ADDRESS": "192.0.2.10",
                "FRIGATE_CAMERA_2_LOGIN": "user2",
                "FRIGATE_CAMERA_2_PASSWORD": "pass2",
                "FRIGATE_CAMERA_2_ADDRESS": "192.0.2.20",
            }
        )

        # go2rtc HEVC-safe RTSP input template is rendered for ffmpeg_copy_opus
        self.assertIn("rtsp_fast", cfg["go2rtc"]["ffmpeg"])
        self.assertIn("-fpsprobesize 0", cfg["go2rtc"]["ffmpeg"]["rtsp_fast"])
        self.assertNotIn("-fflags nobuffer", cfg["go2rtc"]["ffmpeg"]["rtsp_fast"])
        self.assertIn("-analyzeduration 5000000", cfg["go2rtc"]["ffmpeg"]["rtsp_fast"])
        self.assertIn("-use_wallclock_as_timestamps 1", cfg["go2rtc"]["ffmpeg"]["rtsp_fast"])

        # outdoor_cam uses ffmpeg_copy_opus (main + on-demand sub live) and indoor_cam stays raw aac_opus
        streams = cfg["go2rtc"]["streams"]
        self.assertEqual(
            streams["outdoor_cam"][0],
            "ffmpeg:rtsp://user1:pass1@192.0.2.10/Streaming/Channels/101#backchannel=0#input=rtsp_fast#video=copy#audio=copy",
        )
        self.assertEqual(streams["outdoor_cam"][1], "ffmpeg:outdoor_cam#audio=opus")
        self.assertEqual(
            streams["outdoor_cam_sub"],
            ["rtsp://user1:pass1@192.0.2.10/Streaming/Channels/102#backchannel=0"],
        )
        self.assertEqual(
            streams["outdoor_cam_sub_live"],
            [
                "ffmpeg:outdoor_cam_sub#input=rtsp_fast#video=copy#audio=copy",
                "ffmpeg:outdoor_cam_sub_live#audio=opus",
            ],
        )
        self.assertEqual(
            streams["indoor_cam"][0],
            "rtsp://user2:pass2@192.0.2.20/Streaming/Channels/101#backchannel=0",
        )
        self.assertNotIn("indoor_cam_sub_live", streams)

        # Live stream mapping uses outdoor_cam_sub_live for outdoor_cam and indoor_cam_sub for indoor_cam
        self.assertEqual(cfg["cameras"]["outdoor_cam"]["live"]["streams"]["Sub Stream"], "outdoor_cam_sub_live")
        self.assertEqual(cfg["cameras"]["indoor_cam"]["live"]["streams"]["Sub Stream"], "indoor_cam_sub")

        # outdoor_cam record output_args is a list with uncorrupted single-backslash setts escaping
        outdoor_record = cfg["cameras"]["outdoor_cam"]["ffmpeg"]["output_args"]["record"]
        self.assertIsInstance(outdoor_record, list)
        self.assertIn("-bsf:v", outdoor_record)
        setts_arg = outdoor_record[outdoor_record.index("-bsf:v") + 1]
        self.assertEqual(
            setts_arg,
            r"setts=dts=if(eq(N\,0)\,if(eq(DTS\,NOPTS)\,0\,DTS)\,max(DTS\,PREV_OUTDTS+3400))"
            r":pts=if(eq(N\,0)\,if(eq(PTS\,NOPTS)\,0\,PTS)\,max(PTS\,PREV_OUTPTS+3400))",
        )
        self.assertEqual(
            cfg["cameras"]["indoor_cam"]["ffmpeg"]["output_args"]["record"],
            "preset-record-generic-audio-copy",
        )

        # Both cameras mask the bottom-left ticking timestamp; every
        # coordinate token must satisfy Frigate 0.18's lexicographic `<= "1.0"`
        # check (e.g. "1.000" > "1.0" triggers safe mode).
        for cam in ("outdoor_cam", "indoor_cam"):
            ts_mask = cfg["cameras"][cam]["motion"]["mask"]["timestamp"]
            self.assertEqual(ts_mask["coordinates"], "0.020,0.905,0.315,0.905,0.315,0.999,0.020,0.999")
            self.assertEqual(ts_mask["friendly_name"], "Timestamp")
            for token in ts_mask["coordinates"].split(","):
                self.assertFalse(token > "1.0", f"token {token!r} trips Frigate string > '1.0' check")

        # Internal MQTT broker is enabled for real-time sidecar events
        self.assertEqual(cfg["mqtt"], {"enabled": True, "host": "mosquitto", "port": 1883})

        # OpenVINO detector uses YOLOv9-c 320x320 ONNX with COCO-80 labelmap
        self.assertEqual(
            cfg["model"],
            {
                "model_type": "yolo-generic",
                "width": 320,
                "height": 320,
                "input_tensor": "nchw",
                "input_pixel_format": "rgb",
                "input_dtype": "float",
                "path": "/config/model_cache/yolov9-c-320.onnx",
                "labelmap_path": "/labelmap/coco-80.txt",
            },
        )

        # outdoor_cam runs lightweight 3 fps car detection + snapshots + two parking zones; indoor_cam stays off
        outdoor = cfg["cameras"]["outdoor_cam"]
        indoor = cfg["cameras"]["indoor_cam"]
        self.assertTrue(outdoor["detect"]["enabled"])
        self.assertEqual(outdoor["detect"]["fps"], 3)
        self.assertEqual(outdoor["detect"]["max_disappeared"], 90)
        self.assertEqual(outdoor["detect"]["stationary"]["interval"], 300)
        self.assertNotIn("skip_motion_threshold", outdoor["motion"])
        self.assertEqual(outdoor["motion"]["lightning_threshold"], 0.5)
        self.assertEqual(outdoor["objects"]["track"], ["car"])
        self.assertEqual(outdoor["objects"]["filters"]["car"], {"min_score": 0.5, "threshold": 0.65})
        self.assertTrue(outdoor["snapshots"]["enabled"])
        self.assertEqual(outdoor["snapshots"]["required_zones"], ["parking_left", "parking_right"])
        self.assertEqual(outdoor["review"]["alerts"]["required_zones"], ["parking_left", "parking_right"])
        self.assertEqual(set(outdoor["zones"].keys()), {"parking_left", "parking_right"})
        for zname, zcfg in outdoor["zones"].items():
            self.assertEqual(zcfg["loitering_time"], 15)
            self.assertEqual(zcfg["inertia"], 3)
            for token in zcfg["coordinates"].split(","):
                self.assertFalse(token > "1.0", f"zone {zname} token {token!r} trips Frigate > '1.0' check")

        self.assertFalse(indoor["detect"]["enabled"])
        self.assertNotIn("snapshots", indoor)
        self.assertNotIn("classification", cfg)

        # Segment health check still detects expected audio on both cameras
        self.assertTrue(seg.camera_expects_audio(cfg["cameras"]["outdoor_cam"]))
        self.assertTrue(seg.camera_expects_audio(cfg["cameras"]["indoor_cam"]))

    def test_parking_notifier_and_compose_render_cleanly(self):
        notify = render_template(
            NOTIFY_TEMPLATE,
            {
                "FRIGATE_HOSTNAME": "frigate.example.test",
                "TELEGRAM_BOT_TOKEN": "123:abc",
                "TELEGRAM_CHAT_ID": "111111111",
                "FRIGATE_NOTIFY_TELEGRAM_CHAT_ID": "-1000000001",
            },
        )
        self.assertEqual(notify["frigate_url"], "http://frigate:5000")
        self.assertEqual(notify["public_url"], "https://frigate.example.test")
        self.assertEqual(notify["mqtt"]["host"], "mosquitto")
        self.assertEqual(notify["mqtt"]["port"], 1883)
        self.assertEqual(notify["exclude_cameras"], ["indoor_cam"])
        self.assertEqual(notify["labels"], ["car"])
        self.assertEqual(notify["min_score"], 62.0)
        self.assertEqual(notify["telegram_bot_token"], "123:abc")

        zones = {z["zone"]: z for z in notify["zones"]}
        self.assertEqual(set(zones.keys()), {"parking_right", "parking_left"})
        self.assertEqual(zones["parking_right"]["chat_id"], -1000000001)
        self.assertTrue(zones["parking_right"]["track_departure"])
        self.assertEqual(zones["parking_right"]["departure_delay_seconds"], 60)
        self.assertEqual(zones["parking_left"]["chat_id"], 111111111)
        self.assertFalse(zones["parking_left"]["track_departure"])

        # Fallback to single chat when dedicated parking chat ID is unset
        notify_fallback = render_template(
            NOTIFY_TEMPLATE,
            {
                "FRIGATE_HOSTNAME": "frigate.example.test",
                "TELEGRAM_BOT_TOKEN": "123:abc",
                "TELEGRAM_CHAT_ID": "111111111",
                "FRIGATE_NOTIFY_TELEGRAM_CHAT_ID": "",
            },
        )
        fb_zones = {z["zone"]: z for z in notify_fallback["zones"]}
        self.assertEqual(fb_zones["parking_right"]["chat_id"], 111111111)
        self.assertTrue(fb_zones["parking_right"]["track_departure"])
        self.assertEqual(fb_zones["parking_left"]["chat_id"], 111111111)
        self.assertFalse(fb_zones["parking_left"]["track_departure"])

        compose_with_tg = render_template(
            COMPOSE_TEMPLATE,
            {
                "FRIGATE_HOSTNAME": "frigate.example.test",
                "TELEGRAM_BOT_TOKEN": "123:abc",
                "TELEGRAM_CHAT_ID": "999999",
            },
        )
        self.assertEqual(set(compose_with_tg["services"].keys()), {"mosquitto", "frigate", "parking-notifier"})
        self.assertNotIn("ports", compose_with_tg["services"]["mosquitto"])
        pn = compose_with_tg["services"]["parking-notifier"]
        self.assertNotIn("ports", pn)
        self.assertEqual(pn["user"], "10001:10001")
        self.assertEqual(pn["pull_policy"], "build")
        self.assertTrue(pn["build"]["context"].endswith("/parking-notifier-build"))
        self.assertTrue(pn["read_only"])
        self.assertEqual(pn["cap_drop"], ["ALL"])
        self.assertIn("healthcheck", pn)
        self.assertIn("127.0.0.1:8971:8971", compose_with_tg["services"]["frigate"]["ports"])

        # Fallback to single chat when only dedicated parking chat ID is set
        notify_parking_only = render_template(
            NOTIFY_TEMPLATE,
            {
                "FRIGATE_HOSTNAME": "frigate.example.test",
                "TELEGRAM_BOT_TOKEN": "123:abc",
                "TELEGRAM_CHAT_ID": "",
                "FRIGATE_NOTIFY_TELEGRAM_CHAT_ID": "-1000000001",
            },
        )
        po_zones = {z["zone"]: z for z in notify_parking_only["zones"]}
        self.assertEqual(po_zones["parking_right"]["chat_id"], -1000000001)
        self.assertEqual(po_zones["parking_left"]["chat_id"], -1000000001)

        compose_no_tg = render_template(
            COMPOSE_TEMPLATE,
            {
                "FRIGATE_HOSTNAME": "frigate.example.test",
                "TELEGRAM_BOT_TOKEN": "",
                "TELEGRAM_CHAT_ID": "",
                "FRIGATE_NOTIFY_TELEGRAM_CHAT_ID": "",
            },
        )
        self.assertEqual(set(compose_no_tg["services"].keys()), {"mosquitto", "frigate"})

    def test_zero_camera_config_and_optional_monitoring_defaults(self):
        cfg = render_frigate_config(
            {
                "FRIGATE_HOSTNAME": "frigate.example.test",
                "FRIGATE_CAMERA_1_LOGIN": "",
                "FRIGATE_CAMERA_1_PASSWORD": "",
                "FRIGATE_CAMERA_1_ADDRESS": "",
                "FRIGATE_CAMERA_2_LOGIN": "",
                "FRIGATE_CAMERA_2_PASSWORD": "",
                "FRIGATE_CAMERA_2_ADDRESS": "",
            }
        )
        self.assertIn("dummy_camera", cfg["cameras"])
        self.assertFalse(cfg["cameras"]["dummy_camera"]["enabled"])
        self.assertFalse(cfg["tls"]["enabled"])

        # Monitoring stays disabled by default when no Zabbix vars/secrets are set
        loader = DataLoader()
        raw_vars = loader.load_from_file(str(GROUP_VARS), trusted_as_template=True)
        templar = Templar(loader=loader, variables=raw_vars)
        with patch.dict(
            "os.environ",
            {
                "ZABBIX_SERVER": "",
                "ZABBIX_API_URL": "",
                "ZABBIX_API_TOKEN": "",
                "ZABBIX_AGENT_PSK": "",
            },
            clear=False,
        ):
            resolved = templar.template(raw_vars)
        self.assertFalse(resolved["monitoring_enabled"])
        self.assertEqual(resolved["frigate_media_disk_label"], "")
        self.assertEqual(resolved["frigate_watchdog_disk_paths"], ["/"])

    def test_yolov9_export_dockerfile_enforces_checksum_and_onnx_validation(self):
        dockerfile = (REPO_ROOT / "ansible/roles/frigate/files/yolov9-export.Dockerfile").read_text()
        self.assertIn("WEIGHTS_SHA256:?WEIGHTS_SHA256", dockerfile)
        self.assertIn("sha256sum -c -", dockerfile)
        self.assertIn("onnx.checker.check_model", dockerfile)
        self.assertIn("weights_only=False", dockerfile)


if __name__ == "__main__":
    unittest.main()
