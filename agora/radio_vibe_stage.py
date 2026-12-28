#!/usr/bin/env python3
"""Verified Radio Vibe Stage Entry & Pending Invite Acceptance (Development only).

Verified Clubhouse protocol flow:
1. GET  /api/get_channel?channel=<channel> -> inspect is_speaker, is_invited_as_speaker,
   handraise_queue_setting (0 = OPEN_MIC), is_automatic_speaker_approval_available.
2. POST /api/become_speaker {"channel": "<channel>"} using Radio Vibe's own session.
3. If response contains a new Agora publisher `token`, call connection.renew_token(token)
   (never log or expose tokens).
4. Re-check GET /api/get_channel?channel=<channel> and confirm is_speaker == True
   before reporting confirmed_speaker.
"""
import json
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, Optional

CLUBHOUSE_API_BASE = "https://www.clubhouseapi.com/api"


def fetch_channel_state(channel: str, self_user_id: int, headers: Dict[str, str], opener=None) -> Dict[str, Any]:
    if not channel or not str(channel).strip():
        raise ValueError("channel is required")
    ch = channel.strip()
    url = f"{CLUBHOUSE_API_BASE}/get_channel?channel={urllib.parse.quote(ch)}"
    req = urllib.request.Request(url, headers=dict(headers), method="GET")
    open_fn = opener.open if opener is not None else urllib.request.urlopen
    with open_fn(req, timeout=10) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="replace"))

    rv = next((u for u in (data.get("users") or []) if int(u.get("user_id") or 0) == int(self_user_id)), None)
    return {
        "channel": ch,
        "in_room": rv is not None,
        "is_speaker": bool(rv.get("is_speaker", False)) if rv else False,
        "is_moderator": bool(rv.get("is_moderator", False)) if rv else False,
        "is_invited_as_speaker": bool(rv.get("is_invited_as_speaker", False)) if rv else False,
        "handraise_queue_setting": data.get("handraise_queue_setting"),
        "is_automatic_speaker_approval_available": bool(data.get("is_automatic_speaker_approval_available", False)),
    }


def call_become_speaker(channel: str, headers: Dict[str, str], opener=None) -> Dict[str, Any]:
    ch = channel.strip()
    url = f"{CLUBHOUSE_API_BASE}/become_speaker"
    req_headers = dict(headers)
    req_headers.setdefault("Content-Type", "application/json; charset=utf-8")
    body = json.dumps({"channel": ch}).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers=req_headers, method="POST")
    open_fn = opener.open if opener is not None else urllib.request.urlopen
    with open_fn(req, timeout=10) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="replace"))
    return {
        "success": bool(data.get("success", False)),
        "token": data.get("token"),
        "pubnub_token": data.get("pubnub_token"),
        "error_message": data.get("error_message"),
    }


class RadioVibeStagePromoter:
    """Safe, idempotent stage promoter for Radio Vibe's own authenticated session."""

    def __init__(self, self_user_id: int, renew_token_fn: Optional[Callable[[str], Any]] = None):
        self.self_user_id = int(self_user_id)
        self._renew_token_fn = renew_token_fn
        self._active_channel: Optional[str] = None
        self._in_progress: bool = False
        self.status: str = "idle"
        self.confirmed_speaker: bool = False
        self.token_renewed: bool = False
        self.reason: Optional[str] = None

    def reset_for_channel(self, channel: Optional[str]) -> None:
        if channel != self._active_channel:
            self._active_channel = channel
            self._in_progress = False
            self.status = "idle"
            self.confirmed_speaker = False
            self.token_renewed = False
            self.reason = None

    def try_enter_stage(self, channel: str, headers: Dict[str, str], opener=None) -> Dict[str, Any]:
        if not channel or not channel.strip():
            self.status = "error"
            self.reason = "missing_channel"
            return self.snapshot()

        ch = channel.strip()
        if self._active_channel != ch:
            self.reset_for_channel(ch)

        if self._in_progress or self.confirmed_speaker:
            return self.snapshot()

        self._in_progress = True
        try:
            st = fetch_channel_state(ch, self.self_user_id, headers, opener=opener)
            if not st["in_room"]:
                self.status = "blocked"
                self.reason = "not_in_room"
                return self.snapshot()

            if st["is_speaker"]:
                self.status = "confirmed_speaker"
                self.confirmed_speaker = True
                self.reason = "already_speaker"
                return self.snapshot()

            can_self_promote = st["is_invited_as_speaker"] or (
                st["handraise_queue_setting"] == 0 and st["is_automatic_speaker_approval_available"]
            )
            if not can_self_promote:
                self.status = "blocked"
                self.reason = "not_invited_and_not_open_mic"
                return self.snapshot()

            self.status = "calling_become_speaker"
            res = call_become_speaker(ch, headers, opener=opener)
            if not res["success"]:
                self.status = "failed"
                self.reason = res.get("error_message") or "become_speaker_failed"
                return self.snapshot()

            if res.get("token") and self._renew_token_fn is not None:
                self._renew_token_fn(res["token"])
                self.token_renewed = True

            post = fetch_channel_state(ch, self.self_user_id, headers, opener=opener)
            if post["in_room"] and post["is_speaker"]:
                self.status = "confirmed_speaker"
                self.confirmed_speaker = True
                self.reason = None
            else:
                self.status = "unconfirmed"
                self.confirmed_speaker = False
                self.reason = "speaker_status_not_confirmed"
            return self.snapshot()
        except Exception as exc:
            self.status = "error"
            self.confirmed_speaker = False
            self.reason = str(exc)
            return self.snapshot()
        finally:
            self._in_progress = False

    def snapshot(self) -> Dict[str, Any]:
        return {
            "channel": self._active_channel,
            "status": self.status,
            "confirmed_speaker": self.confirmed_speaker,
            "token_renewed": self.token_renewed,
            "reason": self.reason,
        }
