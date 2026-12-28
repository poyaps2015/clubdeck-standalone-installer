#!/usr/bin/env bash
# Mandatory interactive Clubhouse authentication flow for Clubdeck standalone deployments.
# Enforces:
#   1. Phone number prompt
#   2. SMS verification code request & validation
#   3. ALWAYS prompts for Clubhouse account password after SMS code
#   4. Real authentication validation via Clubdeck.Cloud.Host AndroidAuthCli (including 2FA)
#   5. Secure 0600 persistence of profile.json; never prints or logs secrets.

set -euo pipefail

CLOUD_HOST_DLL="${CLUBDECK_CLOUD_HOST_DLL:-/opt/clubdeck/publish/Clubdeck.Cloud.Host.dll}"
PROFILE_PATH="${CLUBDECK_PROFILE_PATH:-/data/config/Clubdeck/profile.json}"
STATE_PATH="${CLUBDECK_STATE_PATH:-/data/share/ClubdeckMediaPlayer/android-auth-state.json}"
API_BASE="${CLUBDECK_API_BASE:-https://www.clubhouseapi.com/api/}"
DOTNET_BIN="${DOTNET_BIN:-dotnet}"
AUTH_CMD_OVERRIDE="${CLUBDECK_AUTH_CMD_OVERRIDE:-}"

# Read interactively from /dev/tty when available (supports curl | sudo bash),
# falling back to stdin for automated test harnesses.
TTY_IN="/dev/stdin"
if [ -r /dev/tty ] && [ -z "${CLUBDECK_NONINTERACTIVE_TEST:-}" ]; then
  TTY_IN="/dev/tty"
fi

run_auth_cli() {
  if [ -n "$AUTH_CMD_OVERRIDE" ]; then
    "$AUTH_CMD_OVERRIDE" "$@"
  else
    "$DOTNET_BIN" "$CLOUD_HOST_DLL" "$@"
  fi
}

prompt_visible() {
  local label="$1"
  local var_name="$2"
  local val=""
  printf "%s" "$label" >&2
  IFS= read -r val < "$TTY_IN" || true
  printf -v "$var_name" "%s" "$val"
}

prompt_secret() {
  local label="$1"
  local var_name="$2"
  local val=""
  printf "%s" "$label" >&2
  if [ "$TTY_IN" = "/dev/tty" ]; then
    IFS= read -rsp "" val < "$TTY_IN" || true
    printf "\n" >&2
  else
    IFS= read -r val < "$TTY_IN" || true
  fi
  printf -v "$var_name" "%s" "$val"
}

umask 077
mkdir -p "$(dirname "$PROFILE_PATH")" "$(dirname "$STATE_PATH")"
chmod 700 "$(dirname "$PROFILE_PATH")" "$(dirname "$STATE_PATH")"

echo "============================================================"
echo "  Clubhouse Account Authentication (Mandatory)"
echo "============================================================"
echo "All application services remain stopped until authentication succeeds."
echo ""

# Step 1: Phone number
CH_PHONE=""
prompt_visible "1. Enter Clubhouse phone number (E.164, e.g. +15551234567): " CH_PHONE
CH_PHONE="${CH_PHONE// /}"
if [[ ! "$CH_PHONE" =~ ^\+[0-9]{7,15}$ ]]; then
  echo "ERROR: Invalid phone number format. Expected E.164 format like +15551234567." >&2
  exit 2
fi

REPLACE_FLAG=()
if [ -f "$PROFILE_PATH" ]; then
  REPLACE_FLAG=("--replace-profile")
fi

# Step 2: Request and validate SMS verification code
echo "Requesting SMS verification code from Clubhouse..."
if ! run_auth_cli --android-login-start "$CH_PHONE" \
      --profile "$PROFILE_PATH" \
      --state "$STATE_PATH" \
      --api-base "$API_BASE" \
      --force-sms \
      "${REPLACE_FLAG[@]}"; then
  echo "ERROR: Failed to initiate Clubhouse SMS verification." >&2
  exit 3
fi

CH_SMS_CODE=""
prompt_secret "2. Enter the SMS verification code: " CH_SMS_CODE
if [ -z "$CH_SMS_CODE" ]; then
  echo "ERROR: SMS verification code cannot be empty." >&2
  exit 2
fi

echo "Validating SMS verification code..."
SMS_OK=0
if printf '%s\n' "$CH_SMS_CODE" | run_auth_cli --android-login-complete \
      --phone "$CH_PHONE" \
      --code-stdin \
      --profile "$PROFILE_PATH" \
      --state "$STATE_PATH" \
      --api-base "$API_BASE" \
      "${REPLACE_FLAG[@]}"; then
  SMS_OK=1
fi
unset CH_SMS_CODE

if [ "$SMS_OK" -ne 1 ]; then
  echo "ERROR: SMS verification code validation failed." >&2
  exit 3
fi

# Step 3: ALWAYS prompt for Clubhouse account password after verification code
CH_PASSWORD=""
prompt_secret "3. Enter Clubhouse account password (mandatory): " CH_PASSWORD
if [ -z "$CH_PASSWORD" ]; then
  echo "ERROR: Clubhouse account password is required and cannot be empty." >&2
  exit 2
fi

# Step 4: Authenticate password through the supported Clubhouse authentication flow
echo "Validating Clubhouse account password..."
PW_OUT=""
PW_RC=0
PW_OUT=$(printf '%s\n' "$CH_PASSWORD" | run_auth_cli --android-login-password "$CH_PHONE" \
      --password-stdin \
      --profile "$PROFILE_PATH" \
      --state "$STATE_PATH" \
      --api-base "$API_BASE" \
      --replace-profile 2>&1) || PW_RC=$?
unset CH_PASSWORD

# Handle optional 2FA challenge if Clubhouse requires a second factor after password
if [ "$PW_RC" -eq 10 ] || printf '%s' "$PW_OUT" | grep -qiE "2fa|two.factor|verification_code"; then
  echo "Clubhouse requested a 2FA verification code."
  CH_2FA=""
  prompt_secret "Enter 2FA verification code: " CH_2FA
  if [ -z "$CH_2FA" ]; then
    echo "ERROR: 2FA code cannot be empty." >&2
    exit 2
  fi
  PW_RC=0
  printf '%s\n' "$CH_2FA" | run_auth_cli --android-login-complete \
      --phone "$CH_PHONE" \
      --code-stdin \
      --profile "$PROFILE_PATH" \
      --state "$STATE_PATH" \
      --api-base "$API_BASE" \
      --replace-profile || PW_RC=$?
  unset CH_2FA
fi

if [ "$PW_RC" -ne 0 ]; then
  echo "ERROR: Clubhouse password authentication failed (exit code $PW_RC)." >&2
  exit 3
fi

# Step 5 & 6: Confirm valid session and enforce 0600 permissions
if [ ! -s "$PROFILE_PATH" ]; then
  echo "ERROR: Authentication reported success but profile.json was not created." >&2
  exit 4
fi

python3 - "$PROFILE_PATH" <<'PY'
import json, sys
p = sys.argv[1]
with open(p, "r", encoding="utf-8") as f:
    d = json.load(f)
uid = d.get("user_id")
tok = d.get("auth_token") or d.get("token")
if not uid or not tok:
    print("ERROR: profile.json is missing authenticated user_id or auth_token.", file=sys.stderr)
    sys.exit(4)
print(f"Clubhouse authentication confirmed for user_id={uid} (credentials redacted).")
PY

chmod 600 "$PROFILE_PATH"
[ -f "$STATE_PATH" ] && chmod 600 "$STATE_PATH"
echo "Session securely saved to $PROFILE_PATH (mode 0600)."
