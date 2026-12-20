# frigate-nvr-ansible

Ansible playbook for a single Debian 13 (Trixie) host running [Frigate](https://frigate.video) 0.18, an internal MQTT + Telegram notification sidecar, a recording watchdog, nightly SQLite backups, and optional active-only Zabbix monitoring.

Configuration is rendered from templates, validated inside an isolated Frigate container before touching the running stack, and covered by unit tests and linters in CI.

## Architecture

```mermaid
flowchart LR
  Cam["IP Cameras (RTSP)"] -->|Direct record| Frigate["Frigate 0.18 (Docker)"]
  Cam -->|On-demand live| go2rtc["go2rtc (bundled)"]
  Frigate -->|MQTT events + activity| Mosq["Mosquitto (internal only)"]
  Mosq --> Notify["parking-notifier (Telegram)"]
  Frigate --> Media["/srv/frigate/media"]
  Frigate --> Config["/srv/frigate/config (SQLite + YAML)"]

  Watchdog["systemd: frigate-watchdog (1m)"] -->|logs + ffprobe + API| Frigate
  Watchdog -->|Spooled alerts| TG["Telegram Bot API"]
  Watchdog -->|Dead-man ping| HC["healthchecks.io"]

  Backup["systemd: frigate-backup (03:15)"] -->|Python sqlite3.backup| Config
  Collector["systemd: frigate-metrics (1m)"] -->|cgroup v2 JSON| Zabbix["Zabbix Agent 2 (active + PSK)"]
```

## Roles

| Role | Responsibility |
|---|---|
| `base` | Timezone, SSH hardening (`PermitRootLogin no`, `PasswordAuthentication no`), UFW, fail2ban, unattended-upgrades |
| `docker` | Docker CE + pinned Compose plugin (`docker_compose_plugin_version`), `python3-requests`, JSON log rotation, optional mount guard for a dedicated media disk |
| `frigate` | Builds & verifies YOLOv9-t 320 ONNX in OpenVINO, runs strict config validation without safe-mode fallback, pre-upgrade stopped backup, Frigate + internal-only Mosquitto + optional stateful `parking-notifier` sidecar |
| `frigate_backup` | Nightly (`03:15`, up to 5 min timer jitter) online SQLite backup (`sqlite3.Connection.backup`) of `frigate.db`, `.jwt_secret`, and `config.yml` with `UMask=0077` and retention pruning |
| `frigate_watchdog` | Minutely checks: single-shot restart on sustained segment-discard loops (only while camera video is flowing), `ffprobe` MP4 integrity alerts, offline-camera tracking, disk checks, disk-spooled Telegram alerts, healthchecks.io dead-man switch |
| `monitoring` | Optional (runs when Zabbix vars/secrets are set): pinned Zabbix Agent 2 (outbound active checks + TLS PSK, no Docker socket access), root-owned cgroup v2 memory collector, custom Ansible module (`zabbix_frigate`) reconciling host, template, graphs, triggers, and dashboard via API |

## Operational fixes built into the templates

- **HEVC VOD `status: 206` in Chromium VAAPI:** Remote TCP bursts with `-use_wallclock_as_timestamps 1` can make `nginx-vod-module` advertise bogus `FRAME-RATE=4285.714` in HLS `master.m3u8`. The primary camera template clamps minimum inter-frame spacing via FFmpeg's `setts` bitstream filter (`3400` ticks @ 90 kHz = 26.47 fps cap) with `-c:v copy -c:a copy`.
- **Missing HEVC VPS/SPS/PPS headers & slow `go2rtc` cold starts:** `audio_mode: ffmpeg_copy_opus` uses the `rtsp_fast` template (setting `-fpsprobesize 0` and omitting `-fflags nobuffer`) so FFmpeg replays the initial IDR keyframe and remuxes without re-encoding video (~1.4 s cold start vs 5–8 s).
- **Recording isolation:** `record_from_camera: true` records directly from the camera while `go2rtc` handles on-demand live view, avoiding 1-frame audio holes and multi-hour PTS jumps on reconnects.
- **MP4 segment probing:** Every minute `frigate-segment-check` probes the newest settled MP4 per online camera with `ffprobe` for missing video, truncated audio, stale files, or PTS duration blowups without raising false alerts for offline cameras.
- **Offline-camera alerts that survive log-format changes:** Frigate 0.18 renamed the frame-read failure logger from `frigate.video` to `frigate.video.ffmpeg`, which silently broke log-based offline detection. The watchdog now matches `frigate.video` and any sub-logger, and also treats `frigate_watchdog_segment_offline_threshold` (default 10) consecutive segment-check `offline` verdicts (`camera_fps` 0 and recordings stopped) as a fallback signal. Both share one alert flag per camera, so an outage gets one alert, and "back online" waits until both signals are clear.
- **Frigate 0.18 relative-coordinate bug:** Frigate 0.18 compares coordinate strings lexicographically against `"1.0"`, so `"1.000"` triggers pixel-integer parsing and drops into safe mode. Masks and zones stay `<= 0.999` and are checked in unit tests.
- **YOLOv9-t 320 OpenVINO model & strict pre-deploy validation:** Builds `yolov9-t-320.onnx` via Docker BuildKit with pinned commit + mandatory weights SHA-256 + `onnx.checker.check_model`, compiles and runs a dummy inference inside Frigate's OpenVINO CPU runtime before deploy, and validates `config.yml` directly via `FrigateConfig.load(install=True)` (avoiding Frigate 0.18.4's `--validate-config` safe-mode exit-0 fallback).
- **Night floodlight / Color↔IR false alarms:** Combines YOLOv9-t 320 (`min_score: 0.45`, `threshold: 0.6`), `motion.lightning_threshold: 0.5`, `detect.max_disappeared: 90` (30 s at 3 fps), `detect.stationary.interval: 300` (100 s), and zone `loitering_time: 15` to keep parked cars attached to one `event_id` in B&W IR darkness while letting the motion background recalibrate. (`motion.skip_motion_threshold` is intentionally left unset on Frigate 0.18.4, where `ImprovedMotionDetector.detect()` returns early before `cv2.accumulateWeighted()` and permanently deadlocks background calibration.)
- **Stateful arrival & departure Telegram notifications (`parking-notifier`):** Replaces `frigate-notify` with a non-root (`10001:10001`), read-only Python sidecar synced to Frigate's live tracker (`frigate/onConnect` -> `frigate/camera_activity` + `frigate/available`). Supports per-zone Telegram routing (`parking_right` arrival + 60 s confirmed departure with empty-bay photo and parked duration; `parking_left` arrival-only), disk-persisted state, camera-health / cold-start gates, captured-at-decision photos, and Telegram `retry_after` + supergroup migration handling.
- **Pre-upgrade backup and optional dedicated media disk:** Config validation runs first in an isolated container; when `frigate_image_tag` changes, Ansible pauses the watchdog, stops Frigate, copies config + DB + Compose to `/srv/frigate/upgrade-backups/<timestamp>/`, and resumes the watchdog in `always:`. Setting `frigate_media_disk_label` (e.g. `frigate-media`) mounts a dedicated ext4 disk at `/srv/frigate/media` with `noatime` and refuses to mount over unmigrated files on `/`.

## Prerequisites & TLS note

- **Target host:** Debian 13 (Trixie) with SSH key access and a **non-root user with passwordless sudo** (`base` sets `PermitRootLogin no` and `PasswordAuthentication no`).
- **Reverse proxy & TLS:** By default `frigate_tls_enabled` is `false` and port `8971` binds to `127.0.0.1` (`frigate_bind_address: 127.0.0.1`). Terminate HTTPS for `https://<FRIGATE_HOSTNAME>` in a reverse proxy (Caddy/Nginx/Traefik) on the same host, or set `frigate_bind_address` to a private LAN/VPN IP if your reverse proxy runs elsewhere. Note that Docker-published ports bypass UFW.
- **First admin password:** On a brand-new Frigate install, read the generated `admin` password from `docker logs frigate`.

## Quickstart

### 1. Customize defaults

Review [`ansible/group_vars/all/main.yml`](ansible/group_vars/all/main.yml) and [`ansible/inventories/prod/hosts.yml`](ansible/inventories/prod/hosts.yml) for timezone, camera channels, and zone polygons.

If you attach a separate ext4 disk for rolling media, label it before deploying and set `frigate_media_disk_label: frigate-media`:

```sh
mkfs.ext4 -L frigate-media -m 1 /dev/<device>
```

### 2. Configure GitHub Secrets & Variables

Create a `production` GitHub Actions environment (recommended: enable **Required reviewers** because `deploy.yml` allows selecting a `ref`).

#### Required Secrets
| Secret | Purpose |
|---|---|
| `SSH_HOST`, `SSH_PORT`, `SSH_USER`, `SSH_PRIVATE_KEY`, `SSH_KNOWN_HOSTS` | Non-root SSH access (`SSH_KNOWN_HOSTS` uses `[host]:port` for non-22 ports; `server_ssh_port` follows `SSH_PORT`) |
| `FRIGATE_HOSTNAME` | Public HTTPS FQDN for Frigate UI links and WebRTC candidate |

#### Optional Secrets (auto-enable features when set)
| Secret | Purpose |
|---|---|
| `FRIGATE_CAMERA_1_LOGIN`, `FRIGATE_CAMERA_1_PASSWORD`, `FRIGATE_CAMERA_1_ADDRESS` | Enables primary camera (`outdoor_cam`) |
| `FRIGATE_CAMERA_2_LOGIN`, `FRIGATE_CAMERA_2_PASSWORD`, `FRIGATE_CAMERA_2_ADDRESS` | Enables secondary camera (`indoor_cam`) |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` | Enables watchdog/backup alerts and default `frigate-notify` Telegram alerts (numeric chat ID) |
| `FRIGATE_NOTIFY_TELEGRAM_CHAT_ID` | Optional second numeric Telegram chat/group ID for `parking_right` alerts |
| `FRIGATE_WATCHDOG_HEALTHCHECK_URL` | Optional dead-man's switch URL (e.g. healthchecks.io) |
| `ZABBIX_API_TOKEN`, `ZABBIX_AGENT_PSK` | Enables `monitoring` role (64 hex chars for PSK; requires `ZABBIX_SERVER` and `ZABBIX_API_URL` below) |

#### Optional Repository Variables
| Variable | Purpose |
|---|---|
| `ZABBIX_SERVER` | Zabbix server hostname/IP for active checks (required if Zabbix secrets are set) |
| `ZABBIX_API_URL` | Zabbix JSON-RPC URL, preferably `https://...` (required if Zabbix secrets are set) |
| `FRIGATE_NOTIFICATIONS_EMAIL` | Optional email for Frigate's notification config (default `alerts@example.com`) |

### 3. Deploy

Via GitHub Actions (`deploy` workflow, `workflow_dispatch`):

```sh
# Full deploy (first run on a fresh host)
gh workflow run deploy.yml -f ref=main

# Dry run on an already-provisioned host (checks base, docker, and monitoring;
# frigate / backup / watchdog roles skip check mode)
gh workflow run deploy.yml -f ref=main -f check_only=true

# Scoped tag deploy (base, docker, frigate, frigate_backup, frigate_watchdog, monitoring)
gh workflow run deploy.yml -f ref=main -f tags=frigate
```

Or locally with Ansible (export the same env vars used by `deploy.yml`):

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/ansible-galaxy collection install -r ansible/collections/requirements.yml

export FRIGATE_HOSTNAME="frigate.example.com"
# Optional: export FRIGATE_CAMERA_1_*, TELEGRAM_*, ZABBIX_*

ANSIBLE_CONFIG=ansible/ansible.cfg \
  .venv/bin/ansible-playbook -i ansible/inventories/prod/hosts.yml ansible/site.yml \
  -e ansible_host=192.0.2.100 -e ansible_user=deploy -e ansible_port=22
```

## Local validation & tests

CI ([`.github/workflows/ci.yml`](.github/workflows/ci.yml)) runs these checks on PRs and pushes to `main`:

```sh
.venv/bin/python -m unittest discover -s tests -v
.venv/bin/yamllint .
.venv/bin/ansible-playbook -i ansible/inventories/prod/hosts.yml ansible/site.yml --syntax-check
.venv/bin/ansible-lint ansible
```

## Docs

- [docs/camera-onboarding.md](docs/camera-onboarding.md) — camera stream schema, `go2rtc` options, WebRTC, and Telegram zone routing

## License

[MIT](LICENSE)
