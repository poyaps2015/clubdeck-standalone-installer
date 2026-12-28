#!/usr/bin/env python3
"""Decoupled real-time Clubhouse PubNub + Activity API Ping Observer.

- Subscribes to verified PAM v3 channel: persistent.user.<user_id>
- On action == "update_badge", fetches GET /api/get_activities
- Classifies verified room invitations:
    logging_context.entity == "channel"
    logging_context.type == 11
    details[].action.action_type == 20
    details[].action.target == "clubhouse://house/<channel_id>"
- Enforces startup history seeding, activity_id deduplication, and 120s freshness window
- NEVER touches Agora playback or initiates room joins directly
"""
import collections
import datetime
import json
import logging
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Deque, Dict, List, Optional, Set, Tuple

from poc_publish import DEFAULT_PROFILE_PATH, RedactingFilter

CHANNEL_ID_RE = re.compile(r"^[A-Za-z0-9_-]{6,20}$")
FRESHNESS_MAX_SEC = 120.0
TOKEN_REFRESH_SEC = 12 * 3600.0  # proactive refresh every 12h (TTL is 7 days)

log = logging.getLogger("pubnub_ping_observer")



def classify_stage_invite_pubnub_event(
    msg: Dict[str, Any],
    active_channel: Optional[str],
    self_user_id: int,
) -> Optional[Dict[str, Any]]:
    """Classify an incoming PubNub event on channel_user.<channel>.<user_id>."""
    if not isinstance(msg, dict) or not active_channel:
        return None
    action = str(msg.get("action") or "").strip().lower()
    ev_channel = str(msg.get("channel") or active_channel).strip()
    if ev_channel != active_channel.strip():
        return None
    target_uid = msg.get("user_id")
    if target_uid is not None and int(target_uid) != int(self_user_id):
        return None
    if action == "invite_speaker":
        return {
            "event": "invite_speaker",
            "channel": ev_channel,
            "from_user_id": msg.get("from_user_id"),
            "from_name": msg.get("from_name"),
        }
    if action in ("uninvite_speaker", "remove_from_channel", "end_channel"):
        return {
            "event": action,
            "channel": ev_channel,
        }
    return None


def extract_channel_from_deeplink(target: Optional[str]) -> Optional[str]:
    """Extract and validate channel ID from verified clubhouse://room/<id> or clubhouse://house/<id>."""
    if not target or not isinstance(target, str):
        return None
    u = urllib.parse.urlparse(target.strip())
    if u.scheme != "clubhouse" or u.netloc not in ("room", "house"):
        return None
    segs = [s for s in u.path.split("/") if s]
    if len(segs) != 1:
        return None
    ch = segs[0]
    if not CHANNEL_ID_RE.fullmatch(ch):
        return None
    return ch


def parse_iso_utc(ts: Optional[str]) -> Optional[datetime.datetime]:
    if not ts or not isinstance(ts, str):
        return None
    try:
        s = ts.strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.astimezone(datetime.timezone.utc)
    except Exception:
        return None


def classify_activity_item(
    item: Dict[str, Any],
    seen_ids: Set[str],
    now_utc: Optional[datetime.datetime] = None,
    max_age_sec: float = FRESHNESS_MAX_SEC,
) -> Optional[Dict[str, Any]]:
    """Classify one ActivityItem. Returns event dict if it is a fresh, unseen room invite."""
    if not isinstance(item, dict):
        return None
    act_id = str(item.get("activity_id") or "").strip()
    if not act_id or act_id in seen_ids:
        return None
    seen_ids.add(act_id)

    # Freshness gate (120s)
    dt = parse_iso_utc(item.get("timestamp"))
    if dt is None:
        return None
    now = now_utc or datetime.datetime.now(datetime.timezone.utc)
    age_s = (now - dt).total_seconds()
    if age_s > max_age_sec or age_s < -60.0:
        return None

    # Verified room-invite classification
    lc = item.get("logging_context") or {}
    if lc.get("entity") != "channel" or lc.get("type") != 11:
        return None

    channel_id = None
    for det in (item.get("details") or []):
        if not isinstance(det, dict):
            continue
        candidates = [
            det.get("action") or {},
            (det.get("avatar") or {}).get("action") or {},
        ]
        for act in candidates:
            if not isinstance(act, dict):
                continue
            if act.get("action_type") in (7, 20):
                ch = extract_channel_from_deeplink(act.get("target"))
                if ch:
                    channel_id = ch
                    break
        if channel_id:
            break

    if not channel_id:
        return None

    return {
        "activity_id": act_id,
        "channel": channel_id,
        "title": str(item.get("title") or ""),
        "timestamp": str(item.get("timestamp") or ""),
    }


class PubNubPingObserver:
    def __init__(
        self,
        profile_path: str = DEFAULT_PROFILE_PATH,
        opener: Optional[Callable[..., Any]] = None,
    ) -> None:
        self._profile_path = profile_path
        self._opener = opener or urllib.request.urlopen
        self._redactor = RedactingFilter()
        log.addFilter(self._redactor)

        self._lock = threading.Lock()
        self._seen_ids: Set[str] = set()
        self._events: Deque[Dict[str, Any]] = collections.deque(maxlen=100)
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

        self._connected = False
        self._last_error: Optional[str] = None
        self._badge_count = 0
        self._invites_detected = 0
        self._last_received_event: Optional[Dict[str, Any]] = None
        self._last_classified_invite: Optional[Dict[str, Any]] = None
        self._last_consumed_event: Optional[Dict[str, Any]] = None
        self._last_failure_stage: Optional[str] = None

    def _load_auth(self) -> Tuple[str, str, str, Dict[str, str]]:
        with open(self._profile_path, "r", encoding="utf-8") as f:
            p = json.load(f)
        auth = str(p["tokens"]["auth"])
        uid = str(p["user"]["user_id"])
        sub_key = str(p.get("pubnubSubKey") or "sub-c-a4abea84-9ca3-11ea-8e71-f2b83ac9263d")
        api_root = (p.get("apiRoot") or "https://www.clubhouseapi.com/api").rstrip("/")
        self._redactor.add_secret(auth)
        headers = {
            "Authorization": f"Token {auth}",
            "Content-Type": "application/json; charset=utf-8",
            "Accept": "application/json",
            "CH-Languages": p.get("languages") or "en-US",
            "CH-Locale": p.get("locale") or "en_US",
            "CH-AppBuild": str(p.get("appBuild") or "3375"),
            "CH-AppVersion": str(p.get("appVersion") or "24.01.02"),
            "CH-UserID": uid,
            "CH-DeviceId": str(p["deviceId"]),
            "User-Agent": p.get("userAgent") or "clubhouse/3375 (iPhone; iOS 16.0; Scale/2.00)",
        }
        return api_root, uid, sub_key, headers

    def _fetch_pubnub_token(self, api_root: str, headers: Dict[str, str]) -> Tuple[str, str]:
        body = json.dumps({
            "return_blocked_ids": False,
            "timezone_identifier": "UTC",
            "return_following_ids": False,
        }).encode("utf-8")
        req = urllib.request.Request(f"{api_root}/me", data=body, headers=headers, method="POST")
        with self._opener(req, timeout=10) as resp:
            me = json.loads(resp.read().decode("utf-8", errors="replace"))
        tok = str(me.get("pubnub_token") or "")
        origin = str(me.get("pubnub_origin") or "clubhouse.pubnubapi.com")
        if not tok:
            raise RuntimeError("POST /api/me returned no pubnub_token")
        self._redactor.add_secret(tok)
        if not origin.startswith("http"):
            origin = "https://" + origin
        return tok, origin.rstrip("/")

    def _fetch_activities(self, api_root: str, headers: Dict[str, str], page_size: int = 10) -> List[Dict[str, Any]]:
        req = urllib.request.Request(
            f"{api_root}/get_activities?page_size={page_size}&page=1",
            headers=headers,
            method="GET",
        )
        with self._opener(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        return data.get("activities") or []

    def _seed_history(self, api_root: str, headers: Dict[str, str]) -> None:
        items = self._fetch_activities(api_root, headers, page_size=20)
        with self._lock:
            for it in items:
                aid = str(it.get("activity_id") or "").strip()
                if aid:
                    self._seen_ids.add(aid)
        log.info("Seeded %d historical activity IDs", len(items))

    def _poll_activities_on_badge(self, api_root: str, headers: Dict[str, str]) -> None:
        items = self._fetch_activities(api_root, headers, page_size=10)
        now_utc = datetime.datetime.now(datetime.timezone.utc)
        with self._lock:
            for it in items:
                ev = classify_activity_item(it, self._seen_ids, now_utc=now_utc)
                if ev is not None:
                    self._events.append(ev)
                    self._invites_detected += 1
                    self._last_classified_invite = {
                        "activity_id": ev["activity_id"],
                        "channel": ev["channel"],
                        "timestamp": ev["timestamp"],
                    }
                    log.info("Classified fresh room invite activity_id=%s channel=%s", ev["activity_id"], ev["channel"])

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run_loop, name="pubnub-ping-observer", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=3)
            self._thread = None
        self._connected = False

    def drain_events(self) -> List[Dict[str, Any]]:
        with self._lock:
            out = list(self._events)
            if out:
                last = out[-1]
                self._last_consumed_event = {
                    "activity_id": last.get("activity_id"),
                    "channel": last.get("channel"),
                    "drained_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                }
            self._events.clear()
            return out

    def set_active_room_channel(self, channel: Optional[str], room_token: Optional[str] = None) -> None:
        ch = channel.strip() if channel and str(channel).strip() else None
        self._active_room_channel = ch
        self._room_pubnub_token = str(room_token).strip() if (ch and room_token and str(room_token).strip()) else None
        self._room_connected = False
        self._room_last_error = None
        self._room_last_event_at = None
        self._room_channel_disabled_on_403 = False

    def personal_subscribe_target(self, uid: str, user_token: str) -> Tuple[str, str]:
        return f"persistent.user.{uid}", user_token

    def room_subscribe_target(self, uid: str, user_token: str) -> Optional[Tuple[str, str]]:
        room_ch = getattr(self, "_active_room_channel", None)
        if not room_ch or getattr(self, "_room_channel_disabled_on_403", False):
            return None
        tok = getattr(self, "_room_pubnub_token", None) or user_token
        return f"channel_user.{room_ch}.{uid}", tok

    def handle_room_http_error(self, status_code: int) -> bool:
        self._room_connected = False
        self._room_last_error = f"HTTP {status_code}"
        if status_code in (401, 403) and getattr(self, "_active_room_channel", None):
            self._room_channel_disabled_on_403 = True
            return True
        return False

    def is_personal_healthy(self, now_mono: Optional[float] = None, max_stale_sec: float = 90.0) -> bool:
        if not self._connected:
            return False
        last_ok = getattr(self, "_personal_last_ok_mono", None)
        if last_ok is None:
            return True
        now = time.monotonic() if now_mono is None else now_mono
        return (now - last_ok) <= max_stale_sec

    def set_stage_invite_callback(self, callback: Optional[Callable[[Dict[str, Any]], None]]) -> None:
        self._on_stage_invite = callback

    def dispatch_pubnub_message(self, msg: Dict[str, Any], self_user_id: int) -> Optional[Dict[str, Any]]:
        ev = classify_stage_invite_pubnub_event(msg, getattr(self, "_active_room_channel", None), self_user_id)
        if ev is not None:
            cb = getattr(self, "_on_stage_invite", None)
            if cb is not None:
                cb(ev)
        return ev

    def status(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "connected": self.is_personal_healthy(),
                "personal_connected": self.is_personal_healthy(),
                "room_connected": bool(getattr(self, "_room_connected", False)),
                "room_channel": getattr(self, "_active_room_channel", None),
                "room_last_error": getattr(self, "_room_last_error", None),
                "badge_events": self._badge_count,
                "invites_detected": self._invites_detected,
                "queued_events": len(self._events),
                "seen_ids": len(self._seen_ids),
                "last_received_event": self._last_received_event,
                "last_classified_invite": self._last_classified_invite,
                "last_consumed_event": self._last_consumed_event,
                "last_failure_stage": self._last_failure_stage,
                "last_error": self._last_error,
            }

    def _run_loop(self) -> None:
        backoff = 1.0
        seeded = False
        pn_token = ""
        pn_origin = ""
        token_fetched_at = 0.0
        tt = "0"
        tr = ""

        while not self._stop.is_set():
            try:
                api_root, uid, sub_key, headers = self._load_auth()
                if not seeded:
                    self._seed_history(api_root, headers)
                    seeded = True

                if not pn_token or (time.monotonic() - token_fetched_at) >= TOKEN_REFRESH_SEC:
                    pn_token, pn_origin = self._fetch_pubnub_token(api_root, headers)
                    token_fetched_at = time.monotonic()
                    tt = "0"
                    tr = ""

                channel = f"persistent.user.{uid}"
                params = {
                    "tt": str(tt),
                    "auth": pn_token,
                    "uuid": uid,
                    "pnsdk": "PubNub-Kotlin/9.0.0",
                    "heartbeat": "300",
                }
                if tr:
                    params["tr"] = str(tr)
                url = f"{pn_origin}/v2/subscribe/{sub_key}/{channel}/0?{urllib.parse.urlencode(params)}"

                with self._opener(urllib.request.Request(url), timeout=35) as resp:
                    data = json.loads(resp.read().decode("utf-8", errors="replace"))

                self._connected = True
                self._personal_last_ok_mono = time.monotonic()
                self._last_error = None
                backoff = 1.0

                t_obj = data.get("t") or {}
                if t_obj.get("t"):
                    tt = str(t_obj["t"])
                if t_obj.get("r") is not None:
                    tr = str(t_obj["r"])

                got_badge = False
                for m in (data.get("m") or []):
                    d = m.get("d") if isinstance(m.get("d"), dict) else {}
                    if d.get("action"):
                        with self._lock:
                            self._last_received_event = {
                                "action": str(d.get("action")),
                                "at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                            }
                    if isinstance(d, dict) and d.get("action") != "update_badge":
                        self.dispatch_pubnub_message(d, int(uid))
                    if d.get("action") == "update_badge":
                        got_badge = True
                        with self._lock:
                            self._badge_count += 1
                if got_badge:
                    self._poll_activities_on_badge(api_root, headers)

            except urllib.error.HTTPError as e:
                self._connected = False
                self._last_error = f"HTTP {e.code}"
                self._last_failure_stage = f"pubnub_http_{e.code}"
                if e.code in (401, 403):
                    pn_token = ""  # force token refresh
                wait_s = max(5.0, backoff) if e.code == 429 else backoff
                log.warning("PubNub HTTP error %s; reconnecting in %.1fs", e.code, wait_s)
                self._stop.wait(wait_s)
                backoff = min(30.0, max(wait_s, backoff) * 2.0)
            except Exception as e:
                # Normal long-poll socket timeout returns immediately to next poll
                if "timed out" in str(e).lower():
                    continue
                self._connected = False
                self._last_error = str(e)
                log.warning("PubNub observer error: %s; reconnecting in %.1fs", e, backoff)
                self._stop.wait(backoff)
                backoff = min(30.0, backoff * 2.0)
