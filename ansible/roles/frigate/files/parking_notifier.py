#!/usr/bin/env python3
"""Stateful Frigate MQTT -> Telegram parking notifier.

Supports two notification modes per configured zone:
- Arrival-only (`track_departure: false`): alerts once per qualifying Frigate
  `(zone, event_id)` when an allowed label enters the zone with score >= min_score.
- Arrival + departure (`track_departure: true`): maintains a disk-persisted
  EMPTY <-> OCCUPIED state machine per zone.
    * EMPTY -> OCCUPIED: alerts once with an annotated event snapshot; any
      subsequent event_ids while OCCUPIED (e.g. floodlight/IR-cut glitches)
      are absorbed without duplicate arrival alerts.
    * OCCUPIED -> EMPTY: requires MQTT connected, Frigate `available == online`,
      a fresh live `frigate/camera_activity` sync (via `frigate/onConnect`),
      Frigate past cold-start grace (`frigate_min_uptime_seconds`), camera
      `detection_enabled == true` with `camera_fps > 0` and `process_fps > 0`
      continuously for `camera_recovery_grace_seconds`, and the zone remaining
      continuously empty for `departure_delay_seconds` (monotonic clock).
      Captures the empty-bay snapshot at confirmation time and sends a departure
      alert with the actual departure timestamp and parked duration.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from datetime import datetime, timezone
import html
import json
import logging
import os
from pathlib import Path
import signal
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from zoneinfo import ZoneInfo

try:
    import paho.mqtt.client as mqtt
except ImportError:  # pragma: no cover - allows pure unit testing without paho
    mqtt = None

LOGGER = logging.getLogger("parking_notifier")

MAX_NOTIFIED_EVENT_KEYS = 500
MAX_PENDING_NOTIFICATIONS = 20
NOTIFICATION_MAX_AGE_SECONDS = 3600
HTTP_TIMEOUT_FRIGATE = 10
HTTP_TIMEOUT_TELEGRAM = 15
SNAPSHOT_RETRIES = 3
SNAPSHOT_RETRY_DELAY = 1.0
MAX_MQTT_DISCONNECT_SECONDS = 300.0
PERIODIC_SYNC_INTERVAL_SECONDS = 60.0
MAX_TICK_GAP_SECONDS = 30.0
HEALTH_FILE = Path("/tmp/healthy")


def _safe_float(value: object, default: float = 0.0) -> float:
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


def _normalize_label(label: str) -> str:
    return label[:-9] if label.endswith("-verified") else label


@dataclass(frozen=True)
class ZoneRoute:
    zone: str
    chat_id: int
    track_departure: bool = False
    departure_delay_seconds: int = 60
    camera: str | None = None


@dataclass(frozen=True)
class NotifierConfig:
    frigate_url: str
    public_url: str
    timezone_name: str
    mqtt_host: str
    mqtt_port: int
    mqtt_topic_prefix: str
    mqtt_client_id: str
    state_file: Path
    telegram_bot_token: str
    exclude_cameras: frozenset[str]
    labels: frozenset[str]
    min_score: float
    zones: tuple[ZoneRoute, ...]
    tick_interval_seconds: float = 5.0
    frigate_min_uptime_seconds: int = 120
    camera_recovery_grace_seconds: int = 60

    @classmethod
    def from_dict(cls, raw: dict) -> "NotifierConfig":
        mqtt_raw = raw.get("mqtt") if isinstance(raw.get("mqtt"), dict) else {}
        zones = tuple(
            ZoneRoute(
                zone=str(z["zone"]),
                chat_id=int(z["chat_id"]),
                track_departure=bool(z.get("track_departure", False)),
                departure_delay_seconds=int(z.get("departure_delay_seconds", 60)),
                camera=str(z["camera"]) if z.get("camera") else None,
            )
            for z in (raw.get("zones") or [])
            if isinstance(z, dict)
        )
        min_score = _safe_float(raw.get("min_score", 0.7), 0.7)
        if min_score > 1.0:
            min_score = min_score / 100.0
        return cls(
            frigate_url=str(raw.get("frigate_url", "http://frigate:5000")).rstrip("/"),
            public_url=str(raw.get("public_url", "")).rstrip("/"),
            timezone_name=str(raw.get("timezone", "UTC")),
            mqtt_host=str(mqtt_raw.get("host", "mosquitto")),
            mqtt_port=int(mqtt_raw.get("port", 1883)),
            mqtt_topic_prefix=str(mqtt_raw.get("topic_prefix", "frigate")).strip("/"),
            mqtt_client_id=str(mqtt_raw.get("client_id", "parking-notifier")),
            state_file=Path(raw.get("state_file", "/state/state.json")),
            telegram_bot_token=str(raw["telegram_bot_token"]),
            exclude_cameras=frozenset(str(c) for c in (raw.get("exclude_cameras") or [])),
            labels=frozenset(str(lbl) for lbl in (raw.get("labels") or ["car"])),
            min_score=min_score,
            zones=zones,
            tick_interval_seconds=float(raw.get("tick_interval_seconds", 5.0)),
            frigate_min_uptime_seconds=int(raw.get("frigate_min_uptime_seconds", 120)),
            camera_recovery_grace_seconds=int(raw.get("camera_recovery_grace_seconds", 60)),
        )


@dataclass
class ZoneState:
    occupied: bool = False
    occupied_since: float | None = None
    occupied_camera: str | None = None
    last_event_id: str | None = None
    active_event_ids: set[str] = field(default_factory=set)
    mqtt_counts: dict[str, int] = field(default_factory=dict)
    empty_since_wall: float | None = None
    empty_since_mono: float | None = None


@dataclass
class PendingNotification:
    id: str
    chat_id: int
    caption: str
    photo_urls: list[str]
    queued_at: float
    photo_file: str | None = None
    attempts: int = 0
    next_attempt_at: float = 0.0

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "chat_id": self.chat_id,
            "caption": self.caption,
            "photo_urls": list(self.photo_urls),
            "photo_file": self.photo_file,
            "queued_at": self.queued_at,
            "attempts": self.attempts,
            "next_attempt_at": self.next_attempt_at,
        }

    @classmethod
    def from_dict(cls, raw: dict) -> "PendingNotification":
        return cls(
            id=str(raw["id"]),
            chat_id=int(raw["chat_id"]),
            caption=str(raw["caption"]),
            photo_urls=[str(u) for u in (raw.get("photo_urls") or [])],
            photo_file=str(raw["photo_file"]) if raw.get("photo_file") else None,
            queued_at=_safe_float(raw.get("queued_at"), 0.0),
            attempts=int(raw.get("attempts", 0)),
            next_attempt_at=_safe_float(raw.get("next_attempt_at"), 0.0),
        )


def format_timestamp(ts: float, tz_name: str) -> str:
    try:
        tz = ZoneInfo(tz_name)
    except Exception:
        tz = timezone.utc
    return datetime.fromtimestamp(ts, tz=tz).strftime("%d.%m.%Y %H:%M:%S")


def format_duration(seconds: float) -> str:
    total = max(0, int(seconds))
    if total < 60:
        return "&lt; 1m"
    minutes, _ = divmod(total, 60)
    hours, minutes = divmod(minutes, 60)
    days, hours = divmod(hours, 24)
    parts: list[str] = []
    if days:
        parts.append(f"{days}d")
    if hours:
        parts.append(f"{hours}h")
    if minutes or not parts:
        parts.append(f"{minutes}m")
    return " ".join(parts)


def build_arrival_caption(
    *,
    zone: str,
    camera: str,
    timestamp: float,
    score: float,
    public_url: str,
    tz_name: str,
) -> str:
    zone_esc = html.escape(zone, quote=True)
    cam_esc = html.escape(camera, quote=True)
    score_pct = int(round(score * 100))
    ts_str = format_timestamp(timestamp, tz_name)
    lines = [
        "🚗 <b>Vehicle parked</b>",
        f"Zone: <code>{zone_esc}</code> ({cam_esc})",
        f"Time: {ts_str}",
        f"Score: {score_pct}%",
    ]
    if public_url:
        cam_url = html.escape(f"{public_url}/#{urllib.parse.quote(camera, safe='')}", quote=True)
        lines.append(f'<a href="{cam_url}">Open camera</a>')
    return "\n".join(lines)


def build_departure_caption(
    *,
    zone: str,
    camera: str,
    timestamp: float,
    occupied_since: float | None,
    public_url: str,
    tz_name: str,
) -> str:
    zone_esc = html.escape(zone, quote=True)
    cam_esc = html.escape(camera, quote=True)
    ts_str = format_timestamp(timestamp, tz_name)
    lines = [
        "🅿️ <b>Parking bay vacated</b>",
        f"Zone: <code>{zone_esc}</code> ({cam_esc})",
        f"Time: {ts_str}",
    ]
    if occupied_since is not None and timestamp >= occupied_since:
        lines.append(f"Parked for: {format_duration(timestamp - occupied_since)}")
    if public_url:
        cam_url = html.escape(f"{public_url}/#{urllib.parse.quote(camera, safe='')}", quote=True)
        lines.append(f'<a href="{cam_url}">Open camera</a>')
    return "\n".join(lines)


class ParkingStateMachine:
    """Thread-safe parking occupancy and notification state machine."""

    def __init__(self, config: NotifierConfig) -> None:
        self.config = config
        self.routes_by_zone: dict[str, ZoneRoute] = {r.zone: r for r in config.zones}
        self.zone_states: dict[str, ZoneState] = {r.zone: ZoneState() for r in config.zones}
        self.notified_event_keys: list[str] = []
        self._notified_set: set[str] = set()
        self.chat_migrations: dict[int, int] = {}
        self.pending: list[PendingNotification] = []
        self.mqtt_connected: bool = False
        self.frigate_available: bool = False
        self.synced: bool = False
        self.last_sync_mono: float = 0.0
        self.last_frigate_uptime: float | None = None
        self.last_eval_mono: float | None = None
        self.camera_healthy_since_mono: dict[str, float] = {}
        self.persistence_ok: bool = True
        self._lock = threading.Lock()
        self._load_state()

    @property
    def media_dir(self) -> Path:
        return self.config.state_file.parent / "media"

    def _load_state(self) -> None:
        path = self.config.state_file
        if not path.exists():
            return
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            LOGGER.warning("Could not load state file %s: %s; starting fresh", path, exc)
            return
        if not isinstance(raw, dict):
            LOGGER.warning("State file %s root is not a JSON object; starting fresh", path)
            return

        zones_raw = raw.get("zones")
        if isinstance(zones_raw, dict):
            for zone_name, zstate in self.zone_states.items():
                entry = zones_raw.get(zone_name)
                if not isinstance(entry, dict):
                    continue
                zstate.occupied = bool(entry.get("occupied", False))
                zstate.occupied_since = (
                    _safe_float(entry["occupied_since"]) if entry.get("occupied_since") is not None else None
                )
                zstate.occupied_camera = (
                    str(entry["occupied_camera"]) if entry.get("occupied_camera") else None
                )
                zstate.last_event_id = (
                    str(entry["last_event_id"]) if entry.get("last_event_id") else None
                )

        keys_raw = raw.get("notified_event_keys")
        if not isinstance(keys_raw, list):
            keys_raw = raw.get("notified_event_ids") if isinstance(raw.get("notified_event_ids"), list) else []
        keys = [str(k) for k in keys_raw][-MAX_NOTIFIED_EVENT_KEYS:]
        self.notified_event_keys = keys
        self._notified_set = set(keys)

        migrations_raw = raw.get("chat_migrations")
        if isinstance(migrations_raw, dict):
            for old_id, new_id in migrations_raw.items():
                try:
                    self.chat_migrations[int(old_id)] = int(new_id)
                except (TypeError, ValueError):
                    pass

        pending_raw = raw.get("pending")
        if isinstance(pending_raw, list):
            for item in pending_raw[-MAX_PENDING_NOTIFICATIONS:]:
                if not isinstance(item, dict):
                    continue
                try:
                    self.pending.append(PendingNotification.from_dict(item))
                except Exception as exc:
                    LOGGER.warning("Skipping corrupt pending notification: %s", exc)

    def _save_state_locked(self) -> bool:
        path = self.config.state_file
        payload = {
            "zones": {
                zone_name: {
                    "occupied": zstate.occupied,
                    "occupied_since": zstate.occupied_since,
                    "occupied_camera": zstate.occupied_camera,
                    "last_event_id": zstate.last_event_id,
                }
                for zone_name, zstate in self.zone_states.items()
            },
            "notified_event_keys": self.notified_event_keys[-MAX_NOTIFIED_EVENT_KEYS:],
            "chat_migrations": {str(k): v for k, v in self.chat_migrations.items()},
            "pending": [p.to_dict() for p in self.pending[-MAX_PENDING_NOTIFICATIONS:]],
        }
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = path.with_suffix(f"{path.suffix}.tmp")
            data = json.dumps(payload, indent=2, sort_keys=True).encode("utf-8")
            with open(tmp_path, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, path)
            try:
                dir_fd = os.open(str(path.parent), os.O_RDONLY)
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
            except OSError:
                pass
            self.persistence_ok = True
            return True
        except Exception as exc:
            self.persistence_ok = False
            LOGGER.error("Failed to persist state to %s: %s", path, exc)
            return False

    def _remember_event_key_locked(self, zone: str, event_id: str) -> None:
        key = f"{zone}:{event_id}"
        if key in self._notified_set:
            return
        self.notified_event_keys.append(key)
        self._notified_set.add(key)
        while len(self.notified_event_keys) > MAX_NOTIFIED_EVENT_KEYS:
            evicted = self.notified_event_keys.pop(0)
            self._notified_set.discard(evicted)

    def _is_notified_locked(self, zone: str, event_id: str) -> bool:
        return f"{zone}:{event_id}" in self._notified_set or event_id in self._notified_set

    def _resolve_chat_id_locked(self, chat_id: int) -> int:
        seen: set[int] = set()
        current = chat_id
        while current in self.chat_migrations and current not in seen:
            seen.add(current)
            current = self.chat_migrations[current]
        return current

    def _enqueue_locked(
        self,
        *,
        chat_id: int,
        caption: str,
        photo_urls: list[str],
        now_wall: float,
        photo_file: str | None = None,
    ) -> PendingNotification:
        notif = PendingNotification(
            id=uuid.uuid4().hex,
            chat_id=self._resolve_chat_id_locked(chat_id),
            caption=caption,
            photo_urls=photo_urls,
            photo_file=photo_file,
            queued_at=now_wall,
            attempts=0,
            next_attempt_at=now_wall,
        )
        self.pending.append(notif)
        while len(self.pending) > MAX_PENDING_NOTIFICATIONS:
            dropped = self.pending.pop(0)
            self._cleanup_photo_file(dropped.photo_file)
            LOGGER.warning("Pending queue full; dropped oldest notification %s", dropped.id)
        return notif

    def _cleanup_photo_file(self, photo_file: str | None) -> None:
        if not photo_file:
            return
        try:
            Path(photo_file).unlink(missing_ok=True)
        except OSError:
            pass

    def _reset_departure_timers_locked(self) -> None:
        for zstate in self.zone_states.values():
            zstate.empty_since_wall = None
            zstate.empty_since_mono = None

    def _is_zone_empty_locked(self, zstate: ZoneState) -> bool:
        if not self.synced:
            return False
        if any(c > 0 for c in zstate.mqtt_counts.values()):
            return False
        return len(zstate.active_event_ids) == 0

    def _record_arrival_locked(
        self,
        *,
        zone_name: str,
        route: ZoneRoute,
        camera: str,
        event_id: str,
        score: float,
        now_wall: float,
    ) -> tuple[bool, bool]:
        """Record an arrival for `zone_name`. Returns (enqueued, dirty)."""
        zstate = self.zone_states[zone_name]
        if route.track_departure:
            if not zstate.occupied:
                zstate.occupied = True
                zstate.occupied_since = now_wall
                zstate.occupied_camera = camera
                zstate.last_event_id = event_id
                zstate.empty_since_wall = None
                zstate.empty_since_mono = None
                self._remember_event_key_locked(zone_name, event_id)
                caption = build_arrival_caption(
                    zone=zone_name,
                    camera=camera,
                    timestamp=now_wall,
                    score=score,
                    public_url=self.config.public_url,
                    tz_name=self.config.timezone_name,
                )
                photo_urls = [
                    f"{self.config.frigate_url}/api/events/{urllib.parse.quote(event_id, safe='')}/snapshot.jpg?bbox=1",
                    f"{self.config.frigate_url}/api/{urllib.parse.quote(camera, safe='')}/latest.jpg?bbox=1",
                ]
                self._enqueue_locked(
                    chat_id=route.chat_id,
                    caption=caption,
                    photo_urls=photo_urls,
                    now_wall=now_wall,
                )
                LOGGER.info(
                    "Arrival detected: zone=%s camera=%s event_id=%s score=%.2f",
                    zone_name,
                    camera,
                    event_id,
                    score,
                )
                return True, True
            if zstate.last_event_id != event_id or zstate.occupied_camera != camera:
                zstate.last_event_id = event_id
                zstate.occupied_camera = camera
                return False, True
            return False, False

        if not self._is_notified_locked(zone_name, event_id):
            self._remember_event_key_locked(zone_name, event_id)
            caption = build_arrival_caption(
                zone=zone_name,
                camera=camera,
                timestamp=now_wall,
                score=score,
                public_url=self.config.public_url,
                tz_name=self.config.timezone_name,
            )
            photo_urls = [
                f"{self.config.frigate_url}/api/events/{urllib.parse.quote(event_id, safe='')}/snapshot.jpg?bbox=1",
                f"{self.config.frigate_url}/api/{urllib.parse.quote(camera, safe='')}/latest.jpg?bbox=1",
            ]
            self._enqueue_locked(
                chat_id=route.chat_id,
                caption=caption,
                photo_urls=photo_urls,
                now_wall=now_wall,
            )
            LOGGER.info(
                "Event alert: zone=%s camera=%s event_id=%s score=%.2f",
                zone_name,
                camera,
                event_id,
                score,
            )
            return True, True
        return False, False

    def set_mqtt_connected(self, connected: bool) -> None:
        with self._lock:
            self.mqtt_connected = connected
            self.synced = False
            self._reset_departure_timers_locked()
            for zstate in self.zone_states.values():
                zstate.mqtt_counts.clear()
                zstate.active_event_ids.clear()

    def handle_availability(self, payload: str) -> bool:
        """Handle retained `frigate/available` (`online`/`offline`). Returns True if transitioned online."""
        is_online = payload.strip().lower() == "online"
        with self._lock:
            was_online = self.frigate_available
            self.frigate_available = is_online
            if not is_online:
                self.synced = False
                self._reset_departure_timers_locked()
                self.camera_healthy_since_mono.clear()
                for zstate in self.zone_states.values():
                    zstate.mqtt_counts.clear()
                    zstate.active_event_ids.clear()
                return False
            if not was_online:
                self.synced = False
                self._reset_departure_timers_locked()
                return True
            return False

    def handle_camera_activity(
        self,
        payload: object,
        *,
        now_wall: float | None = None,
        now_mono: float | None = None,
    ) -> bool:
        """Process authoritative `frigate/camera_activity` snapshot from Frigate.

        Replaces live `active_event_ids` and `mqtt_counts` using real `current_zones`
        from Frigate's in-memory tracker, and recovers any arrivals missed during
        downtime or broker disconnects.
        """
        if not isinstance(payload, dict):
            return False
        now_wall = time.time() if now_wall is None else now_wall
        now_mono = time.monotonic() if now_mono is None else now_mono

        active_by_zone: dict[str, set[str]] = {z: set() for z in self.zone_states}
        counts_by_zone: dict[str, dict[str, int]] = {
            z: {lbl: 0 for lbl in self.config.labels} for z in self.zone_states
        }
        qualifying_live: list[tuple[str, str, str, float]] = []

        for camera, cam_data in payload.items():
            if not isinstance(cam_data, dict) or str(camera) in self.config.exclude_cameras:
                continue
            objects = cam_data.get("objects")
            if not isinstance(objects, list):
                continue
            for obj in objects:
                if not isinstance(obj, dict):
                    continue
                raw_label = str(obj.get("label") or "")
                label = _normalize_label(raw_label)
                if label not in self.config.labels:
                    continue
                event_id = str(obj.get("id") or "")
                raw_zones = obj.get("current_zones")
                if not isinstance(raw_zones, list):
                    continue
                score = _safe_float(obj.get("score"), 0.0)
                for z in raw_zones:
                    zname = str(z)
                    if zname not in self.routes_by_zone:
                        continue
                    route = self.routes_by_zone[zname]
                    if route.camera and route.camera != str(camera):
                        continue
                    counts_by_zone[zname][label] = counts_by_zone[zname].get(label, 0) + 1
                    if event_id:
                        active_by_zone[zname].add(event_id)
                        if score >= self.config.min_score:
                            qualifying_live.append((zname, str(camera), event_id, score))

        enqueued = False
        dirty = False
        with self._lock:
            for zname, zstate in self.zone_states.items():
                zstate.active_event_ids = active_by_zone[zname]
                zstate.mqtt_counts = counts_by_zone[zname]
                if not self._is_zone_empty_locked(zstate):
                    zstate.empty_since_wall = None
                    zstate.empty_since_mono = None

            for zname, camera, event_id, score in qualifying_live:
                route = self.routes_by_zone[zname]
                did_enqueue, did_dirty = self._record_arrival_locked(
                    zone_name=zname,
                    route=route,
                    camera=camera,
                    event_id=event_id,
                    score=score,
                    now_wall=now_wall,
                )
                enqueued = enqueued or did_enqueue
                dirty = dirty or did_dirty

            self.synced = True
            self.last_sync_mono = now_mono
            if dirty:
                self._save_state_locked()

        return enqueued

    def handle_zone_count(self, zone: str, label: str, count: int) -> None:
        """Handle live Frigate zone count topic `frigate/<zone>/<label>`."""
        norm_label = _normalize_label(label)
        if zone not in self.zone_states or norm_label not in self.config.labels:
            return
        with self._lock:
            zstate = self.zone_states[zone]
            zstate.mqtt_counts[norm_label] = max(0, int(count))
            if any(c > 0 for c in zstate.mqtt_counts.values()):
                zstate.empty_since_wall = None
                zstate.empty_since_mono = None

    def handle_frigate_event(self, payload: object, now_wall: float | None = None) -> bool:
        """Process a single `frigate/events` MQTT payload.

        Returns True if a new notification was enqueued.
        """
        if not isinstance(payload, dict):
            return False
        now_wall = time.time() if now_wall is None else now_wall
        event_type = str(payload.get("type") or "")
        after = payload.get("after")
        if not isinstance(after, dict):
            return False

        camera = str(after.get("camera") or "")
        label = _normalize_label(str(after.get("label") or ""))
        event_id = str(after.get("id") or "")
        if not event_id or not camera or camera in self.config.exclude_cameras:
            return False
        if label not in self.config.labels:
            return False

        raw_zones = after.get("current_zones")
        current_zones = set(str(z) for z in raw_zones) if isinstance(raw_zones, list) else set()
        top_score = _safe_float(after.get("top_score"), _safe_float(after.get("score"), 0.0))
        enqueued = False
        dirty = False

        with self._lock:
            for zone_name, route in self.routes_by_zone.items():
                if route.camera and route.camera != camera:
                    continue
                zstate = self.zone_states[zone_name]
                in_zone_now = zone_name in current_zones and event_type != "end"

                if in_zone_now:
                    zstate.active_event_ids.add(event_id)
                    zstate.empty_since_wall = None
                    zstate.empty_since_mono = None
                else:
                    zstate.active_event_ids.discard(event_id)

                if not in_zone_now or top_score < self.config.min_score:
                    continue

                did_enqueue, did_dirty = self._record_arrival_locked(
                    zone_name=zone_name,
                    route=route,
                    camera=camera,
                    event_id=event_id,
                    score=top_score,
                    now_wall=now_wall,
                )
                enqueued = enqueued or did_enqueue
                dirty = dirty or did_dirty

            if dirty:
                self._save_state_locked()

        return enqueued

    def needs_sync(self, now_mono: float | None = None) -> bool:
        now_mono = time.monotonic() if now_mono is None else now_mono
        with self._lock:
            if not self.mqtt_connected or not self.frigate_available:
                return False
            if not self.synced:
                return True
            any_occupied = any(
                r.track_departure and self.zone_states[z].occupied
                for z, r in self.routes_by_zone.items()
            )
            if any_occupied and (now_mono - self.last_sync_mono) >= PERIODIC_SYNC_INTERVAL_SECONDS:
                return True
            return False

    def has_occupied_departure_zones(self) -> bool:
        with self._lock:
            return any(
                route.track_departure and self.zone_states[zone_name].occupied
                for zone_name, route in self.routes_by_zone.items()
            )

    def evaluate_departures(
        self,
        *,
        stats: dict | None,
        now_wall: float | None = None,
        now_mono: float | None = None,
        capture_photo=None,
    ) -> bool:
        """Evaluate departure timers for occupied zones.

        Requires MQTT connected, Frigate online & synced, Frigate uptime past cold
        start, and the camera continuously delivering frames with detection enabled
        for `camera_recovery_grace_seconds`.
        """
        now_wall = time.time() if now_wall is None else now_wall
        now_mono = time.monotonic() if now_mono is None else now_mono

        stats_ok = isinstance(stats, dict)
        service_uptime = 0.0
        cameras_stats: dict = {}
        if stats_ok:
            service_raw = stats.get("service")
            if isinstance(service_raw, dict):
                service_uptime = _safe_float(service_raw.get("uptime"), 0.0)
            cams_raw = stats.get("cameras")
            if isinstance(cams_raw, dict):
                cameras_stats = cams_raw

        frigate_settled = stats_ok and service_uptime >= self.config.frigate_min_uptime_seconds
        ready_departures: list[tuple[str, ZoneRoute, str, float, float | None]] = []

        with self._lock:
            # Detect excessive sampling gap (e.g. host freeze) and reset timers defensively.
            if self.last_eval_mono is not None and (now_mono - self.last_eval_mono) > MAX_TICK_GAP_SECONDS:
                self._reset_departure_timers_locked()
            self.last_eval_mono = now_mono

            # Detect Frigate restart via uptime rollback.
            if (
                stats_ok
                and self.last_frigate_uptime is not None
                and service_uptime < self.last_frigate_uptime
            ):
                LOGGER.info(
                    "Detected Frigate uptime reset (%.0fs -> %.0fs); invalidating sync",
                    self.last_frigate_uptime,
                    service_uptime,
                )
                self.synced = False
                self._reset_departure_timers_locked()
                self.camera_healthy_since_mono.clear()
                for zstate in self.zone_states.values():
                    zstate.mqtt_counts.clear()
                    zstate.active_event_ids.clear()
            if stats_ok:
                self.last_frigate_uptime = service_uptime

            if not (self.mqtt_connected and self.frigate_available and self.synced and frigate_settled):
                self._reset_departure_timers_locked()
                if not (stats_ok and frigate_settled):
                    self.camera_healthy_since_mono.clear()
                return False

            for zone_name, route in self.routes_by_zone.items():
                if not route.track_departure:
                    continue
                zstate = self.zone_states[zone_name]
                if not zstate.occupied:
                    zstate.empty_since_wall = None
                    zstate.empty_since_mono = None
                    # Still track camera health while empty so short visits do not pay recovery grace.
                    cam_idle = route.camera
                    if not cam_idle:
                        non_excluded = [
                            c for c in sorted(cameras_stats.keys()) if c not in self.config.exclude_cameras
                        ]
                        cam_idle = non_excluded[0] if non_excluded else None
                    if cam_idle:
                        entry = cameras_stats.get(cam_idle) if isinstance(cameras_stats.get(cam_idle), dict) else {}
                        healthy_idle = (
                            _safe_float(entry.get("camera_fps"), 0.0) > 0.0
                            and _safe_float(entry.get("process_fps"), 0.0) > 0.0
                            and bool(entry.get("detection_enabled", False))
                        )
                        if healthy_idle:
                            self.camera_healthy_since_mono.setdefault(cam_idle, now_mono)
                        else:
                            self.camera_healthy_since_mono.pop(cam_idle, None)
                    continue

                cam = zstate.occupied_camera or route.camera
                if not cam:
                    non_excluded = [
                        c for c in sorted(cameras_stats.keys()) if c not in self.config.exclude_cameras
                    ]
                    cam = non_excluded[0] if non_excluded else None

                cam_entry = cameras_stats.get(cam) if (cam and isinstance(cameras_stats.get(cam), dict)) else {}
                cam_fps = _safe_float(cam_entry.get("camera_fps"), 0.0)
                process_fps = _safe_float(cam_entry.get("process_fps"), 0.0)
                detection_enabled = bool(cam_entry.get("detection_enabled", False))
                cam_healthy_now = bool(cam) and cam_fps > 0.0 and process_fps > 0.0 and detection_enabled

                if cam:
                    if cam_healthy_now:
                        self.camera_healthy_since_mono.setdefault(cam, now_mono)
                    else:
                        self.camera_healthy_since_mono.pop(cam, None)

                cam_settled = (
                    cam_healthy_now
                    and cam is not None
                    and (now_mono - self.camera_healthy_since_mono[cam]) >= self.config.camera_recovery_grace_seconds
                )

                if not cam_settled:
                    if zstate.empty_since_mono is not None:
                        LOGGER.info(
                            "Pausing departure timer for zone=%s (camera=%s healthy=%s settled=%s fps=%.1f detect=%s)",
                            zone_name,
                            cam,
                            cam_healthy_now,
                            cam_settled,
                            cam_fps,
                            detection_enabled,
                        )
                    zstate.empty_since_wall = None
                    zstate.empty_since_mono = None
                    continue

                if not self._is_zone_empty_locked(zstate):
                    zstate.empty_since_wall = None
                    zstate.empty_since_mono = None
                    continue

                if zstate.empty_since_mono is None:
                    zstate.empty_since_mono = now_mono
                    zstate.empty_since_wall = now_wall
                    LOGGER.info(
                        "Zone %s became empty (camera=%s); waiting %ds before departure alert",
                        zone_name,
                        cam,
                        route.departure_delay_seconds,
                    )
                    continue

                if (now_mono - zstate.empty_since_mono) < route.departure_delay_seconds:
                    continue

                departed_at = zstate.empty_since_wall if zstate.empty_since_wall is not None else now_wall
                ready_departures.append((zone_name, route, cam, departed_at, zstate.occupied_since))

        if not ready_departures:
            return False

        # Capture departure photos outside the lock while the bay is confirmed empty.
        captured_photos: dict[str, bytes | None] = {}
        for zone_name, _route, cam, _departed_at, _occupied_since in ready_departures:
            photo_url = f"{self.config.frigate_url}/api/{urllib.parse.quote(cam, safe='')}/latest.jpg"
            captured_photos[zone_name] = capture_photo([photo_url]) if capture_photo is not None else None

        enqueued = False
        with self._lock:
            dirty = False
            for zone_name, route, cam, departed_at, occupied_since in ready_departures:
                zstate = self.zone_states[zone_name]
                # Re-verify occupancy wasn't restored while capturing the photo.
                if not zstate.occupied or not self._is_zone_empty_locked(zstate) or not self.synced:
                    continue

                photo_file: str | None = None
                photo_bytes = captured_photos.get(zone_name)
                if photo_bytes:
                    photo_file = self._store_photo_bytes(photo_bytes)

                zstate.occupied = False
                zstate.occupied_since = None
                zstate.empty_since_wall = None
                zstate.empty_since_mono = None
                zstate.last_event_id = None
                caption = build_departure_caption(
                    zone=zone_name,
                    camera=cam,
                    timestamp=departed_at,
                    occupied_since=occupied_since,
                    public_url=self.config.public_url,
                    tz_name=self.config.timezone_name,
                )
                photo_urls = [] if photo_file else [
                    f"{self.config.frigate_url}/api/{urllib.parse.quote(cam, safe='')}/latest.jpg",
                ]
                self._enqueue_locked(
                    chat_id=route.chat_id,
                    caption=caption,
                    photo_urls=photo_urls,
                    photo_file=photo_file,
                    now_wall=now_wall,
                )
                LOGGER.info("Departure confirmed: zone=%s camera=%s", zone_name, cam)
                enqueued = True
                dirty = True

            if dirty:
                self._save_state_locked()

        return enqueued

    def _store_photo_bytes(self, photo_bytes: bytes) -> str | None:
        try:
            self.media_dir.mkdir(parents=True, exist_ok=True)
            dest = self.media_dir / f"{uuid.uuid4().hex}.jpg"
            tmp = dest.with_suffix(".jpg.tmp")
            with open(tmp, "wb") as handle:
                handle.write(photo_bytes)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, dest)
            return str(dest)
        except OSError as exc:
            LOGGER.warning("Could not persist captured photo bytes: %s", exc)
            return None

    def due_notifications(self, now_wall: float | None = None) -> list[PendingNotification]:
        now_wall = time.time() if now_wall is None else now_wall
        with self._lock:
            return [
                PendingNotification.from_dict(p.to_dict())
                for p in self.pending
                if p.next_attempt_at <= now_wall
            ]

    def attach_cached_photo(self, notif_id: str, photo_bytes: bytes) -> str | None:
        photo_file = self._store_photo_bytes(photo_bytes)
        if not photo_file:
            return None
        with self._lock:
            for p in self.pending:
                if p.id == notif_id:
                    p.photo_file = photo_file
                    p.photo_urls = []
                    self._save_state_locked()
                    return photo_file
        self._cleanup_photo_file(photo_file)
        return None

    def apply_chat_migration(self, old_chat_id: int, new_chat_id: int) -> None:
        with self._lock:
            self.chat_migrations[old_chat_id] = new_chat_id
            for p in self.pending:
                if p.chat_id == old_chat_id:
                    p.chat_id = new_chat_id
                    p.next_attempt_at = 0.0
            self._save_state_locked()
        LOGGER.warning("Applied Telegram chat migration: %s -> %s", old_chat_id, new_chat_id)

    def mark_delivered(self, notif_id: str) -> None:
        photo_to_delete: str | None = None
        with self._lock:
            remaining: list[PendingNotification] = []
            changed = False
            for p in self.pending:
                if p.id == notif_id:
                    changed = True
                    photo_to_delete = p.photo_file
                else:
                    remaining.append(p)
            if changed:
                self.pending = remaining
                self._save_state_locked()
        self._cleanup_photo_file(photo_to_delete)

    def mark_retry_or_drop(
        self,
        notif_id: str,
        *,
        now_wall: float | None = None,
        permanent: bool = False,
        retry_after: float | None = None,
    ) -> None:
        now_wall = time.time() if now_wall is None else now_wall
        photo_to_delete: str | None = None
        with self._lock:
            updated: list[PendingNotification] = []
            changed = False
            for p in self.pending:
                if p.id != notif_id:
                    updated.append(p)
                    continue
                changed = True
                if permanent or (now_wall - p.queued_at) > NOTIFICATION_MAX_AGE_SECONDS:
                    LOGGER.error("Dropping undeliverable notification %s (permanent=%s)", notif_id, permanent)
                    photo_to_delete = p.photo_file
                    continue
                p.attempts += 1
                backoff = retry_after if (retry_after is not None and retry_after > 0) else min(
                    60.0, 5.0 * (2 ** min(p.attempts - 1, 4))
                )
                p.next_attempt_at = now_wall + backoff
                updated.append(p)
            if changed:
                self.pending = updated
                self._save_state_locked()
        self._cleanup_photo_file(photo_to_delete)


class FrigateClient:
    def __init__(self, base_url: str) -> None:
        self.base_url = base_url.rstrip("/")

    def get_json(self, path: str) -> dict | list | None:
        url = f"{self.base_url}{path}"
        req = urllib.request.Request(url, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_FRIGATE) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            LOGGER.warning("Frigate GET %s failed: %s", path, exc)
            return None

    def get_stats(self) -> dict | None:
        data = self.get_json("/api/stats")
        return data if isinstance(data, dict) else None

    def fetch_photo(self, urls: list[str], stop_event: threading.Event | None = None) -> bytes | None:
        for idx, url in enumerate(urls):
            attempts = SNAPSHOT_RETRIES if idx == 0 and "/events/" in url else 1
            for attempt in range(attempts):
                try:
                    req = urllib.request.Request(url, method="GET")
                    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_FRIGATE) as resp:
                        data = resp.read()
                        if data and data.startswith(b"\xff\xd8") and len(data) >= 1024:
                            return data
                except Exception as exc:
                    LOGGER.debug("Photo fetch attempt %d failed for %s: %s", attempt + 1, url, exc)
                if attempt + 1 < attempts:
                    if stop_event is not None and stop_event.wait(SNAPSHOT_RETRY_DELAY):
                        return None
                    if stop_event is None:
                        time.sleep(SNAPSHOT_RETRY_DELAY)
        return None


class TelegramError(Exception):
    def __init__(
        self,
        message: str,
        *,
        permanent: bool = False,
        retry_after: float | None = None,
        migrate_to_chat_id: int | None = None,
    ) -> None:
        super().__init__(message)
        self.permanent = permanent
        self.retry_after = retry_after
        self.migrate_to_chat_id = migrate_to_chat_id


class TelegramClient:
    def __init__(self, bot_token: str) -> None:
        self._token = bot_token

    def _redact(self, text: str) -> str:
        return text.replace(self._token, "<redacted>") if self._token else text

    def _post(self, method: str, data: bytes, content_type: str) -> None:
        url = f"https://api.telegram.org/bot{self._token}/{method}"
        req = urllib.request.Request(
            url,
            data=data,
            method="POST",
            headers={"Content-Type": content_type},
        )
        try:
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_TELEGRAM) as resp:
                body = json.loads(resp.read().decode("utf-8"))
                if not body.get("ok"):
                    desc = self._redact(str(body.get("description") or "unknown error"))
                    raise TelegramError(f"Telegram {method} rejected: {desc}", permanent=False)
        except urllib.error.HTTPError as exc:
            body_text = ""
            retry_after: float | None = None
            migrate_to: int | None = None
            try:
                body_text = exc.read().decode("utf-8", errors="replace")
                parsed = json.loads(body_text)
                params = parsed.get("parameters") if isinstance(parsed, dict) else None
                if isinstance(params, dict):
                    if params.get("retry_after") is not None:
                        retry_after = _safe_float(params.get("retry_after"), 0.0) or None
                    if params.get("migrate_to_chat_id") is not None:
                        migrate_to = int(params["migrate_to_chat_id"])
            except Exception:
                pass
            permanent = 400 <= exc.code < 500 and exc.code != 429 and migrate_to is None
            raise TelegramError(
                self._redact(f"Telegram {method} HTTP {exc.code}: {body_text[:200]}"),
                permanent=permanent,
                retry_after=retry_after,
                migrate_to_chat_id=migrate_to,
            ) from None
        except TelegramError:
            raise
        except Exception as exc:
            raise TelegramError(self._redact(f"Telegram {method} error: {exc}"), permanent=False) from None

    def send_message(self, chat_id: int, text: str) -> None:
        payload = urllib.parse.urlencode(
            {
                "chat_id": str(chat_id),
                "text": text,
                "parse_mode": "HTML",
                "disable_web_page_preview": "true",
            }
        ).encode("utf-8")
        self._post("sendMessage", payload, "application/x-www-form-urlencoded")

    def send_photo(self, chat_id: int, caption: str, photo_bytes: bytes) -> None:
        boundary = f"----ParkingNotifier{uuid.uuid4().hex}"
        crlf = b"\r\n"
        parts: list[bytes] = []
        for field_name, value in (
            ("chat_id", str(chat_id)),
            ("caption", caption),
            ("parse_mode", "HTML"),
        ):
            parts.append(
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{field_name}"\r\n\r\n'
                f"{value}\r\n".encode("utf-8")
            )
        parts.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="photo"; filename="snapshot.jpg"\r\n'
            f"Content-Type: image/jpeg\r\n\r\n".encode("utf-8")
            + photo_bytes
            + crlf
        )
        parts.append(f"--{boundary}--\r\n".encode("utf-8"))
        body = b"".join(parts)
        self._post("sendPhoto", body, f"multipart/form-data; boundary={boundary}")


def _load_or_fetch_photo(
    notif: PendingNotification,
    machine: ParkingStateMachine,
    frigate: FrigateClient,
    stop_event: threading.Event | None,
) -> bytes | None:
    if notif.photo_file:
        try:
            data = Path(notif.photo_file).read_bytes()
            if data and data.startswith(b"\xff\xd8"):
                return data
        except OSError:
            pass
    if notif.photo_urls:
        fetched = frigate.fetch_photo(notif.photo_urls, stop_event=stop_event)
        if fetched:
            machine.attach_cached_photo(notif.id, fetched)
            return fetched
    return None


def deliver_pending(
    machine: ParkingStateMachine,
    frigate: FrigateClient,
    telegram: TelegramClient,
    *,
    stop_event: threading.Event | None = None,
    now_wall: float | None = None,
) -> None:
    for notif in machine.due_notifications(now_wall=now_wall):
        if stop_event is not None and stop_event.is_set():
            return
        photo_bytes = _load_or_fetch_photo(notif, machine, frigate, stop_event)
        chat_id = notif.chat_id
        for _attempt in range(2):
            try:
                if photo_bytes:
                    try:
                        telegram.send_photo(chat_id, notif.caption, photo_bytes)
                    except TelegramError as photo_exc:
                        if photo_exc.migrate_to_chat_id is not None:
                            raise
                        if photo_exc.permanent:
                            LOGGER.warning("sendPhoto failed (%s); falling back to text-only", photo_exc)
                            telegram.send_message(chat_id, notif.caption)
                        else:
                            raise
                else:
                    telegram.send_message(chat_id, notif.caption)
                machine.mark_delivered(notif.id)
                LOGGER.info("Delivered notification %s to chat_id=%s", notif.id, chat_id)
                break
            except TelegramError as exc:
                if exc.migrate_to_chat_id is not None and exc.migrate_to_chat_id != chat_id:
                    machine.apply_chat_migration(chat_id, exc.migrate_to_chat_id)
                    chat_id = exc.migrate_to_chat_id
                    continue
                LOGGER.warning("Delivery failed for %s: %s", notif.id, exc)
                machine.mark_retry_or_drop(
                    notif.id,
                    now_wall=now_wall,
                    permanent=exc.permanent,
                    retry_after=exc.retry_after,
                )
                break


def _touch_health_file(healthy: bool) -> None:
    try:
        if healthy:
            HEALTH_FILE.write_text(f"{int(time.time())}\n", encoding="utf-8")
        else:
            HEALTH_FILE.unlink(missing_ok=True)
    except OSError:
        pass


def run_service(config: NotifierConfig) -> int:
    if mqtt is None:
        LOGGER.error("paho-mqtt is required to run the service")
        return 1

    machine = ParkingStateMachine(config)
    frigate = FrigateClient(config.frigate_url)
    telegram = TelegramClient(config.telegram_bot_token)
    stop_event = threading.Event()
    delivery_wake = threading.Event()
    sync_requested = threading.Event()

    def _handle_signal(signum: int, _frame: object) -> None:
        LOGGER.info("Received signal %d; shutting down", signum)
        stop_event.set()
        delivery_wake.set()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    prefix = config.mqtt_topic_prefix
    events_topic = f"{prefix}/events"
    available_topic = f"{prefix}/available"
    activity_topic = f"{prefix}/camera_activity"
    on_connect_topic = f"{prefix}/onConnect"
    zone_topics: dict[str, tuple[str, str]] = {}
    for route in config.zones:
        if route.track_departure:
            for lbl in config.labels:
                zone_topics[f"{prefix}/{route.zone}/{lbl}"] = (route.zone, lbl)

    def _delivery_loop() -> None:
        while not stop_event.is_set():
            try:
                deliver_pending(machine, frigate, telegram, stop_event=stop_event)
            except Exception as exc:
                LOGGER.exception("Unexpected error in delivery thread: %s", exc)
            delivery_wake.wait(timeout=config.tick_interval_seconds)
            delivery_wake.clear()

    def on_connect(client, _userdata, _flags, reason_code, _properties=None) -> None:
        try:
            LOGGER.info("Connected to MQTT %s:%d (rc=%s)", config.mqtt_host, config.mqtt_port, reason_code)
            machine.set_mqtt_connected(True)
            client.subscribe(available_topic)
            client.subscribe(activity_topic)
            client.subscribe(events_topic)
            for topic in zone_topics:
                client.subscribe(topic)
            LOGGER.info(
                "Subscribed to %s, %s, %s and %d zone count topic(s)",
                available_topic,
                activity_topic,
                events_topic,
                len(zone_topics),
            )
            sync_requested.set()
        except Exception as exc:
            LOGGER.exception("Unhandled error in on_connect: %s", exc)

    def on_disconnect(_client, _userdata, _disconnect_flags, reason_code, _properties=None) -> None:
        try:
            machine.set_mqtt_connected(False)
            if not stop_event.is_set():
                LOGGER.warning("Disconnected from MQTT (rc=%s); paho will reconnect", reason_code)
        except Exception as exc:
            LOGGER.exception("Unhandled error in on_disconnect: %s", exc)

    def on_message(_client, _userdata, msg) -> None:
        try:
            topic = msg.topic
            if topic == available_topic:
                text = msg.payload.decode("utf-8", errors="replace")
                if machine.handle_availability(text):
                    sync_requested.set()
                return

            if topic == activity_topic:
                payload = json.loads(msg.payload.decode("utf-8"))
                if machine.handle_camera_activity(payload):
                    delivery_wake.set()
                return

            if topic == events_topic:
                payload = json.loads(msg.payload.decode("utf-8"))
                if machine.handle_frigate_event(payload):
                    delivery_wake.set()
                return

            zone_label = zone_topics.get(topic)
            if zone_label is not None:
                zone_name, lbl = zone_label
                count = int(msg.payload.decode("utf-8").strip())
                machine.handle_zone_count(zone_name, lbl, count)
        except Exception as exc:
            LOGGER.warning("Ignoring error processing MQTT message on %s: %s", getattr(msg, "topic", "?"), exc)

    client = mqtt.Client(
        callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
        client_id=config.mqtt_client_id,
    )
    client.on_connect = on_connect
    client.on_disconnect = on_disconnect
    client.on_message = on_message
    client.reconnect_delay_set(min_delay=1, max_delay=30)

    while not stop_event.is_set():
        try:
            client.connect(config.mqtt_host, config.mqtt_port, keepalive=60)
            break
        except Exception as exc:
            LOGGER.warning("MQTT connect to %s:%d failed (%s); retrying in 5s", config.mqtt_host, config.mqtt_port, exc)
            stop_event.wait(5.0)

    if stop_event.is_set():
        return 0

    delivery_thread = threading.Thread(target=_delivery_loop, name="telegram-delivery", daemon=True)
    delivery_thread.start()
    client.loop_start()
    disconnected_since: float | None = None
    last_on_connect_pub: float = -PERIODIC_SYNC_INTERVAL_SECONDS

    try:
        while not stop_event.is_set():
            now_mono = time.monotonic()
            connected = client.is_connected()
            if not connected:
                if disconnected_since is None:
                    disconnected_since = now_mono
                elif (now_mono - disconnected_since) > MAX_MQTT_DISCONNECT_SECONDS:
                    LOGGER.error("MQTT disconnected for >%ds; exiting for container restart", int(MAX_MQTT_DISCONNECT_SECONDS))
                    _touch_health_file(False)
                    return 1
            else:
                disconnected_since = None

            if connected and (sync_requested.is_set() or machine.needs_sync(now_mono)):
                if (now_mono - last_on_connect_pub) >= 10.0:
                    try:
                        client.publish(on_connect_topic, "", qos=0, retain=False)
                        last_on_connect_pub = now_mono
                        sync_requested.clear()
                    except Exception as exc:
                        LOGGER.warning("Failed to publish %s: %s", on_connect_topic, exc)

            if any(r.track_departure for r in config.zones):
                stats = frigate.get_stats()
                if machine.evaluate_departures(
                    stats=stats,
                    capture_photo=lambda urls: frigate.fetch_photo(urls, stop_event=stop_event),
                ):
                    delivery_wake.set()

            _touch_health_file(connected and machine.persistence_ok)
            stop_event.wait(timeout=config.tick_interval_seconds)
    finally:
        _touch_health_file(False)
        delivery_wake.set()
        client.loop_stop()
        try:
            client.disconnect()
        except Exception:
            pass
        delivery_thread.join(timeout=5.0)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Stateful Frigate MQTT parking notifier")
    parser.add_argument("--config", required=True, help="Path to JSON configuration file")
    parser.add_argument("--log-level", default="INFO")
    args = parser.parse_args()

    logging.basicConfig(
        level=getattr(logging, str(args.log_level).upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    cfg_path = Path(args.config)
    raw = json.loads(cfg_path.read_text(encoding="utf-8"))
    config = NotifierConfig.from_dict(raw)
    LOGGER.info(
        "Starting parking-notifier (%d zone route(s), departure tracking on: %s)",
        len(config.zones),
        ", ".join(r.zone for r in config.zones if r.track_departure) or "none",
    )
    return run_service(config)


if __name__ == "__main__":
    raise SystemExit(main())
