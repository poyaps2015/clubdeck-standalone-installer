#!/usr/bin/env bash
# Clubdeck Standalone Installer for Ubuntu 24.04 (x86_64)
# One-line install:
#   curl -fsSL https://raw.githubusercontent.com/poyaps2015/clubdeck-standalone-installer/main/install.sh | sudo bash

set -euo pipefail

REPO_RAW_BASE="${CLUBDECK_INSTALLER_RAW_BASE:-https://raw.githubusercontent.com/poyaps2015/clubdeck-standalone-installer/main}"
CLUBDECK_REPO_URL="${CLUBDECK_REPO_URL:-https://github.com/poyaps2015/clubdeck-mediaplayer-linux.git}"
# Pinned to verified tested commit (never tracks unverified main blindly)
CLUBDECK_REPO_REF="${CLUBDECK_REPO_REF:-c0b3f3dd6ea6203f4c9983e0f072282cce954ea3}"

# Explicit Bot API mode: "local" (default, requires verified binary) or "cloud" (explicit opt-in)
CLUBDECK_BOT_API_MODE="${CLUBDECK_BOT_API_MODE:-local}"

# Pinned dependency versions & checksums
AGORA_SDK_VERSION="2.4.12"
CLOUDFLARED_VERSION="2025.2.1"
CLOUDFLARED_URL="https://github.com/cloudflare/cloudflared/releases/download/${CLOUDFLARED_VERSION}/cloudflared-linux-amd64"
CLOUDFLARED_SHA256="afdfadd1ef552e66bffc35246fe30a9bd578356d2d386de95585ccfc432472b8"

# Optional pre-built telegram-bot-api release URL + SHA-256 (verified if supplied)
TELEGRAM_BOT_API_URL="${TELEGRAM_BOT_API_URL:-}"
TELEGRAM_BOT_API_SHA256="${TELEGRAM_BOT_API_SHA256:-}"

INSTALL_DIR="/opt/clubdeck"
AGORA_DIR="/opt/agora-pcm-poc"
BOT_API_DIR="/opt/telegram-bot-api"
DATA_DIR="/data"
ENV_DIR="/etc/clubdeck-miniapp"
BACKUP_DIR="/opt/clubdeck/backups"
TS="$(date -u +%Y%m%dT%H%M%SZ)"

SKIP_OS_UPGRADE="${CLUBDECK_SKIP_OS_UPGRADE:-0}"
SKIP_LOGIN="${CLUBDECK_SKIP_LOGIN:-0}"
SKIP_SERVICES="${CLUBDECK_SKIP_SERVICES:-0}"
SERVICE_USER="${CLUBDECK_SERVICE_USER:-clubdeck}"

TTY_IN="/dev/stdin"
if [ -r /dev/tty ] && [ -z "${CLUBDECK_NONINTERACTIVE_TEST:-}" ]; then
  TTY_IN="/dev/tty"
fi

log() { printf '[%s] %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*"; }
die() { printf '[%s] ERROR: %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*" >&2; exit 1; }

backup_if_exists() {
  local target="$1"
  if [ -f "$target" ]; then
    mkdir -p "$BACKUP_DIR"
    local base
    base="$(basename "$target")"
    cp -p "$target" "${BACKUP_DIR}/${base}.before-install-${TS}"
    log "Backed up $target -> ${BACKUP_DIR}/${base}.before-install-${TS}"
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

# ---- 1. Preflight ----
[ "$(id -u)" -eq 0 ] || die "Please run as root (e.g. via sudo bash)."

if [ -r /etc/os-release ]; then
  # shellcheck disable=SC1091
  . /etc/os-release
  if [ "${ID:-}" != "ubuntu" ] || [ "${VERSION_ID:-}" != "24.04" ]; then
    log "WARNING: Expected Ubuntu 24.04; detected ${PRETTY_NAME:-unknown}. Continuing carefully."
  fi
fi

ARCH="$(uname -m)"
[ "$ARCH" = "x86_64" ] || die "Unsupported architecture: $ARCH (x86_64 required)."

# ---- 2. OS Update & Core Dependencies ----
log "Updating Ubuntu 24.04 package index and system packages..."
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
if [ "$SKIP_OS_UPGRADE" != "1" ]; then
  apt-get upgrade -y -qq
fi

log "Installing system dependencies (ffmpeg, libvlc, python3.12-venv, dotnet-sdk-8.0, git, curl, jq)..."
apt-get install -y -qq \
  ca-certificates curl gnupg jq git ffmpeg \
  libvlc5 libvlc-dev vlc-plugin-base \
  python3 python3-venv python3-pip \
  dotnet-sdk-8.0

# ---- 3. Service User & Isolated Directories ----
if ! id -u "$SERVICE_USER" >/dev/null 2>&1; then
  useradd --system --create-home --shell /usr/sbin/nologin "$SERVICE_USER"
fi

umask 077
mkdir -p \
  "$INSTALL_DIR/src" "$INSTALL_DIR/publish" "$INSTALL_DIR/scripts" "$BACKUP_DIR" \
  "$AGORA_DIR/logs" \
  "$BOT_API_DIR/bin" \
  "$DATA_DIR/config/Clubdeck" "$DATA_DIR/share/ClubdeckMediaPlayer/LocalAudio" \
  "$DATA_DIR/logs" "$DATA_DIR/telegram-bot-api/data" "$DATA_DIR/telegram-bot-api/tmp" \
  "$ENV_DIR"

chmod 700 "$ENV_DIR" "$DATA_DIR/config" "$DATA_DIR/config/Clubdeck" \
          "$DATA_DIR/telegram-bot-api" "$DATA_DIR/telegram-bot-api/data" "$DATA_DIR/telegram-bot-api/tmp"
chown -R "${SERVICE_USER}:${SERVICE_USER}" "$DATA_DIR/share" "$DATA_DIR/logs" "$AGORA_DIR/logs"

# ---- 4. Install Cloudflared (Pinned + SHA-256 Verified) ----
if [ ! -x /usr/local/bin/cloudflared ]; then
  log "Downloading cloudflared ${CLOUDFLARED_VERSION}..."
  TMP_CF="$(mktemp)"
  curl -fsSL "$CLOUDFLARED_URL" -o "$TMP_CF"
  ACTUAL_CF_SHA="$(sha256sum "$TMP_CF" | awk '{print $1}')"
  if [ "$ACTUAL_CF_SHA" != "$CLOUDFLARED_SHA256" ]; then
    rm -f "$TMP_CF"
    die "cloudflared SHA-256 mismatch! expected=${CLOUDFLARED_SHA256} actual=${ACTUAL_CF_SHA}"
  fi
  install -m 0755 -o root -g root "$TMP_CF" /usr/local/bin/cloudflared
  rm -f "$TMP_CF"
  log "cloudflared ${CLOUDFLARED_VERSION} verified and installed."
else
  log "cloudflared already present at /usr/local/bin/cloudflared."
fi

# ---- 5. Clone & Build Clubdeck Cloud Host (Pinned Commit) ----
log "Fetching Clubdeck source (${CLUBDECK_REPO_URL} @ ${CLUBDECK_REPO_REF})..."
if [ ! -d "$INSTALL_DIR/src/.git" ]; then
  rm -rf "$INSTALL_DIR/src"
  git init -q "$INSTALL_DIR/src"
  git -C "$INSTALL_DIR/src" remote add origin "$CLUBDECK_REPO_URL"
fi
git -C "$INSTALL_DIR/src" fetch --depth 1 origin "$CLUBDECK_REPO_REF"
git -C "$INSTALL_DIR/src" checkout -q FETCH_HEAD

log "Publishing Clubdeck.Cloud.Host (Release)..."
dotnet publish "$INSTALL_DIR/src/src/Clubdeck.Cloud.Host/Clubdeck.Cloud.Host.csproj" \
  -c Release -o "$INSTALL_DIR/publish" --nologo -v quiet

# ---- 6. Set Up Native Agora Python Environment ----
log "Setting up Native Agora Python venv (agora-python-server-sdk==${AGORA_SDK_VERSION})..."
if [ ! -x "$AGORA_DIR/venv/bin/python" ]; then
  python3 -m venv "$AGORA_DIR/venv"
fi
"$AGORA_DIR/venv/bin/pip" install --quiet --upgrade pip
"$AGORA_DIR/venv/bin/pip" install --quiet "agora-python-server-sdk==${AGORA_SDK_VERSION}"

# ---- 7. Stage Helper Scripts ----
SCRIPT_SRC_DIR=""
if [ -n "${BASH_SOURCE[0]:-}" ] && [ -f "$(dirname "${BASH_SOURCE[0]}")/scripts/clubdeck-login.sh" ]; then
  SCRIPT_SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
fi

fetch_asset() {
  local rel="$1"
  local dest="$2"
  local mode="$3"
  if [ -n "$SCRIPT_SRC_DIR" ] && [ -f "${SCRIPT_SRC_DIR}/${rel}" ]; then
    install -m "$mode" -o root -g root "${SCRIPT_SRC_DIR}/${rel}" "$dest"
  else
    curl -fsSL "${REPO_RAW_BASE}/${rel}" -o "$dest"
    chmod "$mode" "$dest"
    chown root:root "$dest"
  fi
}

fetch_asset "scripts/clubdeck-login.sh" "$INSTALL_DIR/scripts/clubdeck-login.sh" 0755
fetch_asset "scripts/diagnose.sh" "$INSTALL_DIR/scripts/diagnose.sh" 0755
fetch_asset "scripts/rollback.sh" "$INSTALL_DIR/scripts/rollback.sh" 0755

# ---- 7b. Install Production-Compatible Native Agora Python Service ----
log "Installing Native Agora PCM audio service modules into ${AGORA_DIR}..."
for pyf in agora_audio_service.py poc_publish.py pubnub_ping_observer.py radio_vibe_stage.py followers_service.py; do
  backup_if_exists "${AGORA_DIR}/${pyf}"
  fetch_asset "agora/${pyf}" "${AGORA_DIR}/${pyf}" 0755
  chown "${SERVICE_USER}:${SERVICE_USER}" "${AGORA_DIR}/${pyf}"
done
"$AGORA_DIR/venv/bin/python" -m py_compile \
  "${AGORA_DIR}/agora_audio_service.py" \
  "${AGORA_DIR}/poc_publish.py" \
  "${AGORA_DIR}/pubnub_ping_observer.py" \
  "${AGORA_DIR}/radio_vibe_stage.py" \
  "${AGORA_DIR}/followers_service.py"
log "Native Agora Python modules installed and syntax-verified."

# ---- 8. Explicit Local Telegram Bot API Binary (No Silent Fallback) ----
if [ "$CLUBDECK_BOT_API_MODE" = "local" ]; then
  if [ ! -x "$BOT_API_DIR/bin/telegram-bot-api" ]; then
    if [ -n "$TELEGRAM_BOT_API_URL" ]; then
      [ -n "$TELEGRAM_BOT_API_SHA256" ] || die "TELEGRAM_BOT_API_SHA256 is required when TELEGRAM_BOT_API_URL is provided."
      log "Downloading telegram-bot-api binary..."
      TMP_TB="$(mktemp)"
      curl -fsSL "$TELEGRAM_BOT_API_URL" -o "$TMP_TB"
      ACTUAL_TB_SHA="$(sha256sum "$TMP_TB" | awk '{print $1}')"
      if [ "$ACTUAL_TB_SHA" != "$TELEGRAM_BOT_API_SHA256" ]; then
        rm -f "$TMP_TB"
        die "telegram-bot-api SHA-256 mismatch! expected=${TELEGRAM_BOT_API_SHA256} actual=${ACTUAL_TB_SHA}"
      fi
      install -m 0755 -o root -g root "$TMP_TB" "$BOT_API_DIR/bin/telegram-bot-api"
      rm -f "$TMP_TB"
      log "telegram-bot-api verified and installed."
    else
      die "Local Telegram Bot API binary is missing at ${BOT_API_DIR}/bin/telegram-bot-api. Refusing to silently fall back to api.telegram.org. Either pre-stage the verified binary, pass TELEGRAM_BOT_API_URL + TELEGRAM_BOT_API_SHA256, or explicitly set CLUBDECK_BOT_API_MODE=cloud."
    fi
  fi
elif [ "$CLUBDECK_BOT_API_MODE" = "cloud" ]; then
  log "WARNING: CLUBDECK_BOT_API_MODE=cloud explicitly selected; Local Bot API will NOT be configured."
else
  die "Invalid CLUBDECK_BOT_API_MODE='${CLUBDECK_BOT_API_MODE}'. Must be 'local' or 'cloud'."
fi

# ---- 9. MANDATORY Clubhouse Login (Before Starting Any Service) ----
if [ "$SKIP_LOGIN" != "1" ]; then
  log "Starting mandatory Clubhouse account login..."
  "$INSTALL_DIR/scripts/clubdeck-login.sh"
  chown "${SERVICE_USER}:${SERVICE_USER}" "$DATA_DIR/config/Clubdeck/profile.json"
  chmod 0600 "$DATA_DIR/config/Clubdeck/profile.json"
fi

# ---- 10. Telegram & Cloudflare Configuration ----
log "Configuring Telegram and Cloudflare Tunnel (secrets will not be printed)..."

TG_BOT_TOKEN="${CDMP_TELEGRAM_BOT_TOKEN:-}"
if [ -z "$TG_BOT_TOKEN" ]; then
  prompt_secret "Enter NEW Telegram Bot Token: " TG_BOT_TOKEN
fi
[ -n "$TG_BOT_TOKEN" ] || die "Telegram Bot Token is required."

TG_ADMIN_ID="${CDMP_TELEGRAM_ADMIN_ID:-}"
if [ -z "$TG_ADMIN_ID" ]; then
  prompt_visible "Enter NEW numeric Telegram Admin ID: " TG_ADMIN_ID
fi
[[ "$TG_ADMIN_ID" =~ ^[0-9]+$ ]] || die "Telegram Admin ID must be a positive integer."

# Preserve existing TELEGRAM_API_ID and TELEGRAM_API_HASH if already staged
TG_API_ID="${TELEGRAM_API_ID:-}"
TG_API_HASH="${TELEGRAM_API_HASH:-}"
if [ -f "$ENV_DIR/telegram-bot-api.env" ]; then
  # shellcheck disable=SC1090
  set +u; . "$ENV_DIR/telegram-bot-api.env"; set -u
  TG_API_ID="${TG_API_ID:-${TELEGRAM_API_ID:-}}"
  TG_API_HASH="${TG_API_HASH:-${TELEGRAM_API_HASH:-}}"
fi
if [ -z "$TG_API_ID" ]; then
  prompt_secret "Enter TELEGRAM_API_ID (preserved from your Telegram app): " TG_API_ID
fi
if [ -z "$TG_API_HASH" ]; then
  prompt_secret "Enter TELEGRAM_API_HASH (preserved from your Telegram app): " TG_API_HASH
fi
[[ "$TG_API_ID" =~ ^[0-9]+$ ]] || die "TELEGRAM_API_ID must be numeric."
[ -n "$TG_API_HASH" ] || die "TELEGRAM_API_HASH is required."

PUB_URL="${PUBLIC_BASE_URL:-}"
if [ -z "$PUB_URL" ]; then
  prompt_visible "Enter PUBLIC_BASE_URL (e.g. https://mini2.example.com): " PUB_URL
fi
[ -n "$PUB_URL" ] || die "PUBLIC_BASE_URL is required."

CF_TOKEN="${CLOUDFLARED_TUNNEL_TOKEN:-}"
if [ -z "$CF_TOKEN" ]; then
  prompt_secret "Enter NEW Cloudflare Tunnel Token (leave empty to skip tunnel): " CF_TOKEN
fi

WS_TOKEN="$(openssl rand -hex 24)"
WEBHOOK_SECRET="$(openssl rand -hex 24)"

backup_if_exists "$ENV_DIR/telegram-bot-api.env"
backup_if_exists "$ENV_DIR/public.env"
backup_if_exists "$ENV_DIR/cloudflared.env"

umask 077
cat > "$ENV_DIR/telegram-bot-api.env" <<EOF
TELEGRAM_API_ID=${TG_API_ID}
TELEGRAM_API_HASH=${TG_API_HASH}
EOF
chown root:root "$ENV_DIR/telegram-bot-api.env"
chmod 0600 "$ENV_DIR/telegram-bot-api.env"

if [ "$CLUBDECK_BOT_API_MODE" = "local" ]; then
  TG_API_BASE="http://127.0.0.1:8081"
else
  TG_API_BASE="https://api.telegram.org"
fi

cat > "$ENV_DIR/public.env" <<EOF
CDMP_BIND_ADDRESS=127.0.0.1
PORT=8787
CDMP_DATA_ROOT=${DATA_DIR}
PUBLIC_BASE_URL=${PUB_URL%/}
CDMP_TELEGRAM_BOT_TOKEN=${TG_BOT_TOKEN}
CDMP_TELEGRAM_ADMIN_ID=${TG_ADMIN_ID}
CDMP_TELEGRAM_API_BASE_URL=${TG_API_BASE}
CDMP_TELEGRAM_MAX_FILE_SIZE_MB=unlimited
CDMP_TELEGRAM_WEBHOOK_ENABLED=true
CDMP_TELEGRAM_WEBHOOK_SECRET=${WEBHOOK_SECRET}
CDMP_WS_ACCESS_TOKEN=${WS_TOKEN}
CDMP_USE_NATIVE_AGORA=true
CDMP_NATIVE_AGORA_URL=http://127.0.0.1:8790
CDMP_ENABLE_ROOM_WRITES=true
EOF
chown root:root "$ENV_DIR/public.env"
chmod 0600 "$ENV_DIR/public.env"

if [ -n "$CF_TOKEN" ]; then
  cat > "$ENV_DIR/cloudflared.env" <<EOF
CLOUDFLARED_TUNNEL_TOKEN=${CF_TOKEN}
EOF
  chown root:root "$ENV_DIR/cloudflared.env"
  chmod 0600 "$ENV_DIR/cloudflared.env"
fi

unset TG_BOT_TOKEN TG_API_ID TG_API_HASH CF_TOKEN WS_TOKEN WEBHOOK_SECRET

# ---- 11. Install Systemd Units ----
log "Installing systemd service definitions..."
for unit in clubdeck-telegram-bot-api.service clubdeck-agora-audio.service clubdeck-cloud-host.service clubdeck-cloudflared.service; do
  backup_if_exists "/etc/systemd/system/${unit}"
  fetch_asset "templates/systemd/${unit}" "/etc/systemd/system/${unit}" 0644
done

# ---- 12. Enable, Start & Verify Services ----
if [ "$SKIP_SERVICES" != "1" ] && [ -d /run/systemd/system ]; then
  systemctl daemon-reload
  if [ -x "$BOT_API_DIR/bin/telegram-bot-api" ]; then
    systemctl enable --now clubdeck-telegram-bot-api.service
  fi
  if [ -f "$AGORA_DIR/agora_audio_service.py" ]; then
    systemctl enable --now clubdeck-agora-audio.service
  fi
  systemctl enable --now clubdeck-cloud-host.service
  if [ -f "$ENV_DIR/cloudflared.env" ]; then
    systemctl enable --now clubdeck-cloudflared.service
  fi

  log "Verifying service health..."
  sleep 4
  "$INSTALL_DIR/scripts/diagnose.sh"
else
  log "Skipping systemd start (SKIP_SERVICES=${SKIP_SERVICES} or systemd not running)."
fi

log "Clubdeck standalone installation completed successfully."
