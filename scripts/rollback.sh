#!/usr/bin/env bash
# Safe rollback helper for Clubdeck standalone deployments.
set -euo pipefail

BACKUP_DIR="/opt/clubdeck/backups"
echo "Available backups in ${BACKUP_DIR}:"
ls -la "$BACKUP_DIR" 2>/dev/null || echo "(none)"
echo ""
echo "To stop services:"
echo "  sudo systemctl stop clubdeck-cloudflared clubdeck-cloud-host clubdeck-agora-audio clubdeck-telegram-bot-api"
echo "To restore a backed-up env file:"
echo "  sudo cp -p ${BACKUP_DIR}/public.env.before-install-<TS> /etc/clubdeck-miniapp/public.env && sudo chmod 600 /etc/clubdeck-miniapp/public.env"
echo "To restart services:"
echo "  sudo systemctl daemon-reload && sudo systemctl restart clubdeck-telegram-bot-api clubdeck-agora-audio clubdeck-cloud-host clubdeck-cloudflared"
