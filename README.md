# Clubdeck Standalone Installer (Ubuntu 24.04 x86_64)

A standalone, isolated installer for deploying an independent **Clubdeck Cloud** server (Cloud Host `.NET 8`, Mini App, WebSocket hub, Native Agora PCM `2.4.12`, Local Telegram Bot API, FFmpeg, and Cloudflare Tunnel) on a fresh **Ubuntu 24.04** server.

## One-Line Installation

```bash
curl -fsSL https://raw.githubusercontent.com/poyaps2015/clubdeck-standalone-installer/main/install.sh | sudo bash
```

## What It Installs & Configures

1. **OS Update & Pinned Dependencies:**
   - Runs `apt-get update && apt-get upgrade -y`
   - Installs `.NET 8 SDK/Runtime`, `Python 3.12 + venv`, `FFmpeg`, `git`, `curl`, `jq`
   - Installs `agora-python-server-sdk==2.4.12` in `/opt/agora-pcm-poc/venv`
   - Downloads and SHA-256 verifies `cloudflared` (`2025.2.1`)
   - Optionally downloads and SHA-256 verifies a pre-built `telegram-bot-api` binary (`TELEGRAM_BOT_API_URL` + `TELEGRAM_BOT_API_SHA256`)
2. **Mandatory Interactive Clubhouse Login (`scripts/clubdeck-login.sh`):**
   - Runs **before** any application service is started:
     1. Prompts for Clubhouse phone number (E.164).
     2. Requests and validates the SMS verification code.
     3. **Always** prompts for the Clubhouse account password after the SMS code.
     4. Authenticates through `Clubdeck.Cloud.Host` (`--android-login-password`, including 2FA when required).
     5. Verifies `user_id` and `auth_token` exist in `/data/config/Clubdeck/profile.json` and enforces `0600` permissions.
3. **Isolated Telegram & Cloudflare Configuration:**
   - Prompts silently for a **new** `CDMP_TELEGRAM_BOT_TOKEN` and **new** numeric `CDMP_TELEGRAM_ADMIN_ID`.
   - Preserves `TELEGRAM_API_ID` and `TELEGRAM_API_HASH` (reuses `/etc/clubdeck-miniapp/telegram-bot-api.env` if staged, or prompts silently).
   - Generates fresh random `CDMP_TELEGRAM_WEBHOOK_SECRET` and `CDMP_WS_ACCESS_TOKEN`.
   - Stores all secrets in root-owned `0600` files under `/etc/clubdeck-miniapp/`.
4. **Systemd Services (Auto-Start After Reboot):**
   - `clubdeck-telegram-bot-api.service` (`127.0.0.1:8081`)
   - `clubdeck-agora-audio.service` (`127.0.0.1:8790`)
   - `clubdeck-cloud-host.service` (`127.0.0.1:8787`)
   - `clubdeck-cloudflared.service`

## Diagnostics & Rollback

```bash
# Run read-only health diagnostics (never prints secrets)
sudo /opt/clubdeck/scripts/diagnose.sh

# View timestamped backups and rollback instructions
sudo /opt/clubdeck/scripts/rollback.sh
```
