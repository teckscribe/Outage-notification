#!/usr/bin/env bash
# ==============================================================================
# Asianet Outage Alert & Notification System
# Safe Git Update Script (Preserves local data/, .env, DB & Employee Directory)
# ==============================================================================

set -eo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$APP_DIR"

echo "========================================================================="
echo "  Asianet Outage Alert - Safe Code Update                                "
echo "========================================================================="
echo "  Local data/ directory and .env are gitignored and preserved."

mkdir -p "$APP_DIR/data" "$APP_DIR/output" "$APP_DIR/logs"

echo "[1/3] Pulling latest code from origin/main (fast-forward only)..."
git pull --ff-only origin main

echo "[2/3] Ensuring shell scripts and Python dependencies are up to date..."
chmod +x "$APP_DIR"/*.sh 2>/dev/null || true
if [ -x "$APP_DIR/.venv/bin/pip" ]; then
    "$APP_DIR/.venv/bin/pip" install -r "$APP_DIR/requirements.txt" -q
fi

echo "[3/3] Restarting active systemd services (if installed)..."
if command -v systemctl >/dev/null 2>&1; then
    if systemctl list-unit-files | grep -q "^asianet-outage-alert.service"; then
        sudo systemctl restart asianet-outage-alert.service || true
    fi
    if systemctl list-unit-files | grep -q "^asianet-outage-telegram.service"; then
        PY_BIN="${APP_DIR}/.venv/bin/python"
        [ -x "$PY_BIN" ] || PY_BIN="python3"
        TG_ENABLED="$("$PY_BIN" -c "import config; print('1' if config.TELEGRAM_ENABLED else '0')" 2>/dev/null || echo "0")"
        if [ "$TG_ENABLED" = "1" ]; then
            sudo systemctl enable asianet-outage-telegram.service >/dev/null 2>&1 || true
            sudo systemctl restart asianet-outage-telegram.service || true
            echo "  Telegram service restarted (TELEGRAM_ENABLED=true)."
        else
            sudo systemctl disable --now asianet-outage-telegram.service >/dev/null 2>&1 || true
            echo "  Telegram service disabled/stopped (TELEGRAM_ENABLED=false in .env)."
        fi
    fi
fi

echo "========================================================================="
echo "  [OK] Update complete! Local DB, WhatsApp session & Directory intact.   "
echo "========================================================================="
