#!/usr/bin/env python3
"""Production Native Agora Linux Server SDK 2.4.12 PCM Audio Service.

Listens on 127.0.0.1:8790 and provides:
  GET  /health
  POST /join   {"channel": "<id>"}
  POST /leave
  POST /play   {"path": "<file_or_url>"}
  POST /resume
  POST /pause
  POST /stop
  POST /volume {"volume": 0..100}
  POST /mute   {"muted": true|false}
"""
import array
import warnings
with warnings.catch_warnings():
    warnings.simplefilter('ignore', DeprecationWarning)
    import audioop
import json
import math
import logging
import os
import queue
import signal
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, Optional

import urllib.request
from poc_publish import (
    CLUBHOUSE_API_BASE,
    DEFAULT_PROFILE_PATH,
    FFMPEG_BIN,
    FRAME_BYTES,
    FRAME_MS,
    MAX_QUEUE_FRAMES,
    PREBUFFER_FRAMES,
    SAMPLE_RATE,
    CHANNELS,
    SILENCE_FRAME,
    RedactingFilter,
    active_ping,
    build_ch_headers,
    join_channel,
    leave_channel,
    load_profile_readonly,
    read_exact,
)

from agora.rtc import agora_base, agora_service, rtc_connection_observer
import urllib.parse
from pubnub_ping_observer import PubNubPingObserver
from radio_vibe_stage import RadioVibeStagePromoter
from followers_service import FollowersService

# Controlled 20 ms PCM batching experiment (3840 bytes per 48 kHz stereo s16le frame)
FRAME_MS = 20
FRAME_BYTES = (SAMPLE_RATE // 1000) * CHANNELS * 2 * FRAME_MS
PREBUFFER_FRAMES = 30
MAX_QUEUE_FRAMES = 100        # ~2 s decoded buffer (absorbs start/seek bursts and scheduler stalls)
SILENCE_FRAME = bytes(FRAME_BYTES)
LEAD_FRAMES = 6             # 120 ms target lead inside Agora C++ LocalAudioTrack buffer
MAX_BURST_FRAMES = 6        # max 120 ms pushed in a single wakeup
REANCHOR_DEFICIT_FRAMES = 6   # re-anchor if lag exceeds 120 ms (strict 6-frame max burst)
CATCHUP_MAX_FRAMES = 20       # bounded catch-up burst (400 ms) before a re-anchor is considered
NICE_PREFIX = ["/usr/bin/nice", "-n", "10"] if os.path.exists("/usr/bin/nice") else []

BIND_HOST = os.environ.get("AGORA_AUDIO_BIND", "127.0.0.1")
BIND_PORT = int(os.environ.get("AGORA_AUDIO_PORT", "8790"))
PROFILE_PATH = os.environ.get("AGORA_PROFILE_PATH", DEFAULT_PROFILE_PATH)
LOG_PATH = "/opt/agora-pcm-poc/logs/agora_audio_service.log"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=[
        logging.FileHandler(LOG_PATH, encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ],
)
log = logging.getLogger("agora_audio_service")
redactor = RedactingFilter()
log.addFilter(redactor)


def scale_pcm_s16le(frame: bytearray, volume: int) -> bytearray:
    if volume >= 100:
        return frame
    if volume <= 0:
        return bytearray(SILENCE_FRAME)
    return bytearray(audioop.mul(frame, 2, volume / 100.0))


def read_exact_bytearray(stream, n: int) -> Optional[bytearray]:
    buf = bytearray(n)
    mv = memoryview(buf)
    got = 0
    while got < n:
        r = stream.readinto(mv[got:])
        if not r:
            return None
        got += r
    return buf


def probe_duration_ms(path: str) -> int:
    try:
        out = subprocess.check_output(
            [
                "/usr/bin/ffprobe", "-v", "error",
                "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1",
                path,
            ],
            stderr=subprocess.DEVNULL,
            timeout=5,
        ).decode("utf-8", errors="replace").strip()
        return max(0, int(float(out) * 1000.0))
    except Exception:
        return 0


class AgoraAudioEngine:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._service = None
        self._connection = None
        self._observer = None
        self._connected_event = threading.Event()
        self._ping_stop = threading.Event()
        self._ping_thread: Optional[threading.Thread] = None

        self._channel: Optional[str] = None
        self._headers: Optional[Dict[str, str]] = None
        self._connected = False
        self._muted = False
        self._volume = 100
        self._last_error: Optional[str] = None
        self._seen_ping_channels: set = set()
        self._stage_promoter: Optional[RadioVibeStagePromoter] = None
        self._last_feed_check: float = 0.0

        # Playback state
        self._play_stop = threading.Event()
        self._play_thread: Optional[threading.Thread] = None
        self._prod_thread: Optional[threading.Thread] = None
        self._ffmpeg_proc: Optional[subprocess.Popen] = None
        self._playing = False
        self._paused = False
        self._current_path: Optional[str] = None
        self._length_ms = 0
        self._position_ms = 0
        self._frames_pushed = 0
        self._underruns = 0
        self._late_frames = 0
        self._reanchors = 0
        self._queue_depth = 0
        self._max_deficit_ms = 0
        self._rtc_stats: Dict[str, Any] = {}
        self._pts_ms = 0
        self._overshoot_buckets = [0] * 7
        self._overshoot_max_ms = 0.0

    _OVERSHOOT_EDGES_MS = (2.0, 5.0, 10.0, 20.0, 50.0, 120.0)

    def _record_overshoot(self, ms: float) -> None:
        i = 0
        for edge in self._OVERSHOOT_EDGES_MS:
            if ms < edge:
                break
            i += 1
        self._overshoot_buckets[i] += 1
        if ms > self._overshoot_max_ms:
            self._overshoot_max_ms = ms

    def status(self) -> Dict[str, Any]:
        with self._lock:
            pos_ratio = (self._position_ms / self._length_ms) if self._length_ms > 0 else 0.0
            return {
                "status": "ok",
                "engine": "AgoraNativePCM-2.4.12",
                "connected": self._connected,
                "channel": self._channel,
                "playing": self._playing and not self._paused,
                "paused": self._paused,
                "muted": self._muted,
            "on_stage": bool(self._stage_promoter and self._stage_promoter.confirmed_speaker),
            "stage_entry": self._stage_promoter.snapshot() if self._stage_promoter else None,
                "volume": self._volume,
                "track": self._current_path,
                "length_ms": self._length_ms,
                "position_ms": self._position_ms,
                "position": min(1.0, max(0.0, pos_ratio)),
                "frames_pushed": self._frames_pushed,
                "underruns": self._underruns,
            "late_frames": self._late_frames,
            "reanchors": self._reanchors,
            "queue_depth": self._queue_depth,
            "target_lead_ms": LEAD_FRAMES * FRAME_MS,
            "max_deficit_ms": self._max_deficit_ms,
            "wake_overshoot": {"edges_ms": [2, 5, 10, 20, 50, 120], "buckets": list(self._overshoot_buckets), "max_ms": round(self._overshoot_max_ms, 1)},
            "rtc_stats": dict(self._rtc_stats),
                "last_error": self._last_error,
            }

    def join(self, channel: str) -> Dict[str, Any]:
        with self._lock:
            if self._connected and self._channel == channel:
                return self.status()
            if self._connected or self._channel:
                self.leave()

            profile = load_profile_readonly(PROFILE_PATH)
            redactor.add_secret(profile["auth_token"])
            headers = build_ch_headers(profile["auth_token"], profile["user_id"], profile["device_id"])

            join_resp = join_channel(channel, headers)
            agora_token = join_resp.get("token")
            if not agora_token:
                self._last_error = "join_channel missing Agora token"
                raise RuntimeError(self._last_error)
            redactor.add_secret(agora_token)

            self._channel = channel
            self._headers = headers
            self._connected_event.clear()
            self._ping_stop.clear()

            engine_self = self

            class _Obs(rtc_connection_observer.IRTCConnectionObserver):
                def on_connected(self, conn, conn_info, reason):
                    log.info("Agora on_connected channel=%s reason=%s", channel, reason)
                    engine_self._connected = True
                    engine_self._connected_event.set()

                def on_disconnected(self, conn, conn_info, reason):
                    log.info("Agora on_disconnected channel=%s reason=%s", channel, reason)
                    engine_self._connected = False

                def on_connection_failure(self, conn, info, reason):
                    log.error("Agora on_connection_failure channel=%s reason=%s", channel, reason)
                    engine_self._connected = False
                    engine_self._last_error = f"connection_failure:{reason}"

                def on_transport_stats(self, conn, stats):
                    try:
                        engine_self._rtc_stats.update({
                            "duration_s": getattr(stats, "duration", None),
                            "tx_audio_bytes": getattr(stats, "tx_audio_bytes", None),
                            "rx_audio_bytes": getattr(stats, "rx_audio_bytes", None),
                            "tx_audio_kbps": getattr(stats, "tx_audio_k_bit_rate", None),
                            "rx_audio_kbps": getattr(stats, "rx_audio_k_bit_rate", None),
                            "tx_kbps": getattr(stats, "tx_k_bit_rate", None),
                            "rx_kbps": getattr(stats, "rx_k_bit_rate", None),
                            "lastmile_delay_ms": getattr(stats, "lastmile_delay", None),
                            "gateway_rtt_ms": getattr(stats, "gateway_rtt", None),
                            "tx_packet_loss_pct": getattr(stats, "tx_packet_loss_rate", None),
                            "rx_packet_loss_pct": getattr(stats, "rx_packet_loss_rate", None),
                            "user_count": getattr(stats, "user_count", None),
                            "cpu_app_usage": getattr(stats, "cpu_app_usage", None),
                            "cpu_total_usage": getattr(stats, "cpu_total_usage", None),
                            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                        })
                    except Exception:
                        pass

                def on_user_network_quality(self, conn, uid, tx_quality, rx_quality):
                    try:
                        if uid in (0, "", None, str(profile.get("user_id", ""))):
                            engine_self._rtc_stats["local_tx_quality"] = tx_quality
                            engine_self._rtc_stats["local_rx_quality"] = rx_quality
                    except Exception:
                        pass

                def on_lastmile_quality(self, conn, quality):
                    try:
                        engine_self._rtc_stats["lastmile_quality"] = quality
                    except Exception:
                        pass

            self._service = agora_service.AgoraService()
            init_ret = self._service.initialize(agora_base.AgoraServiceConfig(
                appid=profile["agora_key"],
                log_path="/opt/agora-pcm-poc/logs/agora_sdk_prod.log",
                log_size=2 * 1024 * 1024,
                enable_audio_processor=1,
                enable_audio_device=0,
                enable_video=0,
                channel_profile=agora_base.ChannelProfileType.CHANNEL_PROFILE_LIVE_BROADCASTING,
                audio_scenario=agora_base.AudioScenarioType.AUDIO_SCENARIO_GAME_STREAMING,
                use_string_uid=0,
            ))
            if init_ret != 0:
                self._last_error = f"AgoraService.initialize={init_ret}"
                self.leave()
                raise RuntimeError(self._last_error)

            self._connection = self._service.create_rtc_connection(
                agora_base.RTCConnConfig(
                    auto_subscribe_audio=0,
                    auto_subscribe_video=0,
                    enable_audio_recording_or_playout=0,
                    client_role_type=agora_base.ClientRoleType.CLIENT_ROLE_BROADCASTER,
                    channel_profile=agora_base.ChannelProfileType.CHANNEL_PROFILE_LIVE_BROADCASTING,
                ),
                agora_base.RtcConnectionPublishConfig(
                    audio_profile=agora_base.AudioProfileType.AUDIO_PROFILE_MUSIC_HIGH_QUALITY_STEREO,
                    audio_scenario=agora_base.AudioScenarioType.AUDIO_SCENARIO_GAME_STREAMING,
                    is_publish_audio=True,
                    is_publish_video=False,
                    audio_publish_type=agora_base.AudioPublishType.AUDIO_PUBLISH_TYPE_PCM,
                ),
            )
            self._observer = _Obs()
            self._connection.register_observer(self._observer)
            conn_ret = self._connection.connect(agora_token, channel, profile["user_id"])
            if conn_ret == 0:
                try:
                    def _renew_tok(new_tok: str) -> None:
                        redactor.add_secret(new_tok)
                        if self._connection is not None and hasattr(self._connection, "renew_token"):
                            self._connection.renew_token(new_tok)
                    if self._stage_promoter is None or self._stage_promoter.self_user_id != int(profile["user_id"]):
                        self._stage_promoter = RadioVibeStagePromoter(int(profile["user_id"]), renew_token_fn=_renew_tok)
                    room_pn_tok = join_resp.get("pubnub_token")
                    if room_pn_tok:
                        redactor.add_secret(str(room_pn_tok))
                    PING_OBSERVER.set_active_room_channel(channel, room_token=room_pn_tok)
                    PING_OBSERVER.set_stage_invite_callback(lambda ev: self._stage_promoter.try_enter_stage(ev["channel"], headers) if ev.get("event") == "invite_speaker" else self._stage_promoter.reset_for_channel(None))
                    self._stage_promoter.try_enter_stage(channel, headers)
                except Exception as stage_exc:
                    log.warning("stage promotion hook error: %s", stage_exc)
            if conn_ret != 0:
                self._last_error = f"RTCConnection.connect={conn_ret}"
                self.leave()
                raise RuntimeError(self._last_error)

            if not self._connected_event.wait(timeout=15.0):
                self._last_error = "Agora on_connected timeout"
                self.leave()
                raise TimeoutError(self._last_error)

            if not self._muted:
                pub_ret = self._connection.publish_audio()
                if pub_ret != 0:
                    self._last_error = f"publish_audio={pub_ret}"
                    self.leave()
                    raise RuntimeError(self._last_error)

            def _ping_loop():
                while not self._ping_stop.wait(30.0):
                    try:
                        active_ping(channel, headers)
                        log.info("active_ping ok channel=%s", channel)
                    except Exception as exc:
                        log.warning("active_ping error: %s", exc)

            self._ping_thread = threading.Thread(target=_ping_loop, daemon=True)
            self._ping_thread.start()
            self._last_error = None
            log.info("Joined & publishing ready channel=%s uid=%s", channel, profile["user_id"])
            return self.status()

    def leave(self) -> Dict[str, Any]:
        with self._lock:
            self.stop_playback()
            self._ping_stop.set()
            if self._ping_thread is not None:
                self._ping_thread.join(timeout=2)
                self._ping_thread = None

            if self._connection is not None:
                try:
                    self._connection.unpublish_audio()
                except Exception:
                    pass
                try:
                    self._connection.disconnect()
                except Exception:
                    pass
                try:
                    self._connection.release()
                except Exception:
                    pass
                self._connection = None
            self._observer = None

            if self._service is not None:
                try:
                    self._service.release()
                except Exception:
                    pass
                self._service = None

            if self._channel and self._headers:
                try:
                    leave_channel(self._channel, self._headers)
                    log.info("Left Clubhouse channel=%s", self._channel)
                except Exception as exc:
                    log.warning("leave_channel error: %s", exc)

            self._connected = False
            self._rtc_stats = {}
            self._channel = None
            if self._stage_promoter is not None:
                self._stage_promoter.reset_for_channel(None)
            PING_OBSERVER.set_active_room_channel(None)
            self._headers = None
            return self.status()

    def _clear_agora_buffer(self) -> None:
        conn = self._connection
        track = getattr(conn, "_audio_track", None) if conn is not None else None
        if track is not None and hasattr(track, "clear_sender_buffer"):
            try:
                track.clear_sender_buffer()
            except Exception:
                pass

    def stop_playback(self) -> Dict[str, Any]:
        with self._lock:
            self._play_stop.set()
            proc = self._ffmpeg_proc
            if proc is not None and proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=0.15)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    try:
                        proc.wait(timeout=0.5)
                    except Exception:
                        pass
            self._ffmpeg_proc = None
            if self._prod_thread is not None and self._prod_thread is not threading.current_thread():
                self._prod_thread.join(timeout=0.5)
            if self._play_thread is not None and self._play_thread is not threading.current_thread():
                self._play_thread.join(timeout=0.5)
            if proc is not None:
                for pipe in (proc.stdout, proc.stderr):
                    if pipe is not None:
                        try:
                            pipe.close()
                        except Exception:
                            pass
            self._prod_thread = None
            self._play_thread = None
            self._clear_agora_buffer()
            self._playing = False
            self._paused = False
            self._position_ms = 0
            return self.status()

    def play(self, path: str, start_ms: int = 0) -> Dict[str, Any]:
        with self._lock:
            same_track = (path == self._current_path and self._length_ms > 0)
            cached_len = self._length_ms if same_track else 0
            self.stop_playback()
            self._current_path = path
            self._length_ms = cached_len if same_track else probe_duration_ms(path)
            start_ms = max(0, int(start_ms))
            if self._length_ms > 0:
                start_ms = min(start_ms, max(0, self._length_ms - FRAME_MS))
            self._position_ms = start_ms
            self._paused = False
            self._playing = True
            self._play_stop.clear()

            frame_queue: "queue.Queue[bytearray]" = queue.Queue(maxsize=MAX_QUEUE_FRAMES)
            producer_done = threading.Event()
            decode_cmd = [
                *NICE_PREFIX, FFMPEG_BIN, "-nostdin", "-hide_banner", "-loglevel", "error", "-threads", "1",
            ]
            if start_ms > 0:
                decode_cmd.extend(["-ss", f"{start_ms / 1000.0:.3f}"])
            decode_cmd.extend([
                "-i", path,
                "-vn", "-f", "s16le", "-acodec", "pcm_s16le",
                "-ar", str(SAMPLE_RATE), "-ac", str(CHANNELS),
                "pipe:1",
            ])
            proc = subprocess.Popen(
                decode_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=FRAME_BYTES * 64
            )
            self._ffmpeg_proc = proc

            def _producer():
                BATCH = 8
                CHUNK = FRAME_BYTES * BATCH
                buf = bytearray(CHUNK)
                mv = memoryview(buf)
                try:
                    while not self._play_stop.is_set():
                        got = 0
                        while got < CHUNK:
                            try:
                                r = proc.stdout.readinto(mv[got:])
                            except (OSError, ValueError):
                                r = 0
                            if not r:
                                break
                            got += r
                        full_frames = got // FRAME_BYTES
                        if full_frames == 0:
                            break
                        for idx in range(full_frames):
                            frame = bytearray(mv[idx * FRAME_BYTES:(idx + 1) * FRAME_BYTES])
                            while not self._play_stop.is_set():
                                try:
                                    frame_queue.put(frame, timeout=0.05)
                                    break
                                except queue.Full:
                                    pass
                        if got < CHUNK:
                            break
                finally:
                    producer_done.set()

            def _consumer():
                prefill_deadline = time.monotonic() + 5.0
                while (
                    frame_queue.qsize() < PREBUFFER_FRAMES
                    and not producer_done.is_set()
                    and not self._play_stop.is_set()
                    and time.monotonic() < prefill_deadline
                ):
                    time.sleep(0.002)

                segment_start = time.monotonic()
                pushed_in_segment = 0
                while not self._play_stop.is_set():
                    if self._paused:
                        time.sleep(0.02)
                        segment_start = time.monotonic()
                        pushed_in_segment = 0
                        continue

                    conn = self._connection
                    if conn is None or not self._connected or self._muted:
                        # Not actively transmitting: advance playback timeline without crediting Agora lead
                        self._queue_depth = frame_queue.qsize()
                        try:
                            _ = frame_queue.get_nowait()
                        except queue.Empty:
                            if producer_done.is_set():
                                break
                            self._underruns += 1
                        self._position_ms += FRAME_MS
                        segment_start = time.monotonic()
                        pushed_in_segment = 0
                        time.sleep(FRAME_MS / 1000.0)
                        continue

                    now = time.monotonic()
                    elapsed_ms = (now - segment_start) * 1000.0
                    target_frames = int(elapsed_ms // FRAME_MS) + LEAD_FRAMES
                    deficit = target_frames - pushed_in_segment
                    if deficit <= 0:
                        next_due = segment_start + ((pushed_in_segment - LEAD_FRAMES + 1) * FRAME_MS) / 1000.0
                        sleep_s = next_due - now
                        if sleep_s > 0:
                            _wake_at = time.monotonic() + sleep_s
                            time.sleep(sleep_s)
                            self._record_overshoot((time.monotonic() - _wake_at) * 1000.0)
                        continue

                    deficit_ms = deficit * FRAME_MS
                    if deficit_ms > self._max_deficit_ms:
                        self._max_deficit_ms = deficit_ms
                    if deficit > 1 and pushed_in_segment >= LEAD_FRAMES:
                        self._late_frames += 1

                    to_push = min(deficit, CATCHUP_MAX_FRAMES)
                    reanchor_needed = deficit > CATCHUP_MAX_FRAMES
                    burst_succeeded = 0

                    self._queue_depth = frame_queue.qsize()
                    for _ in range(to_push):
                        if self._play_stop.is_set() or self._paused or self._muted or not self._connected:
                            break
                        try:
                            frame = frame_queue.get_nowait()
                        except queue.Empty:
                            if producer_done.is_set():
                                self._play_stop.set()
                                break
                            self._underruns += 1
                            frame = bytearray(SILENCE_FRAME)

                        out_frame = scale_pcm_s16le(frame, self._volume)
                        ret = conn.push_audio_pcm_data(out_frame, SAMPLE_RATE, CHANNELS, self._pts_ms)
                        self._position_ms += FRAME_MS
                        if ret == 0:
                            self._frames_pushed += 1
                            self._pts_ms += FRAME_MS
                            pushed_in_segment += 1
                            burst_succeeded += 1

                    if reanchor_needed:
                        segment_start = time.monotonic()
                        pushed_in_segment = min(burst_succeeded, LEAD_FRAMES)
                        self._reanchors += 1
                    elif burst_succeeded == 0:
                        # Avoid busy-spinning on persistent push failures
                        time.sleep(FRAME_MS / 1000.0)

                self._playing = False
                log.info("Playback finished track=%s frames_pushed=%d", path, self._frames_pushed)

            self._prod_thread = threading.Thread(target=_producer, daemon=True)
            self._play_thread = threading.Thread(target=_consumer, daemon=True)
            self._prod_thread.start()
            self._play_thread.start()
            log.info("Started playback track=%s length_ms=%d", path, self._length_ms)
            return self.status()

    def pause(self) -> Dict[str, Any]:
        with self._lock:
            if self._playing:
                self._paused = True
                self._clear_agora_buffer()
            return self.status()

    def resume(self) -> Dict[str, Any]:
        with self._lock:
            if self._playing:
                self._paused = False
            elif self._current_path:
                return self.play(self._current_path)
            return self.status()

    def set_volume(self, vol: int) -> Dict[str, Any]:
        with self._lock:
            self._volume = max(0, min(100, int(vol)))
            return self.status()


    def seek(self, position: Optional[float] = None, position_ms: Optional[int] = None) -> Dict[str, Any]:
        with self._lock:
            if not self._current_path:
                raise ValueError("No active track to seek.")
            if position_ms is not None:
                if isinstance(position_ms, bool) or not isinstance(position_ms, (int, float)) or not math.isfinite(position_ms):
                    raise ValueError("Invalid position_ms")
                target_ms = max(0, int(position_ms))
            elif position is not None:
                if isinstance(position, bool) or not isinstance(position, (int, float)) or not math.isfinite(position):
                    raise ValueError("Invalid position")
                frac = max(0.0, min(1.0, float(position)))
                target_ms = int(round(frac * self._length_ms)) if self._length_ms > 0 else 0
            else:
                raise ValueError("position or position_ms is required")
            was_paused = self._paused
            res = self.play(self._current_path, start_ms=target_ms)
            if was_paused:
                self._paused = True
                self._clear_agora_buffer()
                res = self.status()
            return res


    def check_feed_for_allowed(self, allowed_names: list) -> Dict[str, Any]:
        """Poll Clubhouse POST /api/get_feed_v3 for active rooms with allowlisted speakers."""
        now = time.monotonic()
        # Rate-limit external Clubhouse feed calls to at most once every 3s
        if now - self._last_feed_check < 3.0:
            return {"matched": False, "throttled": True, "connected": self._connected, "channel": self._channel}
        self._last_feed_check = now

        allowed_lower = {str(n).strip().lower() for n in allowed_names if str(n).strip()}
        if not allowed_lower:
            return {"matched": False, "connected": self._connected, "channel": self._channel}

        profile = load_profile_readonly(PROFILE_PATH)
        redactor.add_secret(profile["auth_token"])
        headers = build_ch_headers(profile["auth_token"], profile["user_id"], profile["device_id"])
        req = urllib.request.Request(f"{CLUBHOUSE_API_BASE}/get_feed_v3", data=b"{}", headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))

        items = data.get("items") or []
        for it in items:
            ch = it.get("channel") or {}
            ch_id = ch.get("channel")
            if not ch_id or ch_id == self._channel or ch_id in self._seen_ping_channels:
                continue
            users = ch.get("users") or []
            for u in users:
                uname = str(u.get("name") or "").strip().lower()
                if uname in allowed_lower:
                    self._seen_ping_channels.add(ch_id)
                    log.info("Native Ping matched allowlisted user=%s in channel=%s; joining...", u.get("name"), ch_id)
                    return {"matched": True, "channel": ch_id, "sender": u.get("name"), "topic": ch.get("topic")}
        return {"matched": False, "feed_items": len(items), "connected": self._connected, "channel": self._channel}

    def set_mute(self, muted: bool) -> Dict[str, Any]:
        with self._lock:
            self._muted = bool(muted)
            if self._connection is not None and self._connected:
                if self._muted:
                    self._connection.unpublish_audio()
                else:
                    self._connection.publish_audio()
            return self.status()


ENGINE = AgoraAudioEngine()
PING_OBSERVER = PubNubPingObserver(profile_path=PROFILE_PATH)
FOLLOWERS = FollowersService(profile_path=PROFILE_PATH)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _send(self, code: int, obj: Dict[str, Any]) -> None:
        raw = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _read_json(self) -> Dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length <= 0:
            return {}
        return json.loads(self.rfile.read(length).decode("utf-8", errors="replace"))

    def do_GET(self):
        if self.path == "/health" or self.path == "/status":
            st = ENGINE.status()
            st["pubnub_ping"] = PING_OBSERVER.status()
            self._send(200, st)
        elif self.path == "/ping-events":
            self._send(200, {"observer": PING_OBSERVER.status(), "events": PING_OBSERVER.drain_events()})
        elif self.path.startswith("/follow-requests"):
            try:
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                cursor = (qs.get("cursor") or [None])[0]
                self._send(200, FOLLOWERS.list_incoming_requests(cursor=cursor))
            except Exception as exc:
                self._send(500, {"error": str(exc)})
        elif self.path.startswith("/followers"):
            try:
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                page = int((qs.get("page") or ["1"])[0])
                page_size = int((qs.get("page_size") or ["20"])[0])
                self._send(200, FOLLOWERS.list_followers(page=page, page_size=page_size))
            except Exception as exc:
                self._send(500, {"error": str(exc)})
        else:
            self._send(404, {"error": "not_found"})

    def do_POST(self):
        try:
            body = self._read_json()
            if self.path == "/join":
                self._send(200, ENGINE.join(str(body["channel"])))
            elif self.path == "/leave":
                self._send(200, ENGINE.leave())
            elif self.path == "/play":
                self._send(200, ENGINE.play(str(body["path"])))
            elif self.path == "/pause":
                self._send(200, ENGINE.pause())
            elif self.path == "/resume":
                self._send(200, ENGINE.resume())
            elif self.path == "/stop":
                self._send(200, ENGINE.stop_playback())
            elif self.path == "/seek":
                pos = body.get("position")
                pos_ms = body.get("position_ms")
                try:
                    self._send(200, ENGINE.seek(position=pos, position_ms=pos_ms))
                except ValueError as ve:
                    self._send(400, {"error": str(ve)})
            elif self.path == "/volume":
                self._send(200, ENGINE.set_volume(int(body.get("volume", 100))))
            elif self.path == "/mute":
                self._send(200, ENGINE.set_mute(bool(body.get("muted", False))))
            elif self.path == "/ping-check":
                self._send(200, ENGINE.check_feed_for_allowed(body.get("allowed") or []))
            elif self.path == "/follow":
                self._send(200, FOLLOWERS.follow_user(int(body["user_id"])))
            elif self.path == "/accept-follow":
                self._send(200, FOLLOWERS.accept_follow_request(int(body["user_id"])))
            else:
                self._send(404, {"error": "not_found"})
        except Exception as exc:
            log.error("HTTP %s failed: %s", self.path, exc)
            self._send(500, {"error": str(exc)})


def main() -> int:
    server = ThreadingHTTPServer((BIND_HOST, BIND_PORT), Handler)
    shutting_down = threading.Event()

    def _on_signal(signum, frame):
        if not shutting_down.is_set():
            shutting_down.set()
            log.info("Received signal %s; shutting down gracefully...", signum)
            threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    PING_OBSERVER.start()
    log.info("AgoraAudioService listening on http://%s:%d", BIND_HOST, BIND_PORT)
    try:
        server.serve_forever()
    finally:
        PING_OBSERVER.stop()
        ENGINE.leave()
        server.server_close()
        log.info("AgoraAudioService stopped cleanly.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
