#!/usr/bin/env bash
# Read-only installation diagnostics for Clubdeck standalone deployments.
# Never prints tokens, passwords, or session credentials.

set -euo pipefail

PASS=0
FAIL=0

check() {
  local name="$1"
  shift
  if "$@" >/dev/null 2>&1; then
    printf 'PASS  %s\n' "$name"
    PASS=$((PASS + 1))
  else
    printf 'FAIL  %s\n' "$name"
    FAIL=$((FAIL + 1))
  fi
}

echo "=== Clubdeck Standalone Diagnostics ==="
HEALTHZ_CODE="$(curl -s -o /dev/null -w '%{http_code}' -m 5 http://127.0.0.1:8787/healthz || echo 000)"
if [ "${DIAGNOSE_ALLOW_DEGRADED_HEALTHZ:-0}" = "1" ]; then
  check "Clubdeck.Cloud.Host /healthz responding (HTTP ${HEALTHZ_CODE})" bash -c '[ "'"$HEALTHZ_CODE"'" = "200" ] || [ "'"$HEALTHZ_CODE"'" = "503" ]'
else
  check "Clubdeck.Cloud.Host /healthz HTTP 200 (got ${HEALTHZ_CODE})" bash -c '[ "'"$HEALTHZ_CODE"'" = "200" ]'
fi
check "Mini App root HTTP 200" bash -c '[ "$(curl -s -o /dev/null -w "%{http_code}" -m 5 http://127.0.0.1:8787/)" = "200" ]'
check "WebSocket /ws HTTP 101 upgrade" bash -c 'curl -s --http1.1 -i -N -H "Connection: Upgrade" -H "Upgrade: websocket" -H "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==" -H "Sec-WebSocket-Version: 13" --max-time 3 http://127.0.0.1:8787/ws 2>/dev/null | head -1 | grep -q "101"'
check "public.env exists and is mode 600" bash -c '[ "$(stat -c %a /etc/clubdeck-miniapp/public.env)" = "600" ]'
check "telegram-bot-api.env exists and is mode 600" bash -c '[ "$(stat -c %a /etc/clubdeck-miniapp/telegram-bot-api.env)" = "600" ]'

if [ -f /data/config/Clubdeck/profile.json ]; then
  check "Clubhouse profile.json is mode 600" bash -c '[ "$(stat -c %a /data/config/Clubdeck/profile.json)" = "600" ]'
fi
if [ -x /opt/telegram-bot-api/bin/telegram-bot-api ]; then
  check "Local Telegram Bot API listening on 127.0.0.1:8081" bash -c 'ss -ltn | grep -q "127.0.0.1:8081"'
fi
if [ -f /opt/agora-pcm-poc/agora_audio_service.py ]; then
  check "Native Agora /status HTTP 200" bash -c '[ "$(curl -s -o /dev/null -w "%{http_code}" -m 5 http://127.0.0.1:8790/status)" = "200" ]'
fi

echo "Summary: PASS=${PASS} FAIL=${FAIL}"
[ "$FAIL" -eq 0 ]
