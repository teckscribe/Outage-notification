# Asianet Outage Alert & Notification System

Automated 24/7 operations alerting engine for Asianet Broadband (ADL) and Digital TV (ADTv).

[![Web Portal: 8301](https://img.shields.io/badge/Web%20Portal-8301-blue.svg)](http://localhost:8301)
[![WhatsApp Bot: 8300](https://img.shields.io/badge/WhatsApp%20Bot-8300-25D366.svg)](http://localhost:8300)
[![FastAPI](https://img.shields.io/badge/Backend-FastAPI-009688.svg)](https://fastapi.tiangolo.com)
[![Playwright](https://img.shields.io/badge/Renderer-Playwright%20Retina-2EAD33.svg)](https://playwright.dev)

---

## ⚡ Features & Workflows

### 1. 🚨 45-Minute Fiber Node Outage Alert
- **Frequency**: Every 45 minutes recurring background check.
- **Data Source**: Softcode CRM Pending Complaints:
  - Broadband (ADL): `RFCRM014` (`https://portal.asianet.co.in/crms/serversideDatatable?RptCode=RFCRM014`)
  - Digital TV (ADTv): `RFCRM015` (`https://portal.asianet.co.in/crms/serversideDatatable?RptCode=RFCRM015`)
- **Threshold Rule**:
  - Groups pending complaints by `FIBRENODE`.
  - **ADL**: Triggers alert when pending complaints on any Fiber Node $\ge 3$ (configurable).
  - **ADTv**: Triggers alert when pending complaints on any Fiber Node $\ge 5$ (configurable).
- **Deliverables**:
  - High-DPI Retina Card: `output/Fiber_Node_Outage_Alert.jpg`
  - WhatsApp instant alert message with emojis, breached nodes, centers, and ticket numbers.
- **Routing**: Dispatches automatically to configured WhatsApp groups.

### 2. ⚡ 4-Hour CRM Pending Outages Report
- **Frequency**: Every 4 hours recurring report cycle.
- **Data Source**: Softcode CRM Pending Outages:
  - Broadband (ADL): `RFCRM017` (`https://portal.asianet.co.in/crms/serversideDatatable?RptCode=RFCRM017`)
  - Digital TV (ADTv): `RFCRM018` (`https://portal.asianet.co.in/crms/serversideDatatable?RptCode=RFCRM018`)
- **Criteria**:
  - Compiles active/pending network outages, Outage IDs, affected nodes, centers, locations, and restoration ETAs.
- **Deliverables**:
  - High-DPI Retina Card: `output/CRM_Pending_Outages_Report.jpg`
  - WhatsApp text summary.
- **Routing**: Dispatches automatically to configured WhatsApp groups.

---

## 🐧 Ubuntu Desktop Setup Guide (.venv / .vene)

### 1. Requirements & Prerequisites
- Ubuntu 22.04 LTS or 24.04 LTS Desktop / Server
- Python 3.10+
- Web Server Port: **`8301`**
- WhatsApp Bot Port: **`8300`**

### 2. Automated One-Command Installation
Clone or copy the project to your Ubuntu directory:
```bash
git clone https://github.com/teckscribe/Outage-notification.git "/home/psms/Outage Notification"
cd "/home/psms/Outage Notification"
chmod +x setup_ubuntu.sh
./setup_ubuntu.sh
```

The installer automatically:
1. Installs required system libraries, SQLite, and Chromium font/graphics rendering packages.
2. Creates the Python virtual environment `.venv` (and creates a `.vene` symlink for compatibility).
3. Installs `requirements.txt` and Playwright Chromium with all dependencies.
4. Initializes the `data/`, `output/`, and `logs/` directory trees.
5. Deploys the systemd service `/etc/systemd/system/asianet-outage-alert.service`.
6. Configures desktop power settings to prevent automatic sleep/suspend.
7. Enables and starts the 24/7 background service that survives system reboots and power outages.

### 3. Service Management on Ubuntu
```bash
# Check service status
sudo systemctl status asianet-outage-alert

# View live streaming logs
sudo journalctl -u asianet-outage-alert -f

# Restart or stop the service
sudo systemctl restart asianet-outage-alert
sudo systemctl stop asianet-outage-alert
```

### 4. Interactive Manual Execution (Terminal)
```bash
# Start Web Server interactively on Port 8301
./start_ubuntu.sh

# Run 45-min Fiber Node Check & Dispatch
./run_fn_alert.sh

# Run 4-hr Outage Report & Dispatch
./run_outage_alert.sh

# Run without sending to WhatsApp (Test image & text generation only)
./.venv/bin/python main.py --run-fn-now --no-send
```

---

## 🚀 Quick Start (Windows)

### 1. Launch Web Operations Dashboard
Double-click `Start_Outage_Alert_Server.bat` or run:
```powershell
python main.py --server
```
Open **`http://localhost:8301`** in your browser.

### 2. Instant Manual Triggers
- **Run Fiber Node Alert Now**:
  ```powershell
  python main.py --run-fn-now
  ```
  *(Or double-click `Run_Fiber_Node_Alert_Now.bat`)*

- **Run CRM Outages Report Now**:
  ```powershell
  python main.py --run-outage-now
  ```
  *(Or double-click `Run_Outage_Report_Now.bat`)*

- **Test Mode (Generate images/text only without sending to WhatsApp)**:
  ```powershell
  python main.py --run-fn-now --no-send
  python main.py --run-outage-now --no-send
  ```

---

## 📱 WhatsApp Dispatch Options (Dual Engine)

The system supports two complementary WhatsApp dispatch mechanisms:

1. **Local WhatsApp Bot Microservice (Port `8300`)**:
   - If a WhatsApp HTTP API bot is running on `http://localhost:8300`, the system automatically sends reports directly via high-speed API.
   - Configure `WHATSAPP_BOT_URL=http://localhost:8300` and `WHATSAPP_BOT_TOKEN=asianet` in `.env`.

2. **Headless Playwright WhatsApp Web (Built-in Fallback)**:
   - If the bot on port 8300 is not running, the system automatically falls back to the built-in Playwright WhatsApp Web session with full lock synchronization.
   - Open the web dashboard at **`http://localhost:8301`**, navigate to the **WhatsApp Login** tab, click **Scan QR Code**, and scan it using your phone.
   - Session data is persisted in `data/whatsapp_session` and persists across reboots.

---

## 📁 Repository Structure

```
Outage Alert/
├── config.py                     # Configuration, credentials, URLs, thresholds, ports (8301/8300)
├── crm_downloader.py             # Softcode HTTP session & Playwright downloader
├── fiber_node_engine.py          # 45-min Fiber Node calculation, card & text generator
├── crm_outage_engine.py          # 4-hr CRM Outage calculation, card & text generator
├── db_manager.py                 # SQLite database layer (data/outage_alert.db)
├── whatsapp_sender.py            # Dual dispatch engine (Port 8300 Bot + Playwright Web)
├── whatsapp_auth_manager.py      # WhatsApp QR scan & session manager
├── scheduler_utils.py            # Interval-based time helpers
├── web_server.py                 # FastAPI server & 24/7 background scheduler (Port 8301)
├── templates/index.html          # Responsive Operations Dashboard
├── main.py                       # CLI execution entrypoint
├── setup_ubuntu.sh               # Complete Ubuntu Desktop 24/7 deployment script
├── start_ubuntu.sh               # Ubuntu terminal launcher (Port 8301)
├── run_fn_alert.sh               # Ubuntu instant 45-min alert runner
├── run_outage_alert.sh           # Ubuntu instant 4-hour outage report runner
├── asianet-outage-alert.service  # Systemd service unit file
├── Start_Outage_Alert_Server.bat # Windows web server launcher (Port 8301)
├── Run_Fiber_Node_Alert_Now.bat  # Windows instant 45-min alert launcher
└── Run_Outage_Report_Now.bat     # Windows instant 4-hour outage launcher
```
