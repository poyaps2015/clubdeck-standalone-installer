#!/usr/bin/env bash
# Strict read-only installation diagnostics for Clubdeck standalone deployments.
# FAILS whenever any required binary, service, or permission check is missing/unhealthy.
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

# 1. Required binaries & files
check "Cloud Host DLL installed (/opt/clubdeck/publish/Clubdeck.Cloud.Host.dll)" test -f /opt/clubdeck/publish/Clubdeck.Cloud.Host.dll
check "Native Agora service installed (/opt/agora-pcm-poc/agora_audio_service.py)" test -f /opt/agora-pcm-poc/agora_audio_service.py
check "Native Agora venv Python installed" test -x /opt/agora-pcm-poc/venv/bin/python
check "cloudflared binary installed" test -x /usr/local/bin/cloudflared
check "public.env exists and is mode 600" bash -c '[ "$(stat -c %a /etc/clubdeck-miniapp/public.env)" = "600" ]'
check "telegram-bot-api.env exists and is mode 600" bash -c '[ "$(stat -c %a /etc/clubdeck-miniapp/telegram-bot-api.env)" = "600" ]'

# 2. Cloud Host, Mini App & WebSocket
HEALTHZ_CODE="$(curl -s -o /dev/null -w '%{http_code}' -m 5 http://127.0.0.1:8787/healthz || echo 000)"
check "Clubdeck.Cloud.Host /healthz HTTP 200 (got ${HEALTHZ_CODE})" bash -c '[ "'"$HEALTHZ_CODE"'" = "200" ]'
check "Mini App root HTTP 200" bash -c '[ "$(curl -s -o /dev/null -w "%{http_code}" -m 5 http://127.0.0.1:8787/)" = "200" ]'
check "WebSocket /ws HTTP 101 upgrade" bash -c 'curl -s --http1.1 -i -N -H "Connection: Upgrade" -H "Upgrade: websocket" -H "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==" -H "Sec-WebSocket-Version: 13" --max-time 3 http://127.0.0.1:8787/ws 2>/dev/null | head -1 | grep -q "101"'

# 3. Native Agora service (ALWAYS required)
AGORA_CODE="$(curl -s -o /dev/null -w '%{http_code}' -m 5 http://127.0.0.1:8790/status || echo 000)"
check "Native Agora /status HTTP 200 (got ${AGORA_CODE})" bash -c '[ "'"$AGORA_CODE"'" = "200" ]'

# 4. Local Telegram Bot API (REQUIRED whenever configured for local mode)
if grep -q '^CDMP_TELEGRAM_API_BASE_URL=http://127\.0\.0\.1:8081' /etc/clubdeck-miniapp/public.env 2>/dev/null; then
  check "Local Telegram Bot API binary installed" test -x /opt/telegram-bot-api/bin/telegram-bot-api
  check "Local Telegram Bot API listening on 127.0.0.1:8081" bash -c 'ss -ltn | grep -q "127.0.0.1:8081"'
fi

echo "Summary: PASS=${PASS} FAIL=${FAIL}"
[ "$FAIL" -eq 0 ]
