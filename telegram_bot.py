"""
telegram_bot.py
===============
Interactive Telegram Operations Control Bot for Asianet Outage Alert System.

Menu Hierarchy:
1. Main Menu:
   - ⚙️ Control Buttons       (opens Sub Menu: Control Buttons)
   - 🚀 Render and Send        (opens Sub Menu: Render and Send)
   - ❌ Close                  (vanishes the menu UI)

2. Sub Menu 1 (Control Buttons):
   - ▶️ Start                  (starts asianet-outage-alert systemd service)
   - ⏹️ Stop                   (stops asianet-outage-alert systemd service)
   - 🔄 Restart                (restarts asianet-outage-alert systemd service)
   - 📊 Status                 (queries service state, uptime, WhatsApp & scheduler health)
   - 🔙 Back to Main Menu

3. Sub Menu 2 (Render and Send):
   - 📡 Send Fiber Node Check  (dispatches Fiber Node complaint alert to preconfigured WhatsApp groups)
   - ⚡ Send CRM Outages Report (dispatches CRM pending outages to preconfigured WhatsApp groups)
   - 📱 Test Send Fiber Node   (sends Fiber Node alert to preconfigured test WhatsApp numbers)
   - 📲 Test Send CRM Outages  (sends Outages report to preconfigured test WhatsApp numbers)
   - 💬 Send Live Messages in Telegram (delivers current customer messages straight into Telegram chat)
   - 🖼️ Send Report Cards in Telegram  (delivers High-DPI JPEG cards straight into Telegram chat)
   - ✏️ Update Test Numbers    (manage / add / remove / reset preconfigured test WhatsApp numbers)
   - 🔙 Back to Main Menu

Mandatory Safety Guardrail:
- Every action prompts an explicit "Confirm" and "Cancel" question before executing.
"""

import html
import json
import os
import re
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import requests

import db_manager
import logger_setup
from config import (
    CRM_OUTAGE_ALERT_IMAGE_PATH,
    DEFAULT_REGION_ID,
    DEFAULT_REGION_NAME,
    FIBER_NODE_ALERT_IMAGE_PATH,
    OUTPUT_DIR,
    SYSTEMD_SERVICE_NAME,
    TELEGRAM_ALLOWED_USERS,
    TELEGRAM_BOT_TOKEN,
    TELEGRAM_DEFAULT_CHAT_ID,
    TELEGRAM_ENABLED,
    TELEGRAM_TEST_PHONE,
    TELEGRAM_WEB_URL,
    WEB_API_TOKEN,
)

POLL_TIMEOUT = 30
DISPATCH_TIMEOUT = 300  # CRM download + render + WhatsApp Web can take several minutes
TELEGRAM_MAX_TEXT = 3900
user_states: Dict[int, str] = {}
authorized_users_cache: Set[int] = set(TELEGRAM_ALLOWED_USERS)
_inflight_actions: Set[str] = set()
_inflight_lock = threading.Lock()


def _chunk_text(text: str, limit: int = TELEGRAM_MAX_TEXT) -> List[str]:
    """Splits long text on line boundaries so each piece fits Telegram's 4096-char limit."""
    if len(text) <= limit:
        return [text]
    chunks: List[str] = []
    current = ""
    for line in text.splitlines(keepends=True):
        while len(line) > limit:
            if current:
                chunks.append(current)
                current = ""
            chunks.append(line[:limit])
            line = line[limit:]
        if len(current) + len(line) > limit:
            chunks.append(current)
            current = ""
        current += line
    if current:
        chunks.append(current)
    return chunks


def _result_detail(res: Dict[str, Any]) -> str:
    return str(res.get("message") or res.get("error") or "").strip()


def _service_unit_name() -> str:
    """Return explicit unit name required by systemctl."""
    name = SYSTEMD_SERVICE_NAME or "asianet-outage-alert"
    return name if name.endswith(".service") else f"{name}.service"


def _web_api_headers() -> Dict[str, str]:
    return {"Authorization": f"Bearer {WEB_API_TOKEN}"} if WEB_API_TOKEN else {}


# --- Lightweight Telegram API Client ---

class TelegramAPI:
    def __init__(self, token: str):
        self.token = token.strip()
        self.base_url = f"https://api.telegram.org/bot{self.token}"

    def is_configured(self) -> bool:
        return bool(self.token and len(self.token) > 15 and ":" in self.token)

    def get_me(self) -> Dict[str, Any]:
        res = requests.get(f"{self.base_url}/getMe", timeout=10)
        return res.json()

    def send_message(
        self,
        chat_id: int | str,
        text: str,
        reply_markup: Optional[Dict[str, Any]] = None,
        parse_mode: str = "HTML",
    ) -> Dict[str, Any]:
        url = f"{self.base_url}/sendMessage"
        payload: Dict[str, Any] = {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": parse_mode,
            "disable_web_page_preview": True,
        }
        if reply_markup:
            payload["reply_markup"] = reply_markup
        try:
            res = requests.post(url, json=payload, timeout=15)
            return res.json()
        except Exception as e:
            print(f"[Telegram API] send_message error: {e}")
            return {"ok": False, "description": str(e)}

    def edit_message_text(
        self,
        chat_id: int | str,
        message_id: int,
        text: str,
        reply_markup: Optional[Dict[str, Any]] = None,
        parse_mode: str = "HTML",
    ) -> Dict[str, Any]:
        url = f"{self.base_url}/editMessageText"
        payload: Dict[str, Any] = {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": text,
            "parse_mode": parse_mode,
            "disable_web_page_preview": True,
        }
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        try:
            res = requests.post(url, json=payload, timeout=15)
            return res.json()
        except Exception as e:
            print(f"[Telegram API] edit_message_text error: {e}")
            return {"ok": False, "description": str(e)}

    def delete_message(
        self,
        chat_id: int | str,
        message_id: int,
    ) -> Dict[str, Any]:
        url = f"{self.base_url}/deleteMessage"
        payload: Dict[str, Any] = {
            "chat_id": chat_id,
            "message_id": message_id,
        }
        try:
            res = requests.post(url, json=payload, timeout=10)
            return res.json()
        except Exception as e:
            print(f"[Telegram API] delete_message error: {e}")
            return {"ok": False, "description": str(e)}

    def answer_callback_query(
        self,
        callback_query_id: str,
        text: Optional[str] = None,
        show_alert: bool = False,
    ) -> Dict[str, Any]:
        url = f"{self.base_url}/answerCallbackQuery"
        payload: Dict[str, Any] = {"callback_query_id": callback_query_id}
        if text:
            payload["text"] = text
            payload["show_alert"] = show_alert
        try:
            res = requests.post(url, json=payload, timeout=10)
            return res.json()
        except Exception as e:
            print(f"[Telegram API] answer_callback_query error: {e}")
            return {"ok": False, "description": str(e)}

    def send_photo(
        self,
        chat_id: int | str,
        photo_path: Path | str,
        caption: Optional[str] = None,
        parse_mode: str = "HTML",
    ) -> Dict[str, Any]:
        url = f"{self.base_url}/sendPhoto"
        data: Dict[str, Any] = {"chat_id": chat_id}
        if caption:
            data["caption"] = caption
            data["parse_mode"] = parse_mode
        p = Path(photo_path)
        if not p.exists():
            return {"ok": False, "description": f"File not found: {p}"}
        try:
            with open(p, "rb") as f:
                res = requests.post(url, data=data, files={"photo": f}, timeout=45)
            return res.json()
        except Exception as e:
            print(f"[Telegram API] send_photo error: {e}")
            return {"ok": False, "description": str(e)}

    def get_updates(self, offset: Optional[int] = None, timeout: int = 30) -> List[Dict[str, Any]]:
        url = f"{self.base_url}/getUpdates"
        params: Dict[str, Any] = {"timeout": timeout}
        if offset is not None:
            params["offset"] = offset
        try:
            res = requests.get(url, params=params, timeout=timeout + 10)
            data = res.json()
            if data.get("ok"):
                return data.get("result", [])
            print(f"[Telegram API] get_updates not ok: {data.get('description')}")
        except Exception as e:
            print(f"[Telegram API] get_updates error: {e}")
        # Back off on any failure (network down / 409 conflict) to avoid a tight retry loop
        time.sleep(5)
        return []


# --- System Service Management (systemctl) ---

def run_shell_command(cmd: List[str], timeout: int = 15) -> Tuple[int, str, str]:
    try:
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
        )
        return proc.returncode, proc.stdout.strip(), proc.stderr.strip()
    except Exception as e:
        return -1, "", str(e)


def get_service_status() -> Dict[str, Any]:
    """Queries systemd service state and checks web scheduler health."""
    is_active = False
    systemd_state = "unknown"
    systemd_output = ""

    if sys.platform != "win32":
        code, out, _ = run_shell_command(["systemctl", "is-active", _service_unit_name()])
        if code != 0 or out.strip().lower() != "active":
            _, out_sudo, _ = run_shell_command(["sudo", "-n", "systemctl", "is-active", _service_unit_name()])
            if out_sudo:
                out = out_sudo
        systemd_state = out.strip().lower()
        is_active = (systemd_state == "active")

        _, out_status, _ = run_shell_command(["systemctl", "status", _service_unit_name()])
        if not out_status:
            _, out_status, _ = run_shell_command(["sudo", "-n", "systemctl", "status", _service_unit_name()])
        systemd_output = out_status
    else:
        try:
            r = requests.get(f"{TELEGRAM_WEB_URL}/api/status", headers=_web_api_headers(), timeout=2)
            is_active = (r.status_code == 200)
            systemd_state = "active (windows port listening)" if is_active else "inactive"
        except Exception:
            systemd_state = "inactive"
            is_active = False

    web_connected = False
    wa_status = "Unknown"
    scheduler_enabled = True
    thresholds = {}
    try:
        r = requests.get(f"{TELEGRAM_WEB_URL}/api/status", headers=_web_api_headers(), timeout=3)
        if r.status_code == 200:
            web_connected = True
            info = r.json()
            scheduler_enabled = info.get("scheduler_enabled", True)
            wa_info = info.get("whatsapp", {})
            wa_status = wa_info.get("status", "Unknown").capitalize()
            thresholds = info.get("thresholds", {})
    except Exception:
        web_connected = False

    # If web server on port 8301 is responsive, mark active even if systemctl check was ambiguous
    if web_connected:
        is_active = True
        if systemd_state in ("", "unknown"):
            systemd_state = "active"

    return {
        "is_active": is_active,
        "systemd_state": systemd_state,
        "web_connected": web_connected,
        "wa_status": wa_status,
        "scheduler_enabled": scheduler_enabled,
        "thresholds": thresholds,
        "raw_systemd": systemd_output,
    }


def _exec_service_command(action: str) -> Tuple[bool, str]:
    if sys.platform == "win32":
        return True, f"Simulated service {action} (Windows local development mode)"

    unit_name = _service_unit_name()
    code, out, err = run_shell_command(["sudo", "-n", "systemctl", action, unit_name])
    if code != 0:
        code, out, err = run_shell_command(["systemctl", action, unit_name])
    if code != 0:
        err_lower = (err or out or "").lower()
        if "password" in err_lower or "authentication" in err_lower:
            return False, f"Permission Denied: Sudo password required. Please run 'sudo ./setup_ubuntu.sh' on the server once to apply the sudoers rule."
        return False, f"Failed to {action} service '{unit_name}'. Error: {err or out or 'Check systemctl permissions.'}"

    deadline = time.monotonic() + 15
    st = get_service_status()
    while time.monotonic() < deadline:
        expected_active = action in ("start", "restart")
        if st["is_active"] == expected_active:
            break
        time.sleep(1)
        st = get_service_status()

    if action in ("start", "restart"):
        if st["is_active"]:
            return True, f"Service '{unit_name}' {action}ed successfully and is ACTIVE."
        return False, f"Failed to {action} service '{unit_name}'. Service is not active."
    elif action == "stop":
        if not st["is_active"]:
            return True, f"Service '{unit_name}' has been STOPPED."
        return False, f"Failed to stop service '{unit_name}'."
    return False, f"Unknown action: {action}"


def start_system_service() -> Tuple[bool, str]:
    return _exec_service_command("start")


def stop_system_service() -> Tuple[bool, str]:
    return _exec_service_command("stop")


def restart_system_service() -> Tuple[bool, str]:
    return _exec_service_command("restart")


# --- Preconfigured Test Numbers Storage ---

def get_preconfigured_test_numbers() -> List[str]:
    raw = db_manager.get_setting("telegram_test_numbers", "")
    if raw:
        return [n.strip() for n in raw.split(",") if n.strip()]
    if TELEGRAM_TEST_PHONE:
        return [n.strip() for n in TELEGRAM_TEST_PHONE.split(",") if n.strip()]
    return ["+919633889430"]


def save_preconfigured_test_numbers(numbers: List[str]):
    clean = [re.sub(r"[^\d+]", "", n.strip()) for n in numbers if n.strip()]
    db_manager.set_setting("telegram_test_numbers", ", ".join(clean))


def add_test_number(phone_number: str) -> bool:
    clean = re.sub(r"[^\d+]", "", phone_number.strip())
    if not clean:
        return False
    current = get_preconfigured_test_numbers()
    if clean not in current:
        current.append(clean)
        save_preconfigured_test_numbers(current)
    return True


def remove_test_number(phone_number: str) -> bool:
    clean = re.sub(r"[^\d+]", "", phone_number.strip())
    current = get_preconfigured_test_numbers()
    if clean in current:
        current.remove(clean)
        save_preconfigured_test_numbers(current)
        return True
    return False


def reset_test_numbers() -> List[str]:
    defaults = [TELEGRAM_TEST_PHONE.strip()] if TELEGRAM_TEST_PHONE else ["+919633889430"]
    save_preconfigured_test_numbers(defaults)
    return defaults


# --- Keyboards & Menus ---

def get_main_menu_keyboard() -> Dict[str, Any]:
    return {
        "inline_keyboard": [
            [
                {"text": "⚙️ Control Buttons", "callback_data": "menu:control"},
            ],
            [
                {"text": "🚀 Render and Send", "callback_data": "menu:render_send"},
            ],
            [
                {"text": "❌ Close", "callback_data": "menu:close_prompt"},
            ],
        ]
    }


def get_control_menu_keyboard(service_active: bool = True) -> Dict[str, Any]:
    active_indicator = "🟢 Running" if service_active else "🛑 Stopped"
    return {
        "inline_keyboard": [
            [
                {"text": "▶️ Start", "callback_data": "srv:start"},
                {"text": "⏹️ Stop", "callback_data": "srv:stop"},
            ],
            [
                {"text": "🔄 Restart", "callback_data": "srv:restart"},
                {"text": f"📊 Status ({active_indicator})", "callback_data": "srv:status"},
            ],
            [
                {"text": "🔙 Back to Main Menu", "callback_data": "menu:main"},
            ],
        ]
    }


def get_render_send_menu_keyboard() -> Dict[str, Any]:
    return {
        "inline_keyboard": [
            [
                {"text": "📡 Send Fiber Node Check", "callback_data": "action:send_fiber_node"},
            ],
            [
                {"text": "⚡ Send CRM Outages Report", "callback_data": "action:send_crm_outages"},
            ],
            [
                {"text": "📱 Test Send Fiber Node", "callback_data": "action:test_fiber_node"},
            ],
            [
                {"text": "📲 Test Send CRM Outages", "callback_data": "action:test_crm_outages"},
            ],
            [
                {"text": "💬 Send Live Messages in Telegram", "callback_data": "action:send_live_telegram"},
            ],
            [
                {"text": "🖼️ Send Report Cards in Telegram", "callback_data": "action:send_cards_telegram"},
            ],
            [
                {"text": "✏️ Update Test Numbers", "callback_data": "action:manage_test_numbers"},
            ],
            [
                {"text": "🔙 Back to Main Menu", "callback_data": "menu:main"},
            ],
        ]
    }


def get_test_selection_keyboard(report_key: str, numbers: Optional[List[str]] = None) -> Dict[str, Any]:
    test_nums = numbers if numbers is not None else get_preconfigured_test_numbers()
    buttons = []
    for num in test_nums:
        buttons.append([{"text": f"📱 {num}", "callback_data": f"prompt:test:{report_key}:{num}"}])
    buttons.append([{"text": "➕ Enter Custom Phone Number", "callback_data": f"prompt:custom:{report_key}"}])
    buttons.append([{"text": "🔙 Back to Render & Send", "callback_data": "menu:render_send"}])
    return {"inline_keyboard": buttons}


def get_confirmation_keyboard(confirm_data: str, cancel_data: str = "menu:main") -> Dict[str, Any]:
    return {
        "inline_keyboard": [
            [
                {"text": "✅ Confirm", "callback_data": confirm_data},
                {"text": "❌ Cancel", "callback_data": cancel_data},
            ]
        ]
    }


# --- Message Formats ---

def format_main_menu_message() -> str:
    return "🎛 <b>Asianet Outage Alert — Telegram Control Panel</b>\n\nChoose an option below to manage operations:"


def format_status_message(status_info: Dict[str, Any]) -> str:
    is_act = status_info["is_active"]
    act_badge = "🟢 <b>ACTIVE (Running)</b>" if is_act else "🛑 <b>INACTIVE (Stopped)</b>"
    sched = status_info.get("scheduler_enabled", True)
    sched_badge = "🟢 Enabled" if sched else "🔴 Disabled"
    web_badge = "🟢 Connected" if status_info["web_connected"] else "🔴 Disconnected"
    wa_badge = f"🟢 {status_info['wa_status']}" if status_info["wa_status"].lower() == "authenticated" else f"🔴 {status_info['wa_status']}"

    thresh = status_info.get("thresholds", {})
    adl_t = thresh.get("adl_min_tickets", 3)
    adtv_t = thresh.get("adtv_min_tickets", 5)

    return (
        "⚙️ <b>Control Center — Background Services</b>\n\n"
        f"<b>System Service:</b> {act_badge}\n"
        f"<b>Web Management:</b> {web_badge} (<code>{TELEGRAM_WEB_URL}</code>)\n"
        f"<b>WhatsApp Session:</b> {wa_badge}\n"
        f"<b>Scheduler Engine:</b> {sched_badge}\n"
        f"<b>Active Thresholds:</b> ADL &ge; {adl_t} | ADTv &ge; {adtv_t}\n\n"
        "<i>Select an action below to control the service or check status:</i>"
    )


def format_render_send_menu_message() -> str:
    return (
        "🚀 <b>Render and Send Center</b>\n\n"
        "Select an action below to dispatch alerts or test deliveries:\n\n"
        "• <b>📡 Send Fiber Node Check:</b> Dispatches Fiber Node complaint alert to WhatsApp groups\n"
        "• <b>⚡ Send CRM Outages Report:</b> Dispatches pending outages report to WhatsApp groups\n"
        "• <b>📱 Test Send Fiber Node:</b> Sends Fiber Node alert to test WhatsApp number\n"
        "• <b>📲 Test Send CRM Outages:</b> Sends Outage report to test WhatsApp number\n"
        "• <b>💬 Send Live Messages in Telegram:</b> Posts customer messages directly here\n"
        "• <b>🖼️ Send Report Cards in Telegram:</b> Delivers High-DPI cards directly here\n"
        "• <b>✏️ Update Test Numbers:</b> Configure test WhatsApp recipients"
    )


# --- Authorization Helper ---

def is_user_authorized(user_id: int, chat_id: int) -> bool:
    global authorized_users_cache
    if not authorized_users_cache:
        return True  # If no IDs restricted, allow caller
    return (user_id in authorized_users_cache or chat_id in authorized_users_cache)


# --- Telegram Bot Runner ---

class TelegramBotRunner:
    def __init__(self, api: TelegramAPI):
        self.api = api
        self.running = False
        self.last_update_id = 0

    def start(self):
        if not TELEGRAM_ENABLED:
            print("\n[Telegram Bot] Disabled via TELEGRAM_ENABLED=false in .env. Exiting cleanly.")
            return

        if not self.api.is_configured():
            print("\n[Telegram Bot] [!] TELEGRAM_BOT_TOKEN is not configured in .env.")
            return

        try:
            bot_info = self.api.get_me()
            if not bot_info.get("ok"):
                print(f"[Telegram Bot] [!] Invalid bot token: {bot_info}")
                return
            bot_user = bot_info["result"]["username"]
            print(f"\n[Telegram Bot] Connected as @{bot_user}! Starting polling listener...")
        except Exception as e:
            print(f"[Telegram Bot] Connection error: {e}")
            return

        self.running = True
        while self.running:
            try:
                updates = self.api.get_updates(offset=self.last_update_id + 1, timeout=POLL_TIMEOUT)
                for update in updates:
                    self.last_update_id = update["update_id"]
                    self.process_update(update)
            except Exception as e:
                print(f"[Telegram Bot] Polling loop error: {e}")
                time.sleep(3)

    def stop(self):
        self.running = False

    def process_update(self, update: Dict[str, Any]):
        if "callback_query" in update:
            cb = update["callback_query"]
            cb_id = cb["id"]
            user_id = cb["from"]["id"]
            chat_id = cb["message"]["chat"]["id"]
            message_id = cb["message"]["message_id"]
            data = cb.get("data", "")

            if not is_user_authorized(user_id, chat_id):
                self.api.answer_callback_query(
                    cb_id,
                    text=f"⛔ Unauthorized (ID: {user_id}). Add to TELEGRAM_ALLOWED_USERS in .env",
                    show_alert=True,
                )
                return

            # Long-running actions run in a worker thread so the bot keeps responding
            if data.startswith("exec:") and data != "exec:close":
                with _inflight_lock:
                    if data in _inflight_actions:
                        self.api.answer_callback_query(cb_id, text="⏳ Already running, please wait...", show_alert=True)
                        return
                    _inflight_actions.add(data)

                def _worker():
                    try:
                        self.handle_callback(cb_id, chat_id, message_id, data, user_id)
                    except Exception as e:
                        print(f"[Telegram Bot] Action '{data}' failed: {e}")
                        self.api.send_message(chat_id, f"❌ Action failed: {html.escape(str(e))}")
                    finally:
                        with _inflight_lock:
                            _inflight_actions.discard(data)

                threading.Thread(target=_worker, daemon=True).start()
                return

            self.handle_callback(cb_id, chat_id, message_id, data, user_id)
            return

        if "message" in update:
            msg = update["message"]
            if "from" not in msg:
                return
            chat_id = msg["chat"]["id"]
            user_id = msg["from"]["id"]
            text = (msg.get("text") or "").strip()

            if not is_user_authorized(user_id, chat_id):
                denied_msg = (
                    "⛔ <b>Access Restricted</b>\n\n"
                    f"Your Telegram User ID is: <code>{user_id}</code>\n\n"
                    "To authorize this account, open <code>.env</code> on the server and add:\n"
                    f"<code>TELEGRAM_ALLOWED_USERS={user_id}</code>\n"
                    "Then restart the service."
                )
                self.api.send_message(chat_id, denied_msg)
                return

            self.handle_message(chat_id, user_id, text)

    def handle_message(self, chat_id: int, user_id: int, text: str):
        global user_states

        state = user_states.get(user_id)
        if state and not text.startswith("/"):
            formatted_num = re.sub(r"[^\d+]", "", text.strip())
            if not formatted_num:
                self.api.send_message(chat_id, "⚠️ Invalid phone number. Please enter a valid number (e.g. <code>+919633889430</code>):")
                return

            user_states.pop(user_id, None)

            if state == "WAIT_FN_TEST_PHONE":
                prompt = (
                    "⚠️ <b>Confirm Action: Test Send Fiber Node Check</b>\n\n"
                    f"Send test Fiber Node alert to:\n📱 <b>{formatted_num}</b>?"
                )
                kb = get_confirmation_keyboard(confirm_data=f"exec:test_fn:{formatted_num}", cancel_data="menu:render_send")
                self.api.send_message(chat_id, prompt, reply_markup=kb)
                return

            elif state == "WAIT_OUTAGE_TEST_PHONE":
                prompt = (
                    "⚠️ <b>Confirm Action: Test Send CRM Outages Report</b>\n\n"
                    f"Send test CRM Outages report to:\n📱 <b>{formatted_num}</b>?"
                )
                kb = get_confirmation_keyboard(confirm_data=f"exec:test_outage:{formatted_num}", cancel_data="menu:render_send")
                self.api.send_message(chat_id, prompt, reply_markup=kb)
                return

            elif state == "WAIT_ADD_TEST_PHONE":
                add_test_number(formatted_num)
                self.api.send_message(chat_id, f"✅ Added <code>{formatted_num}</code> to preconfigured test numbers.")
                self.send_render_send_menu(chat_id)
                return

        # Commands
        if text.startswith("/start") or text.startswith("/menu") or text.startswith("/help"):
            self.send_main_menu(chat_id)
        elif text.startswith("/control"):
            self.send_control_menu(chat_id)
        elif text.startswith("/render"):
            self.send_render_send_menu(chat_id)
        elif text.startswith("/status"):
            st = get_service_status()
            self.api.send_message(chat_id, format_status_message(st), reply_markup=get_control_menu_keyboard(st["is_active"]))
        else:
            self.send_main_menu(chat_id)

    def send_main_menu(self, chat_id: int, message_id: Optional[int] = None):
        msg = format_main_menu_message()
        kb = get_main_menu_keyboard()
        if message_id:
            self.api.edit_message_text(chat_id, message_id, msg, reply_markup=kb)
        else:
            self.api.send_message(chat_id, msg, reply_markup=kb)

    def send_control_menu(self, chat_id: int, message_id: Optional[int] = None):
        st = get_service_status()
        msg = format_status_message(st)
        kb = get_control_menu_keyboard(st["is_active"])
        if message_id:
            self.api.edit_message_text(chat_id, message_id, msg, reply_markup=kb)
        else:
            self.api.send_message(chat_id, msg, reply_markup=kb)

    def send_render_send_menu(self, chat_id: int, message_id: Optional[int] = None):
        msg = format_render_send_menu_message()
        kb = get_render_send_menu_keyboard()
        if message_id:
            self.api.edit_message_text(chat_id, message_id, msg, reply_markup=kb)
        else:
            self.api.send_message(chat_id, msg, reply_markup=kb)

    def _post_web(self, path: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        """POSTs to the local web engine and always returns a dict (never raises on bad JSON)."""
        try:
            r = requests.post(
                f"{TELEGRAM_WEB_URL}{path}",
                json=payload,
                headers=_web_api_headers(),
                timeout=DISPATCH_TIMEOUT,
            )
        except requests.exceptions.ConnectionError:
            return {"status": "ERROR", "message": f"Web engine is not reachable at {TELEGRAM_WEB_URL}. Is the main service running?"}
        except requests.exceptions.Timeout:
            return {"status": "TIMEOUT", "message": f"No response within {DISPATCH_TIMEOUT}s. The job may still be running — check the web dashboard."}
        try:
            data = r.json()
            if isinstance(data, dict):
                return data
        except ValueError:
            pass
        return {"status": "ERROR", "message": f"HTTP {r.status_code}: {r.text[:300]}"}

    def handle_callback(self, cb_id: str, chat_id: int, message_id: int, data: str, user_id: Optional[int] = None):
        global user_states
        state_key = user_id if user_id is not None else chat_id

        # 1. Navigation
        if data == "menu:main":
            self.api.answer_callback_query(cb_id)
            self.send_main_menu(chat_id, message_id)
            return

        if data == "menu:control":
            self.api.answer_callback_query(cb_id)
            self.send_control_menu(chat_id, message_id)
            return

        if data == "menu:render_send":
            self.api.answer_callback_query(cb_id)
            self.send_render_send_menu(chat_id, message_id)
            return

        if data == "menu:close_prompt":
            self.api.answer_callback_query(cb_id)
            prompt = "⚠️ <b>Confirm Action: Close Menu</b>\n\nAre you sure you want to dismiss the menu?"
            kb = get_confirmation_keyboard(confirm_data="exec:close", cancel_data="menu:main")
            self.api.edit_message_text(chat_id, message_id, prompt, reply_markup=kb)
            return

        # 2. Control Actions
        if data == "srv:start":
            self.api.answer_callback_query(cb_id)
            prompt = f"⚠️ <b>Confirm Action: Start Service</b>\n\nStart <code>{_service_unit_name()}</code>?"
            kb = get_confirmation_keyboard("exec:srv_start", cancel_data="menu:control")
            self.api.edit_message_text(chat_id, message_id, prompt, reply_markup=kb)
            return

        if data == "srv:stop":
            self.api.answer_callback_query(cb_id)
            prompt = f"⚠️ <b>Confirm Action: Stop Service</b>\n\nStop <code>{_service_unit_name()}</code>?"
            kb = get_confirmation_keyboard("exec:srv_stop", cancel_data="menu:control")
            self.api.edit_message_text(chat_id, message_id, prompt, reply_markup=kb)
            return

        if data == "srv:restart":
            self.api.answer_callback_query(cb_id)
            prompt = f"⚠️ <b>Confirm Action: Restart Service</b>\n\nRestart <code>{_service_unit_name()}</code>?"
            kb = get_confirmation_keyboard("exec:srv_restart", cancel_data="menu:control")
            self.api.edit_message_text(chat_id, message_id, prompt, reply_markup=kb)
            return

        if data == "srv:status":
            self.api.answer_callback_query(cb_id, text="Refreshed status")
            st = get_service_status()
            self.api.edit_message_text(chat_id, message_id, format_status_message(st), reply_markup=get_control_menu_keyboard(st["is_active"]))
            return

        # 3. Render and Send Prompts
        if data == "action:send_fiber_node":
            self.api.answer_callback_query(cb_id)
            prompt = (
                "⚠️ <b>Confirm Action: Send Fiber Node Check</b>\n\n"
                "Are you sure you want to execute Fiber Node complaint checks and dispatch to all preconfigured <b>WhatsApp groups</b>?"
            )
            kb = get_confirmation_keyboard("exec:send_fiber_node", cancel_data="menu:render_send")
            self.api.edit_message_text(chat_id, message_id, prompt, reply_markup=kb)
            return

        if data == "action:send_crm_outages":
            self.api.answer_callback_query(cb_id)
            prompt = (
                "⚠️ <b>Confirm Action: Send CRM Outages Report</b>\n\n"
                "Are you sure you want to execute CRM Outages report and dispatch to all preconfigured <b>WhatsApp groups</b>?"
            )
            kb = get_confirmation_keyboard("exec:send_crm_outages", cancel_data="menu:render_send")
            self.api.edit_message_text(chat_id, message_id, prompt, reply_markup=kb)
            return

        if data == "action:test_fiber_node":
            self.api.answer_callback_query(cb_id)
            nums = get_preconfigured_test_numbers()
            prompt = "📱 <b>Test Send Fiber Node Check — Select Destination</b>\n\nChoose a test number or enter a custom one:"
            kb = get_test_selection_keyboard("fn", nums)
            self.api.edit_message_text(chat_id, message_id, prompt, reply_markup=kb)
            return

        if data == "action:test_crm_outages":
            self.api.answer_callback_query(cb_id)
            nums = get_preconfigured_test_numbers()
            prompt = "📲 <b>Test Send CRM Outages Report — Select Destination</b>\n\nChoose a test number or enter a custom one:"
            kb = get_test_selection_keyboard("outage", nums)
            self.api.edit_message_text(chat_id, message_id, prompt, reply_markup=kb)
            return

        if data.startswith("prompt:test:"):
            self.api.answer_callback_query(cb_id)
            parts = data.split(":")
            report_key = parts[2]
            target_num = parts[3]
            lbl = "Fiber Node Check" if report_key == "fn" else "CRM Outages Report"
            prompt = (
                f"⚠️ <b>Confirm Action: Test Send {lbl}</b>\n\n"
                f"Dispatch test alert to 📱 <b>{target_num}</b>?"
            )
            confirm_cmd = f"exec:test_{report_key}:{target_num}"
            kb = get_confirmation_keyboard(confirm_cmd, cancel_data=f"action:test_{'fiber_node' if report_key == 'fn' else 'crm_outages'}")
            self.api.edit_message_text(chat_id, message_id, prompt, reply_markup=kb)
            return

        if data.startswith("prompt:custom:"):
            self.api.answer_callback_query(cb_id)
            report_key = data.split(":")[2]
            user_states[state_key] = "WAIT_FN_TEST_PHONE" if report_key == "fn" else "WAIT_OUTAGE_TEST_PHONE"
            prompt = "✏️ <b>Enter Custom WhatsApp Phone Number</b>\n\nPlease reply with the phone number (with country code, e.g. <code>+919633889430</code>):"
            self.api.send_message(chat_id, prompt)
            return

        if data == "action:send_live_telegram":
            self.api.answer_callback_query(cb_id)
            prompt = (
                "⚠️ <b>Confirm Action: Post Live Messages in Telegram</b>\n\n"
                "Fetch the latest customer text messages for Fiber Nodes and CRM Outages and post them directly here in Telegram?"
            )
            kb = get_confirmation_keyboard("exec:live_tg", cancel_data="menu:render_send")
            self.api.edit_message_text(chat_id, message_id, prompt, reply_markup=kb)
            return

        if data == "action:send_cards_telegram":
            self.api.answer_callback_query(cb_id)
            prompt = (
                "⚠️ <b>Confirm Action: Post Report Cards in Telegram</b>\n\n"
                "Deliver high-resolution JPEG report cards directly here in Telegram?"
            )
            kb = get_confirmation_keyboard("exec:cards_tg", cancel_data="menu:render_send")
            self.api.edit_message_text(chat_id, message_id, prompt, reply_markup=kb)
            return

        if data == "action:manage_test_numbers":
            self.api.answer_callback_query(cb_id)
            nums = get_preconfigured_test_numbers()
            prompt = "📱 <b>Preconfigured Test WhatsApp Numbers</b>\n\n"
            for idx, n in enumerate(nums, 1):
                prompt += f"{idx}. <code>{n}</code>\n"
            prompt += "\nSelect an option below:"
            kb = {
                "inline_keyboard": [
                    [{"text": "➕ Add Test Number", "callback_data": "prompt:add_test_num"}],
                    [{"text": "🔄 Reset to Default", "callback_data": "exec:reset_test_nums"}],
                    [{"text": "🔙 Back to Render & Send", "callback_data": "menu:render_send"}],
                ]
            }
            self.api.edit_message_text(chat_id, message_id, prompt, reply_markup=kb)
            return

        if data == "prompt:add_test_num":
            self.api.answer_callback_query(cb_id)
            user_states[state_key] = "WAIT_ADD_TEST_PHONE"
            self.api.send_message(chat_id, "✏️ Enter the phone number to add (e.g. <code>+919633889430</code>):")
            return

        # 4. Execution Handlers
        if data == "exec:close":
            self.api.answer_callback_query(cb_id, text="Menu closed.")
            self.api.delete_message(chat_id, message_id)
            return

        if data == "exec:srv_start":
            self.api.answer_callback_query(cb_id, text="Starting service...")
            self.api.edit_message_text(chat_id, message_id, "⏳ <i>Starting service... please wait...</i>")
            ok, msg = start_system_service()
            self.api.send_message(chat_id, ("✅ " if ok else "❌ ") + msg)
            self.send_control_menu(chat_id)
            return

        if data == "exec:srv_stop":
            self.api.answer_callback_query(cb_id, text="Stopping service...")
            self.api.edit_message_text(chat_id, message_id, "⏳ <i>Stopping service... please wait...</i>")
            ok, msg = stop_system_service()
            self.api.send_message(chat_id, ("✅ " if ok else "❌ ") + msg)
            self.send_control_menu(chat_id)
            return

        if data == "exec:srv_restart":
            self.api.answer_callback_query(cb_id, text="Restarting service...")
            self.api.edit_message_text(chat_id, message_id, "⏳ <i>Restarting service... please wait...</i>")
            ok, msg = restart_system_service()
            self.api.send_message(chat_id, ("✅ " if ok else "❌ ") + msg)
            self.send_control_menu(chat_id)
            return

        if data == "exec:send_fiber_node":
            self.api.answer_callback_query(cb_id, text="Running Fiber Node check...")
            self.api.edit_message_text(chat_id, message_id, "⏳ <i>Executing Fiber Node Complaint Check & dispatching... please wait (~20-40s)...</i>")
            try:
                res = self._post_web("/api/fiber-node/run-now", {"send_whatsapp": True, "download_fresh": True})
                status = res.get("status", "UNKNOWN")
                if status in ("OK", "CLEAN"):
                    self.api.send_message(chat_id, f"✅ <b>Fiber Node Complaint Check Completed!</b>\n\nStatus: <code>{status}</code>\nBreached Nodes: <b>{res.get('total_breaches', 0)}</b>\nDispatch: <i>{html.escape(str(res.get('dispatch_status', 'OK')))}</i>")
                else:
                    self.api.send_message(chat_id, f"⚠️ <b>Fiber Node Alert Status:</b> <code>{status}</code>\n{html.escape(_result_detail(res))}")
            except Exception as e:
                self.api.send_message(chat_id, f"❌ Execution failed: {html.escape(str(e))}")
            self.send_render_send_menu(chat_id)
            return

        if data == "exec:send_crm_outages":
            self.api.answer_callback_query(cb_id, text="Running CRM Outages report...")
            self.api.edit_message_text(chat_id, message_id, "⏳ <i>Executing CRM pending Outages Report & dispatching... please wait (~20-40s)...</i>")
            try:
                res = self._post_web("/api/crm-outage/run-now", {"send_whatsapp": True, "download_fresh": True})
                status = res.get("status", "UNKNOWN")
                if status in ("OK", "CLEAN"):
                    self.api.send_message(chat_id, f"✅ <b>CRM pending Outages Report Completed!</b>\n\nStatus: <code>{status}</code>\nActive Outages: <b>{res.get('total_outages', 0)}</b>\nDispatch: <i>{html.escape(str(res.get('dispatch_status', 'OK')))}</i>")
                else:
                    self.api.send_message(chat_id, f"⚠️ <b>CRM Outages Status:</b> <code>{status}</code>\n{html.escape(_result_detail(res))}")
            except Exception as e:
                self.api.send_message(chat_id, f"❌ Execution failed: {html.escape(str(e))}")
            self.send_render_send_menu(chat_id)
            return

        if data.startswith("exec:test_fn:") or data.startswith("exec:test_outage:"):
            is_fn = data.startswith("exec:test_fn:")
            target_phone = data.split(":", 2)[2]
            label = "Fiber Node test alert" if is_fn else "CRM Outages test report"
            path = "/api/fiber-node/send-to-phone" if is_fn else "/api/crm-outage/send-to-phone"
            icon = "📱" if is_fn else "📲"
            self.api.answer_callback_query(cb_id, text=f"Sending to {target_phone}...")
            self.api.edit_message_text(chat_id, message_id, f"⏳ <i>Sending {label} to {html.escape(target_phone)}... please wait...</i>")
            try:
                res = self._post_web(path, {"target": target_phone})
                status = res.get("status", "UNKNOWN")
                if status == "OK":
                    self.api.send_message(chat_id, f"{icon} ✅ <b>{label} delivered</b> to <code>{html.escape(target_phone)}</code> ({res.get('messages_sent', 0)} message(s)).")
                elif status == "CLEAN":
                    self.api.send_message(chat_id, f"{icon} ℹ️ <b>Nothing to send</b> — {html.escape(_result_detail(res))}")
                else:
                    self.api.send_message(chat_id, f"{icon} ⚠️ <b>{label}:</b> <code>{status}</code>\n{html.escape(_result_detail(res))}")
            except Exception as e:
                self.api.send_message(chat_id, f"❌ Test send failed: {html.escape(str(e))}")
            self.send_render_send_menu(chat_id)
            return

        if data == "exec:live_tg":
            self.api.answer_callback_query(cb_id, text="Fetching live messages...")
            self.api.edit_message_text(chat_id, message_id, "⏳ <i>Retrieving latest live customer messages...</i>")
            try:
                # 1. Fiber Node messages
                r_fn = requests.get(f"{TELEGRAM_WEB_URL}/api/fiber-node/status", headers=_web_api_headers(), timeout=15)
                fn_msgs = r_fn.json().get("messages", []) if r_fn.status_code == 200 else []

                # 2. Outage messages
                r_out = requests.get(f"{TELEGRAM_WEB_URL}/api/crm-outage/status", headers=_web_api_headers(), timeout=15)
                out_msgs = r_out.json().get("messages", []) if r_out.status_code == 200 else []

                if not fn_msgs and not out_msgs:
                    self.api.send_message(chat_id, "✅ <b>All Systems Normal</b>\n\nNo pending breached fiber nodes or active CRM outages.")
                else:
                    for m in list(fn_msgs) + list(out_msgs):
                        for part in _chunk_text(str(m)):
                            self.api.send_message(chat_id, f"<pre>{html.escape(part)}</pre>")
            except Exception as e:
                self.api.send_message(chat_id, f"❌ Failed to retrieve messages: {html.escape(str(e))}")
            self.send_render_send_menu(chat_id)
            return

        if data == "exec:cards_tg":
            self.api.answer_callback_query(cb_id, text="Sending report cards...")
            self.api.edit_message_text(chat_id, message_id, "⏳ <i>Sending high-DPI cards to Telegram...</i>")
            sent_any = False
            if FIBER_NODE_ALERT_IMAGE_PATH.exists():
                self.api.send_photo(chat_id, FIBER_NODE_ALERT_IMAGE_PATH, caption="📡 <b>Fiber Node Complaint Check Card</b>")
                sent_any = True
            if CRM_OUTAGE_ALERT_IMAGE_PATH.exists():
                self.api.send_photo(chat_id, CRM_OUTAGE_ALERT_IMAGE_PATH, caption="⚡ <b>CRM pending Outages Report Card</b>")
                sent_any = True
            if not sent_any:
                self.api.send_message(chat_id, "⚠️ No report cards found in <code>output/</code> directory.")
            self.send_render_send_menu(chat_id)
            return

        if data == "exec:reset_test_nums":
            self.api.answer_callback_query(cb_id, text="Reset test numbers")
            reset_test_numbers()
            self.api.send_message(chat_id, "✅ Preconfigured test numbers reset to defaults.")
            self.send_render_send_menu(chat_id)
            return


def main():
    logger_setup.init_logging()
    db_manager.init_db()

    if not TELEGRAM_ENABLED:
        print("[Telegram Bot] Disabled via TELEGRAM_ENABLED=false in .env. Exiting cleanly.")
        return

    print("=========================================================================")
    print("      Asianet Outage Alert — Telegram Operations Control Daemon           ")
    print("=========================================================================")
    print(f"  Service Name : {_service_unit_name()}")
    print(f"  Web URL      : {TELEGRAM_WEB_URL}")
    print(f"  Authorized   : {TELEGRAM_ALLOWED_USERS or 'All users (unrestricted)'}")
    print("=========================================================================")

    api = TelegramAPI(TELEGRAM_BOT_TOKEN)
    runner = TelegramBotRunner(api)
    try:
        runner.start()
    except KeyboardInterrupt:
        print("\n[Telegram Bot] Stopped by user.")
        runner.stop()


if __name__ == "__main__":
    main()
