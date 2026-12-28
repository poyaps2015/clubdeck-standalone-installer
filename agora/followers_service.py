#!/usr/bin/env python3
"""Read-only follower listing and manual-only follow-back helper for Radio Vibe.

Uses only verified Clubhouse endpoints:
  - GET  /api/get_followers?user_id=<uid>&page_size=<n>&page=<p>
  - POST /api/follow  {"user_id": <int>, "source": 4}
Never auto-accepts or auto-follows anyone.
"""
import json
import threading
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, Optional, Set, Tuple

from poc_publish import DEFAULT_PROFILE_PATH


def describe_relationship(follows_me_status: Any, viewer_follow_status: Any) -> Tuple[str, bool]:
    """Return (human_label, can_follow_back) from Clubhouse status fields."""
    # Clubhouse encodes follow status as int (2 = following, 1 = pending/requested, 0/None = not following)
    # or bool/str depending on API version.
    def _is_following(v: Any) -> bool:
        if isinstance(v, bool):
            return v
        return v in (2, "following", "mutual")

    def _is_pending(v: Any) -> bool:
        if isinstance(v, bool):
            return False
        return v in (1, "requested", "pending")

    if _is_following(viewer_follow_status):
        return ("Mutual / Friends", False)
    if _is_pending(viewer_follow_status):
        return ("Follow Requested", False)
    if _is_pending(follows_me_status):
        return ("Pending Request", True)
    return ("Follows You", True)


class FollowersService:
    def __init__(
        self,
        profile_path: str = DEFAULT_PROFILE_PATH,
        opener: Optional[Callable[..., Any]] = None,
    ) -> None:
        self._profile_path = profile_path
        self._opener = opener or urllib.request.urlopen
        self._inflight_lock = threading.Lock()
        self._inflight_uids: Set[int] = set()

    def _load_auth(self) -> Tuple[str, str, Dict[str, str]]:
        with open(self._profile_path, "r", encoding="utf-8") as f:
            p = json.load(f)
        api_root = (p.get("apiRoot") or "https://www.clubhouseapi.com/api").rstrip("/")
        uid = str(p["user"]["user_id"])
        headers = {
            "Authorization": f"Token {p['tokens']['auth']}",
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
        return api_root, uid, headers

    def list_followers(self, page: int = 1, page_size: int = 20) -> Dict[str, Any]:
        page = max(1, int(page))
        page_size = max(1, min(50, int(page_size)))
        api_root, uid, headers = self._load_auth()
        q = urllib.parse.urlencode({"user_id": uid, "page_size": page_size, "page": page})
        req = urllib.request.Request(f"{api_root}/get_followers?{q}", headers=headers, method="GET")
        with self._opener(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))

        users = []
        for u in (data.get("users") or []):
            if not isinstance(u, dict) or not u.get("user_id"):
                continue
            label, can_follow = describe_relationship(
                u.get("follows_me_status"), u.get("viewer_follow_status")
            )
            users.append({
                "user_id": int(u["user_id"]),
                "name": str(u.get("name") or ""),
                "username": str(u.get("username") or ""),
                "photo_url": u.get("photo_url") or None,
                "follows_me_status": u.get("follows_me_status"),
                "viewer_follow_status": u.get("viewer_follow_status"),
                "status_label": label,
                "can_follow_back": can_follow,
            })

        return {
            "success": bool(data.get("success", True)),
            "page": page,
            "page_size": page_size,
            "count": int(data.get("count") or len(users)),
            "next": data.get("next"),
            "previous": data.get("previous"),
            "users": users,
        }

    def follow_user(self, target_user_id: int) -> Dict[str, Any]:
        uid_int = int(target_user_id)
        if uid_int <= 0:
            raise ValueError("Invalid user_id")
        with self._inflight_lock:
            if uid_int in self._inflight_uids:
                raise RuntimeError("Follow request already in progress for this user")
            self._inflight_uids.add(uid_int)
        try:
            api_root, _, headers = self._load_auth()
            body = json.dumps({"user_id": uid_int, "source": 4}).encode("utf-8")
            req = urllib.request.Request(f"{api_root}/follow", data=body, headers=headers, method="POST")
            with self._opener(req, timeout=10) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
            return {"success": bool(data.get("success", True)), "user_id": uid_int}
        finally:
            with self._inflight_lock:
                self._inflight_uids.discard(uid_int)

    def list_incoming_requests(self, cursor: Optional[str] = None) -> Dict[str, Any]:
        """List incoming follower/friend requests via verified POST /api/get_followers_to_follow."""
        api_root, _, headers = self._load_auth()
        payload: Dict[str, Any] = {}
        if cursor:
            payload["cursor"] = str(cursor)
        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(f"{api_root}/get_followers_to_follow", data=body, headers=headers, method="POST")
        with self._opener(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))

        items = []
        for entry in (data.get("users") or []):
            if not isinstance(entry, dict):
                continue
            up = entry.get("user_profile") if isinstance(entry.get("user_profile"), dict) else entry
            if not up.get("user_id"):
                continue
            items.append({
                "user_id": int(up["user_id"]),
                "name": str(up.get("name") or ""),
                "username": str(up.get("username") or ""),
                "photo_url": up.get("photo_url") or None,
                "subtitle": str(entry.get("subtitle") or "Incoming Request"),
                "status_label": "Incoming Request",
            })

        return {
            "success": bool(data.get("success", True)),
            "next_cursor": data.get("next_cursor"),
            "users": items,
        }

    def accept_follow_request(self, target_user_id: int) -> Dict[str, Any]:
        """Manually accept an incoming follower/friend request via verified POST /api/accept_follow."""
        uid_int = int(target_user_id)
        if uid_int <= 0:
            raise ValueError("Invalid user_id")
        with self._inflight_lock:
            if uid_int in self._inflight_uids:
                raise RuntimeError("Request already in progress for this user")
            self._inflight_uids.add(uid_int)
        try:
            api_root, _, headers = self._load_auth()
            body = json.dumps({"user_id": uid_int}).encode("utf-8")
            req = urllib.request.Request(f"{api_root}/accept_follow", data=body, headers=headers, method="POST")
            with self._opener(req, timeout=10) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
            return {"success": bool(data.get("success", True)), "user_id": uid_int}
        finally:
            with self._inflight_lock:
                self._inflight_uids.discard(uid_int)
