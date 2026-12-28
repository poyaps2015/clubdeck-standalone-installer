#!/usr/bin/env python3
"""Isolated Clubhouse -> Agora Native SDK 2.4.12 PCM Publisher PoC.

- Read-only profile access (never modifies /data/config/Clubdeck/profile.json)
- Redacts all tokens/secrets from logs
- 300ms bounded producer-consumer PCM queue (60 frames max, 30-frame prefill)
- 10ms real-time pacing, cumulative PTS (0, 10, 20...), no burst-sending overdue frames
- Hard 60-second cap + safe SIGALRM/SIGINT/SIGTERM unwinding through try/finally
"""
import argparse
import json
import logging
import os
import queue
import signal
import subprocess
import sys
import threading
import time
import urllib.request
from typing import Any, Callable, Dict, Iterable, Optional, Tuple

CLUBHOUSE_API_BASE = "https://www.clubhouseapi.com/api"
DEFAULT_PROFILE_PATH = "/data/config/Clubdeck/profile.json"
FFMPEG_BIN = "/usr/bin/ffmpeg"

SAMPLE_RATE = 48000
CHANNELS = 2
BYTES_PER_SAMPLE = 2
FRAME_MS = 10
FRAME_BYTES = (SAMPLE_RATE // 1000) * CHANNELS * BYTES_PER_SAMPLE * FRAME_MS  # 1920
PREBUFFER_FRAMES = 30   # 300ms
MAX_QUEUE_FRAMES = 60   # 600ms hard cap
MAX_DURATION_SEC = 60.0
SILENCE_FRAME = bytearray(FRAME_BYTES)


class HardLimitExceeded(Exception):
    """Raised by SIGALRM handler to unwind cleanly through try/finally."""


class RedactingFilter(logging.Filter):
    """Masks any registered secret strings in log records."""

    def __init__(self, secrets: Iterable[str] = ()):
        super().__init__()
        self._secrets = [s for s in secrets if s]

    def add_secret(self, secret: Optional[str]) -> None:
        if secret and secret not in self._secrets:
            self._secrets.append(secret)

    def _redact(self, text: str) -> str:
        for s in self._secrets:
            if s in text:
                text = text.replace(s, "[REDACTED]")
        return text

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = self._redact(record.msg)
        if record.args:
            if isinstance(record.args, tuple):
                record.args = tuple(
                    self._redact(a) if isinstance(a, str) else a for a in record.args
                )
            elif isinstance(record.args, dict):
                record.args = {
                    k: self._redact(v) if isinstance(v, str) else v
                    for k, v in record.args.items()
                }
        return True


def load_profile_readonly(path: str = DEFAULT_PROFILE_PATH) -> Dict[str, Any]:
    """Read required fields from Clubdeck profile.json strictly read-only."""
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    auth_token = (data.get("tokens") or {}).get("auth") or data.get("auth_token")
    user_id = (data.get("user") or {}).get("user_id") or data.get("user_id")
    agora_key = data.get("agoraKey") or data.get("agora_key")
    device_id = data.get("deviceId") or data.get("device_id")
    missing = [
        k for k, v in (
            ("auth_token", auth_token),
            ("user_id", user_id),
            ("agoraKey", agora_key),
            ("deviceId", device_id),
        ) if not v
    ]
    if missing:
        raise ValueError(f"Profile missing required fields: {', '.join(missing)}")
    return {
        "auth_token": str(auth_token),
        "user_id": str(user_id),
        "agora_key": str(agora_key),
        "device_id": str(device_id),
    }


def build_ch_headers(auth_token: str, user_id: str, device_id: str) -> Dict[str, str]:
    return {
        "Authorization": f"Token {auth_token}",
        "Content-Type": "application/json; charset=utf-8",
        "Accept": "application/json",
        "CH-Languages": "en-US",
        "CH-Locale": "en_US",
        "CH-AppBuild": "305",
        "CH-AppVersion": "0.1.28",
        "CH-UserID": str(user_id),
        "CH-DeviceId": str(device_id),
        "User-Agent": "clubhouse/305 (iPhone; iOS 14.4; Scale/2.00)",
    }


def ch_post(
    endpoint: str,
    payload: Dict[str, Any],
    headers: Dict[str, str],
    timeout: float = 10.0,
    opener: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    url = f"{CLUBHOUSE_API_BASE}/{endpoint.lstrip('/')}"
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    fn = opener or urllib.request.urlopen
    with fn(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
        return json.loads(raw)


def join_channel(channel: str, headers: Dict[str, str], opener=None) -> Dict[str, Any]:
    return ch_post(
        "join_channel",
        {
            "channel": channel,
            "attribution_source": "feed",
            "attribution_details": "eyJpc19leHBsb3JlIjpmYWxzZX0=",
        },
        headers,
        timeout=10.0,
        opener=opener,
    )


def active_ping(channel: str, headers: Dict[str, str], opener=None) -> Dict[str, Any]:
    return ch_post("active_ping", {"channel": channel}, headers, timeout=10.0, opener=opener)


def leave_channel(channel: str, headers: Dict[str, str], opener=None) -> Dict[str, Any]:
    return ch_post("leave_channel", {"channel": channel}, headers, timeout=10.0, opener=opener)


def read_exact(stream, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = stream.read(n - len(buf))
        if not chunk:
            break
        buf.extend(chunk)
    return bytes(buf)


def run_pcm_publish_loop(
    frame_queue: "queue.Queue[bytearray]",
    push_fn: Callable[[bytearray, int, int, int], int],
    duration_sec: float,
    stop_event: threading.Event,
    clock: Callable[[], float] = time.monotonic,
    sleeper: Callable[[float], None] = time.sleep,
    producer_done: Optional[threading.Event] = None,
) -> Dict[str, Any]:
    """10ms paced PCM consumer loop.

    Policies:
    - Cumulative PTS: 0, 10, 20, ... (strictly monotonic, +10ms per pushed frame).
    - Late-frame / no-burst policy: if clock() > next_tick (OS stall), do NOT
      burst-send overdue frames; re-anchor next_tick = clock() so subsequent
      frames remain paced at 10ms intervals.
    - Underrun policy: if queue is empty, push a 1920-byte silence frame rather
      than blocking or breaking PTS monotonicity.
    """
    capped_sec = min(float(duration_sec), MAX_DURATION_SEC)
    max_frames = int((capped_sec * 1000.0) // FRAME_MS)
    start_t = clock()
    deadline = start_t + capped_sec
    next_tick = start_t
    pts_ms = 0

    frames_pushed = 0
    underruns = 0
    late_resets = 0
    last_ret = 0

    while not stop_event.is_set() and frames_pushed < max_frames and clock() < deadline:
        try:
            frame = frame_queue.get_nowait()
        except queue.Empty:
            if producer_done is not None and producer_done.is_set():
                break
            underruns += 1
            frame = bytearray(SILENCE_FRAME)

        ret = push_fn(frame, SAMPLE_RATE, CHANNELS, pts_ms)
        last_ret = ret
        if ret != 0:
            break

        frames_pushed += 1
        pts_ms += FRAME_MS

        next_tick += FRAME_MS / 1000.0
        now = clock()
        sleep_s = next_tick - now
        if sleep_s > 0:
            sleeper(sleep_s)
        else:
            # No-burst policy: re-anchor clock instead of bursting overdue frames
            late_resets += 1
            next_tick = now

    return {
        "frames_pushed": frames_pushed,
        "final_pts_ms": pts_ms,
        "underruns": underruns,
        "late_resets": late_resets,
        "last_ret": last_ret,
        "elapsed_s": clock() - start_t,
    }


def run_poc(
    channel: str,
    audio_path: str,
    duration_sec: float = MAX_DURATION_SEC,
    profile_path: str = DEFAULT_PROFILE_PATH,
    logger: Optional[logging.Logger] = None,
    opener=None,
    agora_module=None,
    ffmpeg_popen=None,
    install_signals: bool = True,
) -> Dict[str, Any]:
    """Execute bounded Clubhouse + Agora 2.4.12 PCM publishing with guaranteed cleanup."""
    log = logger or logging.getLogger("agora_pcm_poc")
    redactor = RedactingFilter()
    log.addFilter(redactor)

    capped_sec = min(float(duration_sec), MAX_DURATION_SEC)
    stop_event = threading.Event()
    connected_event = threading.Event()

    profile = load_profile_readonly(profile_path)
    redactor.add_secret(profile["auth_token"])
    headers = build_ch_headers(profile["auth_token"], profile["user_id"], profile["device_id"])

    if agora_module is None:
        from agora.rtc import agora_base, agora_service, rtc_connection_observer
        agora_ns = type("AgoraNS", (), {
            "AgoraService": agora_service.AgoraService,
            "IRTCConnectionObserver": rtc_connection_observer.IRTCConnectionObserver,
            "AgoraServiceConfig": agora_base.AgoraServiceConfig,
            "RTCConnConfig": agora_base.RTCConnConfig,
            "RtcConnectionPublishConfig": agora_base.RtcConnectionPublishConfig,
            "ChannelProfileType": agora_base.ChannelProfileType,
            "ClientRoleType": agora_base.ClientRoleType,
            "AudioScenarioType": agora_base.AudioScenarioType,
            "AudioProfileType": agora_base.AudioProfileType,
            "AudioPublishType": agora_base.AudioPublishType,
        })
    else:
        agora_ns = agora_module

    class _Observer(agora_ns.IRTCConnectionObserver):
        def on_connected(self, conn, conn_info, reason):
            log.info("Agora on_connected reason=%s", reason)
            connected_event.set()

        def on_disconnected(self, conn, conn_info, reason):
            log.info("Agora on_disconnected reason=%s", reason)
            stop_event.set()

        def on_connection_failure(self, conn, info, reason):
            log.error("Agora on_connection_failure reason=%s", reason)
            stop_event.set()

    prev_sigalrm = prev_sigint = prev_sigterm = None
    if install_signals:
        def _on_alarm(signum, frame):
            stop_event.set()
            raise HardLimitExceeded("Hard test time limit reached")

        def _on_term(signum, frame):
            stop_event.set()

        prev_sigalrm = signal.signal(signal.SIGALRM, _on_alarm)
        prev_sigint = signal.signal(signal.SIGINT, _on_term)
        prev_sigterm = signal.signal(signal.SIGTERM, _on_term)
        signal.alarm(int(capped_sec) + 25)

    service = None
    connection = None
    ffmpeg_proc = None
    joined = False
    published = False
    ping_thread = None
    prod_thread = None
    stats: Dict[str, Any] = {}

    try:
        join_resp = join_channel(channel, headers, opener=opener)
        agora_token = join_resp.get("token")
        if not agora_token:
            raise RuntimeError("join_channel response missing Agora token")
        redactor.add_secret(agora_token)
        joined = True
        log.info("Joined Clubhouse channel=%s uid=%s", channel, profile["user_id"])

        def _ping_loop():
            while not stop_event.wait(30.0):
                try:
                    active_ping(channel, headers, opener=opener)
                    log.info("Sent active_ping channel=%s", channel)
                except Exception as exc:
                    log.warning("active_ping failed: %s", exc)

        ping_thread = threading.Thread(target=_ping_loop, daemon=True)
        ping_thread.start()

        service = agora_ns.AgoraService()
        init_ret = service.initialize(agora_ns.AgoraServiceConfig(
            appid=profile["agora_key"],
            log_path="/opt/agora-pcm-poc/logs/agora_live_poc.log",
            log_size=2 * 1024 * 1024,
            enable_audio_processor=1,
            enable_audio_device=0,
            enable_video=0,
            channel_profile=agora_ns.ChannelProfileType.CHANNEL_PROFILE_LIVE_BROADCASTING,
            audio_scenario=agora_ns.AudioScenarioType.AUDIO_SCENARIO_CHORUS,
            use_string_uid=0,
        ))
        if init_ret != 0:
            raise RuntimeError(f"AgoraService.initialize failed: {init_ret}")

        connection = service.create_rtc_connection(
            agora_ns.RTCConnConfig(
                auto_subscribe_audio=0,
                auto_subscribe_video=0,
                enable_audio_recording_or_playout=0,
                client_role_type=agora_ns.ClientRoleType.CLIENT_ROLE_BROADCASTER,
                channel_profile=agora_ns.ChannelProfileType.CHANNEL_PROFILE_LIVE_BROADCASTING,
            ),
            agora_ns.RtcConnectionPublishConfig(
                audio_profile=agora_ns.AudioProfileType.AUDIO_PROFILE_MUSIC_HIGH_QUALITY_STEREO,
                audio_scenario=agora_ns.AudioScenarioType.AUDIO_SCENARIO_CHORUS,
                is_publish_audio=True,
                is_publish_video=False,
                audio_publish_type=agora_ns.AudioPublishType.AUDIO_PUBLISH_TYPE_PCM,
            ),
        )
        observer = _Observer()
        connection.register_observer(observer)
        conn_ret = connection.connect(agora_token, channel, profile["user_id"])
        if conn_ret != 0:
            raise RuntimeError(f"RTCConnection.connect failed: {conn_ret}")
        if not connected_event.wait(timeout=15.0):
            raise TimeoutError("Timed out waiting for Agora on_connected")

        pub_ret = connection.publish_audio()
        if pub_ret != 0:
            raise RuntimeError(f"RTCConnection.publish_audio failed: {pub_ret}")
        published = True

        # Start FFmpeg producer + 300ms prebuffer
        frame_queue: "queue.Queue[bytearray]" = queue.Queue(maxsize=MAX_QUEUE_FRAMES)
        producer_done = threading.Event()
        decode_cmd = [
            FFMPEG_BIN, "-hide_banner", "-loglevel", "error",
            "-i", audio_path,
            "-vn", "-f", "s16le", "-acodec", "pcm_s16le",
            "-ar", str(SAMPLE_RATE), "-ac", str(CHANNELS),
            "pipe:1",
        ]
        popen_fn = ffmpeg_popen or subprocess.Popen
        ffmpeg_proc = popen_fn(
            decode_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=FRAME_BYTES * 16
        )

        def _producer():
            try:
                while not stop_event.is_set():
                    raw = read_exact(ffmpeg_proc.stdout, FRAME_BYTES)
                    if len(raw) != FRAME_BYTES:
                        break
                    frame = bytearray(raw)
                    while not stop_event.is_set():
                        try:
                            frame_queue.put(frame, timeout=0.05)
                            break
                        except queue.Full:
                            pass
            finally:
                producer_done.set()

        prod_thread = threading.Thread(target=_producer, daemon=True)
        prod_thread.start()

        prefill_deadline = time.monotonic() + 5.0
        while (
            frame_queue.qsize() < PREBUFFER_FRAMES
            and not producer_done.is_set()
            and not stop_event.is_set()
            and time.monotonic() < prefill_deadline
        ):
            time.sleep(0.002)

        if install_signals:
            signal.alarm(max(1, int(capped_sec)))
        stats = run_pcm_publish_loop(
            frame_queue=frame_queue,
            push_fn=connection.push_audio_pcm_data,
            duration_sec=capped_sec,
            stop_event=stop_event,
            producer_done=producer_done,
        )
        log.info("PCM publish complete: %s", stats)
        return stats
    finally:
        if install_signals:
            signal.alarm(0)
            if prev_sigalrm is not None:
                signal.signal(signal.SIGALRM, prev_sigalrm)
            if prev_sigint is not None:
                signal.signal(signal.SIGINT, prev_sigint)
            if prev_sigterm is not None:
                signal.signal(signal.SIGTERM, prev_sigterm)

        stop_event.set()
        if ffmpeg_proc is not None and ffmpeg_proc.poll() is None:
            ffmpeg_proc.terminate()
            try:
                ffmpeg_proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                ffmpeg_proc.kill()
                ffmpeg_proc.wait(timeout=2)
        if prod_thread is not None:
            prod_thread.join(timeout=2)
        if ping_thread is not None:
            ping_thread.join(timeout=2)
        if connection is not None:
            if published:
                try:
                    connection.unpublish_audio()
                except Exception as exc:
                    log.warning("unpublish_audio error: %s", exc)
            try:
                connection.disconnect()
            except Exception as exc:
                log.warning("disconnect error: %s", exc)
            try:
                connection.release()
            except Exception as exc:
                log.warning("connection.release error: %s", exc)
        if service is not None:
            try:
                service.release()
            except Exception as exc:
                log.warning("service.release error: %s", exc)
        if joined:
            try:
                leave_channel(channel, headers, opener=opener)
                log.info("Left Clubhouse channel=%s", channel)
            except Exception as exc:
                log.error("leave_channel failed: %s", exc)


def main() -> int:
    parser = argparse.ArgumentParser(description="Isolated Agora 2.4.12 PCM PoC")
    parser.add_argument("--channel", required=True, help="Clubhouse room channel ID")
    parser.add_argument("--audio", required=True, help="Path to local audio file")
    parser.add_argument("--duration", type=float, default=60.0, help="Max seconds (capped at 60)")
    parser.add_argument("--profile", default=DEFAULT_PROFILE_PATH, help="Read-only profile.json path")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    run_poc(
        channel=args.channel,
        audio_path=args.audio,
        duration_sec=args.duration,
        profile_path=args.profile,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
