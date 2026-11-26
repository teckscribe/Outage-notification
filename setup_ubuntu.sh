#!/usr/bin/env bash
# ==============================================================================
# Asianet Outage Alert & Notification System
# Ubuntu Desktop & Server - 24/7 Power Reboot Survival Setup Script
# Configured for:
#   - Python Virtual Environment: .venv (with .vene alias)
#   - Operations Web Portal: Port 8301
#   - WhatsApp Bot Service: Port 8300
# ==============================================================================

set -eo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SERVICE_NAME="asianet-outage-alert"
ACTUAL_USER="${SUDO_USER:-$USER}"
ACTUAL_HOME="$(eval echo "~$ACTUAL_USER")"

echo "========================================================================="
echo "   Asianet Outage Alert - 24/7 Reboot Survival Service Setup             "
echo "========================================================================="
echo "  Deploy Directory : $APP_DIR"
echo "  Service User     : $ACTUAL_USER"
echo "  Web Portal Port  : 8301"
echo "  WhatsApp Bot Port: 8300"
echo "  Virtual Env      : .venv (alias .vene)"
echo "========================================================================="

# 1. System packages for Python, SQLite, and Headless Browser Graphics
echo ""
echo "[1/6] Installing Linux system packages and graphics libraries..."
if command -v apt-get >/dev/null 2>&1; then
    sudo apt-get update -qq

    # Detect Ubuntu 24.04+ (Noble) 64-bit time package naming
    ASOUND_PKG="libasound2"
    if apt-cache show libasound2t64 >/dev/null 2>&1; then
        ASOUND_PKG="libasound2t64"
    fi

    sudo apt-get install -y -qq \
        python3 \
        python3-pip \
        python3-venv \
        curl \
        "$ASOUND_PKG" \
        libnss3 \
        libatk1.0-0 \
        libatk-bridge2.0-0 \
        libcups2 \
        libdrm2 \
        libxkbcommon0 \
        libxcomposite1 \
        libxdamage1 \
        libxrandr2 \
        libgbm1 \
        libpango-1.0-0
fi

# 2. Virtual Environment (.venv with .vene alias)
echo ""
echo "[2/6] Configuring Python virtual environment (.venv)..."
if [ ! -d "$APP_DIR/.venv" ]; then
    python3 -m venv "$APP_DIR/.venv"
fi

# Create symlink .vene -> .venv if user requested/executes .vene
if [ ! -e "$APP_DIR/.vene" ]; then
    ln -s "$APP_DIR/.venv" "$APP_DIR/.vene"
fi

# 3. Python Dependencies & Playwright Browser Engine
echo ""
echo "[3/6] Installing Python packages and Playwright Chromium engine..."
"$APP_DIR/.venv/bin/pip" install --upgrade pip -q
"$APP_DIR/.venv/bin/pip" install -r "$APP_DIR/requirements.txt" -q
"$APP_DIR/.venv/bin/playwright" install chromium
"$APP_DIR/.venv/bin/playwright" install-deps chromium || true

# 4. Prepare data directory and permissions
echo ""
echo "[4/6] Setting permissions for database and WhatsApp session cache..."
mkdir -p "$APP_DIR/data" "$APP_DIR/output" "$APP_DIR/logs" "$APP_DIR/data/whatsapp_session"
if [ ! -f "$APP_DIR/.env" ] && [ -f "$APP_DIR/.env.example" ]; then
    cp "$APP_DIR/.env.example" "$APP_DIR/.env"
    echo "  Copied .env.example to .env (Please edit with CRM credentials)"
fi

# Make helper scripts executable
chmod +x "$APP_DIR"/*.sh 2>/dev/null || true

sudo chown -R "$ACTUAL_USER":"$ACTUAL_USER" "$APP_DIR"

# 5. Systemd Service Creation (Survives Power Outage & Reboot)
echo ""
echo "[5/6] Creating systemd service file (/etc/systemd/system/${SERVICE_NAME}.service)..."
SERVICE_FILE="/etc/systemd/system/${SERVICE_NAME}.service"

sudo bash -c "cat > $SERVICE_FILE" <<EOF
[Unit]
Description=Asianet Outage Alert & Notification System (Web Port 8301, Bot Port 8300)
After=network.target network-online.target time-sync.target
Wants=network-online.target

[Service]
Type=simple
User=$ACTUAL_USER
WorkingDirectory=$ACTUAL_HOME
ExecStart=/bin/bash -c "cd '$APP_DIR' && exec '$APP_DIR/.venv/bin/python' main.py --server"
Restart=always
RestartSec=10
TimeoutStartSec=60
Environment="PYTHONUNBUFFERED=1"
Environment="PORT=8301"
Environment="WHATSAPP_BOT_PORT=8300"
Environment="WHATSAPP_BOT_URL=http://localhost:8300"
Environment="HOME=$ACTUAL_HOME"
Environment="PATH=$APP_DIR/.venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

# Standard sandbox allowances for Playwright & SQLite persistence
LimitNOFILE=65535
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
EOF

# Prevent Ubuntu Desktop from sleeping/suspending when idle
if command -v systemctl >/dev/null 2>&1; then
    echo "Configuring desktop power settings to prevent automatic sleep/suspend..."
    sudo systemctl mask sleep.target suspend.target hibernate.target hybrid-sleep.target >/dev/null 2>&1 || true
fi

# 6. Enable and Start Systemd Service
echo ""
echo "[6/6] Reloading systemd, enabling service on boot, and starting operations..."
sudo systemctl daemon-reload
sudo systemctl enable "${SERVICE_NAME}.service"
sudo systemctl restart "${SERVICE_NAME}.service"

echo ""
echo "========================================================================="
echo " [SUCCESS] Asianet Outage Alert System is Active & Running!             "
echo "========================================================================="
echo "  Web Management UI : http://localhost:8301  (or http://<IP>:8301)"
echo "  WhatsApp Bot Port : 8300 (http://localhost:8300)"
echo "  Service Status    : sudo systemctl status ${SERVICE_NAME}"
echo "  Live System Logs  : sudo journalctl -u ${SERVICE_NAME} -f"
echo "  Restart Service   : sudo systemctl restart ${SERVICE_NAME}"
echo "  Stop Service      : sudo systemctl stop ${SERVICE_NAME}"
echo "========================================================================="
