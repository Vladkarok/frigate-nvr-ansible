# Camera Onboarding & Stream Notes

## Built-in cameras from GitHub secrets

Two camera slots (`outdoor_cam` and `indoor_cam`) are enabled automatically when all three secrets for a slot are present:

- `FRIGATE_CAMERA_1_LOGIN`, `FRIGATE_CAMERA_1_PASSWORD`, `FRIGATE_CAMERA_1_ADDRESS`
- `FRIGATE_CAMERA_2_LOGIN`, `FRIGATE_CAMERA_2_PASSWORD`, `FRIGATE_CAMERA_2_ADDRESS`

By default the generated RTSP URLs follow the Hikvision / EZVIZ path layout:

- main stream: `rtsp://<login>:<password>@<address>/Streaming/Channels/101`
- substream: `rtsp://<login>:<password>@<address>/Streaming/Channels/102`

Note: credentials are interpolated directly into the RTSP URL, so URL-encode reserved characters (`@`, `:`, `/`, `#`, `%`) if your camera password uses them. Non-secret defaults (camera names, channels, codecs, zones, retention) live in [`ansible/group_vars/all/main.yml`](../ansible/group_vars/all/main.yml). If only one or two of a camera's three secrets are set, the playbook fails early with an assertion error.

## Recommended camera-side settings

- Video codec: `H.264` (or `H.265` / HEVC with `audio_mode: ffmpeg_copy_opus` when raw RTSP SDP omits VPS/SPS/PPS headers; add the bounded `setts` bitstream filter if remote TCP bursts cause HLS `FRAME-RATE` spikes)
- Audio codec: `AAC`
- Disable vendor "smart" codecs (`H.264+`, `H.265+`)
- Match keyframe interval to FPS (`1x`)
- Use a high-resolution main stream for recording/live and a lower-resolution substream for motion/object detection

## Why `record_from_camera` and `go2rtc` are split

- Bundled `go2rtc` serves MSE/WebRTC live view and optional substream restreaming.
- Cameras with broken or non-monotonic RTP timestamps set `record_from_camera: true` so Frigate's recording `ffmpeg` connects directly to the camera with `preset-rtsp-generic`, while `go2rtc` handles on-demand live view. This prevents `go2rtc` EOF reconnects from producing 1-frame audio holes or multi-hour PTS jumps in recorded MP4 segments.
- For cameras whose raw RTSP SDP lacks RFC 7798 HEVC VPS/SPS/PPS headers, `audio_mode: ffmpeg_copy_opus` uses the `rtsp_fast` template (`-fpsprobesize 0 -probesize 2000000 -analyzeduration 5000000 -use_wallclock_as_timestamps 1`, omitting `-fflags nobuffer`) so FFmpeg replays the initial IDR keyframe and remuxes without re-encoding video (~1% CPU, ~1.4 s cold start).

## Audio and two-way talk

- The main restream adds `#backchannel=0` by default so Frigate's recording, detection, and normal live view do not hold the camera's audio backchannel open.
- Setting `two_way_talk: true` generates a second `*_twoway` stream without `#backchannel=0` for WebRTC talkback on port `8555`.
- `audio_mode` options:
  - `aac_opus`: raw RTSP passthrough + Opus transcode for WebRTC
  - `ffmpeg_copy_opus`: FFmpeg remux (`-c:v copy -c:a copy`) via `rtsp_fast` + Opus for WebRTC
  - `aac_transcode`: copy video and transcode non-AAC audio to AAC, then derive Opus
  - `video_only`: omit audio from live view

## Camera variable schema

Each entry in `frigate_cameras` (or `frigate_cameras_extra`) supports:

- `name`: Frigate camera name
- `main_rtsp_url`, `sub_rtsp_url`: RTSP URLs
- `main_stream_name`, `detect_stream_name`, `talk_stream_name`: optional custom `go2rtc` stream names
- `audio_mode`: `aac_opus` | `ffmpeg_copy_opus` | `aac_transcode` | `video_only`
- `record_from_camera`: bypass `go2rtc` for recording (`true` / `false`)
- `record_enabled`, `record_continuous_days`, `record_alert_days`, `record_detection_days`: recording retention settings (`record_enabled` defaults to `false`)
- `record_output_args`: optional list of FFmpeg output args (for example the bounded `setts` bitstream filter)
- `two_way_talk`, `enable_audio_detection`: booleans
- `detect_enabled`, `detect_fps`, `detect_width`, `detect_height`, `detect_max_disappeared`, `detect_stationary_interval`
- `motion_masks`, `motion_lightning_threshold`, `motion_skip_motion_threshold`
- `objects_track`, `objects_filters` (supports `min_score`, `threshold`, `min_area`)
- `snapshots_enabled`, `snapshots_bounding_box`, `snapshots_required_zones`, `snapshots_retain_days`
- `notifications_enabled`, `review_alert_labels`, `review_alert_required_zones`
- `zones`: Frigate 0.18 zone definitions (keep all relative coordinates `<= 0.999` — Frigate 0.18 compares coordinate strings lexicographically against `"1.0"`, so `"1.000"` triggers pixel-int parsing and crashes into safe mode)
- `ffmpeg_retry_interval`: seconds between FFmpeg restart attempts after an outage (default `10`; raise to `60` on cameras behind links with periodic drops)

### Custom camera example

Store camera credentials in environment variables or an encrypted vars file rather than committing plain passwords to Git.

```yaml
frigate_cameras_extra:
  - name: front_door
    main_rtsp_url: "rtsp://{{ lookup('ansible.builtin.env', 'FRONT_DOOR_LOGIN') }}:{{ lookup('ansible.builtin.env', 'FRONT_DOOR_PASSWORD') }}@192.0.2.30:554/live_main"
    sub_rtsp_url: "rtsp://{{ lookup('ansible.builtin.env', 'FRONT_DOOR_LOGIN') }}:{{ lookup('ansible.builtin.env', 'FRONT_DOOR_PASSWORD') }}@192.0.2.30:554/live_sub"
    audio_mode: aac_opus
    two_way_talk: false
    record_from_camera: true
    record_enabled: true
    record_continuous_days: 14.0
    record_alert_days: 14.0
    record_detection_days: 14.0
    enable_audio_detection: false
    detect_enabled: true
    detect_fps: 3
    detect_width: 768
    detect_height: 432
```

## WebRTC candidates

The default candidate list is `<FRIGATE_HOSTNAME>:8555` plus `stun:8555`. If you access Frigate over a VPN or Tailscale, append the host's private VPN IP to `frigate_webrtc_candidates`.

## Telegram zone notifications

Parking/zone alerts are delivered by the internal [`0x2142/frigate-notify`](https://github.com/0x2142/frigate-notify) sidecar listening on the internal-only Mosquitto broker (`frigate/events`).

- Set `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` for single-chat alerts.
- Set `FRIGATE_NOTIFY_TELEGRAM_CHAT_ID` to a second numeric Telegram chat/group ID to split `parking_right` alerts into a dedicated group (where you can assign a custom notification sound) while keeping `parking_left` and watchdog/backup alerts in `TELEGRAM_CHAT_ID`.
- Adjust `zones.<name>.loitering_time` (default `15` seconds) to control how long a vehicle must stay in a zone before triggering an alert.
