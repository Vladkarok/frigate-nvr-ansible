"""Unit tests for the stateful parking-notifier sidecar."""

import importlib.util
from pathlib import Path
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
NOTIFIER_PATH = REPO_ROOT / "ansible/roles/frigate/files/parking_notifier.py"

spec = importlib.util.spec_from_file_location("parking_notifier", NOTIFIER_PATH)
pn = importlib.util.module_from_spec(spec)
sys.modules["parking_notifier"] = pn
spec.loader.exec_module(pn)


def make_config(
    state_file: Path,
    *,
    departure_delay: int = 60,
    min_uptime: int = 120,
    recovery_grace: int = 60,
) -> pn.NotifierConfig:
    return pn.NotifierConfig.from_dict(
        {
            "frigate_url": "http://frigate:5000",
            "public_url": "https://frigate.example.test",
            "timezone": "UTC",
            "mqtt": {"host": "mosquitto", "port": 1883, "topic_prefix": "frigate"},
            "state_file": str(state_file),
            "exclude_cameras": ["indoor_cam"],
            "labels": ["car"],
            "min_score": 70,
            "frigate_min_uptime_seconds": min_uptime,
            "camera_recovery_grace_seconds": recovery_grace,
            "zones": [
                {
                    "zone": "parking_right",
                    "chat_id": -1000000001,
                    "track_departure": True,
                    "departure_delay_seconds": departure_delay,
                },
                {
                    "zone": "parking_left",
                    "chat_id": 111111111,
                    "track_departure": False,
                },
            ],
            "telegram_bot_token": "999999:TEST_TOKEN_ABC",
        }
    )


def make_event(
    *,
    event_id: str,
    zones: list[str],
    event_type: str = "update",
    camera: str = "outdoor_cam",
    label: str = "car",
    score: float = 0.85,
) -> dict:
    return {
        "type": event_type,
        "after": {
            "id": event_id,
            "camera": camera,
            "label": label,
            "current_zones": zones,
            "top_score": score,
        },
    }


def make_activity(objects: list[dict] | None = None, camera: str = "outdoor_cam") -> dict:
    return {
        camera: {
            "motion": False,
            "objects": objects or [],
            "config": {"detect": True, "enabled": True},
        }
    }


def healthy_stats(
    fps: float = 3.0,
    process_fps: float = 3.0,
    detect: bool = True,
    uptime: float = 600.0,
) -> dict:
    return {
        "service": {"uptime": uptime},
        "cameras": {
            "outdoor_cam": {
                "camera_fps": fps,
                "process_fps": process_fps,
                "detection_enabled": detect,
            }
        },
    }


def sync_online(sm: pn.ParkingStateMachine, *, objects: list[dict] | None = None, now_wall: float, now_mono: float) -> bool:
    sm.set_mqtt_connected(True)
    sm.handle_availability("online")
    return sm.handle_camera_activity(make_activity(objects), now_wall=now_wall, now_mono=now_mono)


def warm_camera(sm: pn.ParkingStateMachine, *, start_wall: float, start_mono: float, grace: int = 60) -> tuple[float, float]:
    t_w, t_m = start_wall, start_mono
    for _ in range(grace // 10 + 1):
        sm.evaluate_departures(stats=healthy_stats(), now_wall=t_w, now_mono=t_m)
        t_w += 10.0
        t_m += 10.0
    return t_w, t_m


class ParkingStateMachineTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.state_file = Path(self.tmpdir.name) / "state.json"

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_parking_right_arrival_absorbs_glitches_then_fires_departure_with_exact_duration_and_photo(self):
        cfg = make_config(self.state_file, departure_delay=60, recovery_grace=20)
        sm = pn.ParkingStateMachine(cfg)
        t_w, t_m = 1_700_000_000.0, 1000.0
        sync_online(sm, now_wall=t_w, now_mono=t_m)
        t_w, t_m = warm_camera(sm, start_wall=t_w, start_mono=t_m, grace=20)

        arrived_at = t_w
        self.assertTrue(sm.handle_frigate_event(make_event(event_id="ev1", zones=["parking_right"]), now_wall=t_w))
        sm.handle_zone_count("parking_right", "car", 1)
        due = sm.due_notifications(now_wall=t_w)
        self.assertEqual(len(due), 1)
        self.assertEqual(due[0].chat_id, -1000000001)
        self.assertIn("Vehicle parked", due[0].caption)
        self.assertIn("85%", due[0].caption)
        sm.mark_delivered(due[0].id)

        self.assertFalse(sm.handle_frigate_event(make_event(event_id="ev2", zones=["parking_right"]), now_wall=t_w + 10))
        self.assertEqual(sm.due_notifications(now_wall=t_w + 10), [])

        t_w = arrived_at + 4500.0
        t_m += 10.0
        sm.handle_frigate_event(make_event(event_id="ev1", zones=[], event_type="end"), now_wall=t_w)
        sm.handle_frigate_event(make_event(event_id="ev2", zones=[], event_type="end"), now_wall=t_w)
        sm.handle_zone_count("parking_right", "car", 0)

        captured_jpeg = b"\xff\xd8" + b"X" * 2048
        self.assertFalse(sm.evaluate_departures(stats=healthy_stats(), now_wall=t_w, now_mono=t_m))
        for _ in range(3):
            t_w += 15.0
            t_m += 15.0
            self.assertFalse(sm.evaluate_departures(stats=healthy_stats(), now_wall=t_w, now_mono=t_m))
        t_w += 15.0
        t_m += 15.0
        self.assertTrue(
            sm.evaluate_departures(
                stats=healthy_stats(),
                now_wall=t_w,
                now_mono=t_m,
                capture_photo=lambda _urls: captured_jpeg,
            )
        )

        dep = sm.due_notifications(now_wall=t_w)
        self.assertEqual(len(dep), 1)
        self.assertEqual(dep[0].chat_id, -1000000001)
        self.assertIn("Parking bay vacated", dep[0].caption)
        self.assertIn("1h 15m", dep[0].caption)
        self.assertIsNotNone(dep[0].photo_file)
        photo_path = Path(dep[0].photo_file)
        self.assertTrue(photo_path.exists())
        sm.mark_delivered(dep[0].id)
        self.assertFalse(photo_path.exists())

    def test_unsynced_disconnect_and_camera_health_gates_block_false_departures(self):
        cfg = make_config(self.state_file, departure_delay=60, min_uptime=120, recovery_grace=30)
        sm = pn.ParkingStateMachine(cfg)
        t_w, t_m = 1_700_000_000.0, 1000.0

        sync_online(sm, now_wall=t_w, now_mono=t_m)
        sm.handle_frigate_event(make_event(event_id="ev1", zones=["parking_right"]), now_wall=t_w)
        sm.mark_delivered(sm.due_notifications(now_wall=t_w)[0].id)

        sm2 = pn.ParkingStateMachine(cfg)
        sm2.set_mqtt_connected(True)
        sm2.handle_availability("online")
        for _ in range(8):
            t_w += 15.0
            t_m += 15.0
            self.assertFalse(sm2.evaluate_departures(stats=healthy_stats(), now_wall=t_w, now_mono=t_m))
        self.assertTrue(sm2.zone_states["parking_right"].occupied)

        sm2.handle_camera_activity(make_activity([]), now_wall=t_w, now_mono=t_m)
        for _ in range(6):
            t_w += 15.0
            t_m += 15.0
            self.assertFalse(sm2.evaluate_departures(stats=healthy_stats(detect=False), now_wall=t_w, now_mono=t_m))
        self.assertTrue(sm2.zone_states["parking_right"].occupied)

    def test_missed_arrival_recovered_and_per_zone_dedup(self):
        cfg = make_config(self.state_file)
        sm = pn.ParkingStateMachine(cfg)
        t_w, t_m = 1_700_000_000.0, 1000.0

        self.assertTrue(
            sync_online(
                sm,
                objects=[{"id": "ev_car", "label": "car-verified", "stationary": True, "score": 0.88, "current_zones": ["parking_right"]}],
                now_wall=t_w,
                now_mono=t_m,
            )
        )
        sm.mark_delivered(sm.due_notifications(now_wall=t_w)[0].id)

        self.assertTrue(
            sm.handle_frigate_event(make_event(event_id="ev_car", zones=["parking_left"], score=0.88), now_wall=t_w + 20)
        )
        due_left = sm.due_notifications(now_wall=t_w + 20)
        self.assertEqual(len(due_left), 1)
        self.assertEqual(due_left[0].chat_id, 111111111)

    def test_malformed_payloads_and_telegram_resilience(self):
        self.state_file.write_text('{"zones": [], "pending": "bad"}', encoding="utf-8")
        cfg = make_config(self.state_file)
        sm = pn.ParkingStateMachine(cfg)
        self.assertFalse(sm.handle_frigate_event(["bad"]))
        self.assertFalse(sm.handle_camera_activity(["bad"]))

        t0 = 1_700_000_000.0
        sm.handle_frigate_event(make_event(event_id="ev1", zones=["parking_right"]), now_wall=t0)

        class FakeFrigate:
            def fetch_photo(self, urls, stop_event=None):
                return b"\xff\xd8" + b"A" * 2048

        class MigratingTelegram:
            def __init__(self):
                self.sent = []

            def send_photo(self, chat_id, caption, photo_bytes):
                if chat_id == -1000000001:
                    raise pn.TelegramError("migrated", permanent=False, migrate_to_chat_id=-1009999999)
                self.sent.append(chat_id)

            def send_message(self, chat_id, text):
                raise AssertionError("not expected")

        tg = MigratingTelegram()
        pn.deliver_pending(sm, FakeFrigate(), tg, now_wall=t0)
        self.assertEqual(tg.sent, [-1009999999])
        self.assertEqual(sm.chat_migrations[-1000000001], -1009999999)


if __name__ == "__main__":
    unittest.main()
