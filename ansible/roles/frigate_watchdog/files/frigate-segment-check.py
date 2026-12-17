#!/usr/bin/python3
"""Inspect the newest recorded MP4 segment per enabled Frigate camera.

Detects silent recording corruption that Frigate's discard logs miss:
- stale recordings (no fresh segment while the camera is online)
- missing video track or bogus video duration (e.g. 0.04s for 100 frames)
- corrupted container duration / PTS blowup (e.g. 10h-23h on a 4s clip)
- truncated/1-frame audio track that causes browser HLS MSE stall loops
- excessive audio/video start-time divergence
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

DATE_DIR_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
HOUR_DIR_RE = re.compile(r"^\d{2}$")


def parse_float(value) -> float | None:
    if value is None or value == "N/A":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def find_latest_segment(
    recordings_root: Path,
    camera: str,
    *,
    now: float | None = None,
    min_file_age: float = 5.0,
) -> Path | None:
    """Find the newest settled .mp4 segment for a camera without scanning the whole tree.

    Skips files modified within `min_file_age` seconds so we never probe a
    segment while Frigate is still finishing its faststart move; falls back to
    the newest file if no settled segment exists yet.
    """
    if not recordings_root.is_dir():
        return None
    fallback: Path | None = None
    date_dirs = sorted(
        (d for d in recordings_root.iterdir() if d.is_dir() and DATE_DIR_RE.match(d.name)),
        key=lambda p: p.name,
        reverse=True,
    )
    for date_dir in date_dirs:
        hour_dirs = sorted(
            (h for h in date_dir.iterdir() if h.is_dir() and HOUR_DIR_RE.match(h.name)),
            key=lambda p: p.name,
            reverse=True,
        )
        for hour_dir in hour_dirs:
            cam_dir = hour_dir / camera
            if not cam_dir.is_dir():
                continue
            mp4s = sorted(
                (f for f in cam_dir.iterdir() if f.is_file() and f.suffix == ".mp4"),
                key=lambda p: p.name,
                reverse=True,
            )
            for candidate in mp4s:
                if fallback is None:
                    fallback = candidate
                if now is None or min_file_age <= 0:
                    return candidate
                try:
                    age = now - candidate.stat().st_mtime
                except FileNotFoundError:
                    continue
                if age >= min_file_age:
                    return candidate
    return fallback


def camera_expects_audio(cam_cfg: dict) -> bool:
    """Return True if the camera's record output_args explicitly keep audio."""
    record_args = ((cam_cfg.get("ffmpeg") or {}).get("output_args") or {}).get("record")
    if isinstance(record_args, list):
        tokens = [str(t) for t in record_args]
        return "-an" not in tokens and any(t in ("-c:a", "-acodec") or "audio" in t for t in tokens)
    if isinstance(record_args, str):
        return "-an" not in record_args.split() and ("audio" in record_args or "-c:a" in record_args)
    return False


def camera_has_detect_input(cam_cfg: dict) -> bool:
    """Return True when Frigate decodes a detect-role stream for camera_fps/motion.

    Even with detect.enabled=False (object inference off), a camera with a
    detect-role input still populates camera_fps in /api/stats.
    """
    inputs = (cam_cfg.get("ffmpeg") or {}).get("inputs")
    if isinstance(inputs, list):
        return any("detect" in (inp.get("roles") or []) for inp in inputs if isinstance(inp, dict))
    return bool((cam_cfg.get("detect") or {}).get("enabled", True))


def evaluate_probe(
    probe: dict,
    *,
    max_duration: float = 60.0,
    min_video_duration: float = 1.0,
    min_audio_duration: float = 1.0,
    min_audio_ratio: float = 0.5,
    max_av_offset: float = 10.0,
    expect_audio: bool = False,
) -> str | None:
    """Return a human-readable problem string, or None when the segment looks healthy."""
    streams = probe.get("streams") or []
    fmt = probe.get("format") or {}

    videos = [s for s in streams if s.get("codec_type") == "video"]
    if not videos:
        return "missing video stream"

    v_dur = parse_float(videos[0].get("duration"))
    v_start = parse_float(videos[0].get("start_time"))
    fmt_dur = parse_float(fmt.get("duration"))

    if fmt_dur is None:
        return "missing container duration"
    if fmt_dur > max_duration:
        return f"abnormal container duration ({fmt_dur:.1f}s > {max_duration:.0f}s)"

    if v_dur is None:
        return "missing video duration"
    if v_dur < min_video_duration:
        return f"video duration too short ({v_dur:.3f}s < {min_video_duration:.1f}s)"
    if v_dur > max_duration:
        return f"video duration too long ({v_dur:.1f}s > {max_duration:.0f}s)"

    audios = [s for s in streams if s.get("codec_type") == "audio"]
    if not audios:
        if expect_audio:
            return "missing expected audio stream"
        return None

    a_dur = parse_float(audios[0].get("duration"))
    a_start = parse_float(audios[0].get("start_time"))
    required_audio = (
        max(min_audio_duration, v_dur * min_audio_ratio)
        if v_dur >= min_audio_duration * 2.0
        else v_dur * min_audio_ratio
    )
    if a_dur is None or a_dur < required_audio:
        actual = "missing" if a_dur is None else f"{a_dur:.4f}s"
        return f"truncated audio track ({actual} in {v_dur:.1f}s video)"
    if v_start is not None and a_start is not None and abs(a_start - v_start) > max_av_offset:
        return f"audio/video timestamp offset ({a_start - v_start:+.1f}s)"

    return None


def docker_json(container: str, url: str) -> dict:
    proc = subprocess.run(
        ["docker", "exec", container, "curl", "-sf", "--max-time", "8", url],
        capture_output=True,
        text=True,
        timeout=15,
        check=True,
    )
    return json.loads(proc.stdout)


def probe_in_container(container: str, container_path: str) -> dict:
    script = (
        'bin=$(command -v ffprobe || ls -1v /usr/lib/ffmpeg/*/bin/ffprobe 2>/dev/null | tail -n 1); '
        '[ -n "$bin" ] || exit 127; '
        'exec "$bin" -v error -show_format -show_streams -of json "$1"'
    )
    proc = subprocess.run(
        ["docker", "exec", container, "sh", "-c", script, "_", container_path],
        capture_output=True,
        text=True,
        timeout=15,
        check=True,
    )
    return json.loads(proc.stdout)


def check_cameras(
    *,
    container: str,
    recordings_root: Path,
    container_recordings_root: str = "/media/frigate/recordings",
    max_age: float = 180.0,
    detect_stall_max_age: float = 45.0,
    max_duration: float = 60.0,
    min_video_duration: float = 1.0,
    min_audio_duration: float = 1.0,
    max_av_offset: float = 10.0,
    now: float | None = None,
    config: dict | None = None,
    stats: dict | None = None,
    probe_fn=None,
) -> dict[str, dict[str, str]]:
    """Check all enabled recording cameras and return {camera: {status, reason}}."""
    if config is None:
        config = docker_json(container, "http://127.0.0.1:5000/api/config")
    if stats is None:
        stats = docker_json(container, "http://127.0.0.1:5000/api/stats")
    if probe_fn is None:
        probe_fn = lambda rel: probe_in_container(
            container, f"{container_recordings_root.rstrip('/')}/{rel}"
        )
    if now is None:
        now = time.time()

    results: dict[str, dict[str, str]] = {}
    cam_stats = stats.get("cameras") or {}
    for cam, cam_cfg in sorted((config.get("cameras") or {}).items()):
        if not cam_cfg.get("enabled", True):
            continue
        if not (cam_cfg.get("record") or {}).get("enabled", False):
            continue

        has_detect_input = camera_has_detect_input(cam_cfg)
        stats_entry = cam_stats.get(cam)
        if has_detect_input and stats_entry is None:
            results[cam] = {"status": "bad", "reason": "camera missing from /api/stats"}
            continue

        cam_fps = parse_float((stats_entry or {}).get("camera_fps")) or 0.0
        detect_stalled = has_detect_input and cam_fps <= 0.0

        latest = find_latest_segment(recordings_root, cam, now=now)
        continuous_days = parse_float(((cam_cfg.get("record") or {}).get("continuous") or {}).get("days")) or 0.0
        if latest is None:
            if detect_stalled:
                results[cam] = {"status": "offline", "reason": "camera_fps is 0"}
            elif continuous_days > 0:
                results[cam] = {"status": "bad", "reason": "no recording segments found"}
            else:
                results[cam] = {"status": "ok", "reason": "no event segments yet"}
            continue

        try:
            age = now - latest.stat().st_mtime
        except FileNotFoundError:
            results[cam] = {"status": "ok", "reason": "segment rotated during check"}
            continue

        offline_age = min(max_age, detect_stall_max_age)
        if detect_stalled and (continuous_days <= 0 or age > offline_age):
            # Both detect and recordings stopped -> camera genuinely offline
            # (e.g. unplugged camera or scheduled router reboot; handled
            # by check_cameras_offline). Keep the cutoff below the 60s watchdog
            # cadence so a newly offline camera never trips 3 consecutive
            # "detect stream stalled" checks before max_age (240s) elapses.
            reason = (
                "camera_fps is 0"
                if continuous_days <= 0
                else f"camera_fps is 0 and recordings stopped (latest {latest.name} is {int(age)}s old)"
            )
            results[cam] = {"status": "offline", "reason": reason}
            continue

        if continuous_days > 0 and age > max_age:
            results[cam] = {
                "status": "bad",
                "reason": f"recordings stale (latest {latest.name} is {int(age)}s old)",
            }
            continue

        rel = latest.relative_to(recordings_root).as_posix()
        try:
            probe = probe_fn(rel)
        except Exception as exc:
            if not latest.exists():
                results[cam] = {"status": "ok", "reason": "segment rotated during probe"}
            else:
                results[cam] = {"status": "bad", "reason": f"ffprobe failed on {latest.name}: {exc}"}
            continue

        problem = evaluate_probe(
            probe,
            max_duration=max_duration,
            min_video_duration=min_video_duration,
            min_audio_duration=min_audio_duration,
            max_av_offset=max_av_offset,
            expect_audio=camera_expects_audio(cam_cfg),
        )
        if problem:
            results[cam] = {"status": "bad", "reason": f"{latest.name}: {problem}"}
        elif detect_stalled:
            results[cam] = {
                "status": "bad",
                "reason": f"detect stream stalled (camera_fps is 0 while {latest.name} is still writing)",
            }
        else:
            results[cam] = {"status": "ok", "reason": latest.name}

    return results


def main() -> int:
    parser = argparse.ArgumentParser(description="Check latest Frigate recording segment health")
    parser.add_argument("--container", default="frigate")
    parser.add_argument("--recordings-root", default="/srv/frigate/media/recordings")
    parser.add_argument("--max-age", type=float, default=180.0)
    parser.add_argument("--detect-stall-max-age", type=float, default=45.0)
    parser.add_argument("--max-duration", type=float, default=60.0)
    parser.add_argument("--min-video-duration", type=float, default=1.0)
    parser.add_argument("--min-audio-duration", type=float, default=1.0)
    parser.add_argument("--max-av-offset", type=float, default=10.0)
    args = parser.parse_args()

    try:
        results = check_cameras(
            container=args.container,
            recordings_root=Path(args.recordings_root),
            max_age=args.max_age,
            detect_stall_max_age=args.detect_stall_max_age,
            max_duration=args.max_duration,
            min_video_duration=args.min_video_duration,
            min_audio_duration=args.min_audio_duration,
            max_av_offset=args.max_av_offset,
        )
    except Exception as exc:
        print(f"frigate-segment-check: {exc}", file=sys.stderr)
        return 1

    for cam, info in results.items():
        # Tab-separated: camera<TAB>status<TAB>reason
        reason = info["reason"].replace("\t", " ").replace("\n", " ")
        print(f"{cam}\t{info['status']}\t{reason}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
