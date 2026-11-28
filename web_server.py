"""
web_server.py
=============
FastAPI Operations Server & 24/7 Scheduler for Outage Alert System.
- Port: 8301 (configurable via PORT in .env)
- WhatsApp Bot Port: 8300 (configurable via WHATSAPP_BOT_PORT in .env)
- 24/7 Background Scheduler Loop (45-min Fiber Node checks & 4-hour CRM Outage reports).
- Thread-safe FIFO dispatch queue to prevent browser profile collision.
- REST API for live monitoring, manual triggers, routing rules, and thresholds.
- WhatsApp QR scan authentication management.
- Real-time diagnostic logs viewer.
"""

import asyncio
import base64
import html
import io
import json
import os
import sys
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

import pandas as pd
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import db_manager
import logger_setup
from config import (
    BASE_DIR,
    CRM_OUTAGE_ALERT_IMAGE_PATH,
    DATA_DIR,
    DEFAULT_REGION_ID,
    DEFAULT_REGION_NAME,
    FIBER_NODE_ALERT_IMAGE_PATH,
    OUTPUT_DIR,
    PORT,
    TARGET_REGION,
)
from crm_outage_engine import execute_crm_outages_cycle
from fiber_node_engine import execute_fiber_node_alert_cycle
from scheduler_utils import is_interval_due, is_time_within_window
from whatsapp_auth_manager import cancel_login, get_whatsapp_status, logout_session, start_login_flow
from whatsapp_sender import flash_report_image, send_whatsapp_text_messages

# Initialize Central Logging & Database
logger_setup.init_logging()
db_manager.init_db()

# Lifespan Management for Background Scheduler
_scheduler_task: Optional[asyncio.Task] = None
_cycle_lock = asyncio.Lock()

# Cooldown Tracker for Manual Runs (Prevents rapid-click spam)
_last_manual_runs: Dict[str, float] = {
    "adl_outage": 0.0,
    "adtv_outage": 0.0,
    "adl_node_complaint": 0.0,
    "adtv_node_complaint": 0.0,
    "fiber_node_alert": 0.0,
    "crm_outage": 0.0,
}
MANUAL_RUN_COOLDOWN_SECONDS = 60


def _execute_report_type(
    rpt_type: str,
    region_id: str = DEFAULT_REGION_ID,
    download_fresh: bool = True,
    send_whatsapp: bool = True,
) -> Dict[str, Any]:
    """Routes each of the 4 independent report types (plus legacy aliases) to its engine."""
    if rpt_type == "adl_outage":
        return execute_crm_outages_cycle(region_id=region_id, download_fresh=download_fresh, send_whatsapp=send_whatsapp, division_filter="ADL")
    if rpt_type == "adtv_outage":
        return execute_crm_outages_cycle(region_id=region_id, download_fresh=download_fresh, send_whatsapp=send_whatsapp, division_filter="ADTv")
    if rpt_type == "adl_node_complaint":
        return execute_fiber_node_alert_cycle(region_id=region_id, download_fresh=download_fresh, send_whatsapp=send_whatsapp, division_filter="ADL")
    if rpt_type == "adtv_node_complaint":
        return execute_fiber_node_alert_cycle(region_id=region_id, download_fresh=download_fresh, send_whatsapp=send_whatsapp, division_filter="ADTv")
    if rpt_type == "fiber_node_alert":
        return execute_fiber_node_alert_cycle(region_id=region_id, download_fresh=download_fresh, send_whatsapp=send_whatsapp)
    if rpt_type == "crm_outage":
        return execute_crm_outages_cycle(region_id=region_id, download_fresh=download_fresh, send_whatsapp=send_whatsapp)
    return {"status": "UNKNOWN_TYPE"}

# Automatic retry after a failed / interrupted scheduled dispatch
SCHEDULER_RETRY_MINUTES = 5
SCHEDULER_MAX_RETRIES = 3


def _schedule_retry(sched_id: int, prev_retry_count: int, failed: bool) -> None:
    """Persists (or clears) a short-delay retry for a schedule slot."""
    key = f"retry_state_{sched_id}"
    if not failed:
        db_manager.set_setting(key, "")
        return
    next_count = prev_retry_count + 1
    if next_count > SCHEDULER_MAX_RETRIES:
        print(f"[Scheduler] Slot #{sched_id}: max retries ({SCHEDULER_MAX_RETRIES}) reached. Waiting for next interval.")
        db_manager.set_setting(key, "")
        return
    retry_at = (datetime.now() + timedelta(minutes=SCHEDULER_RETRY_MINUTES)).strftime("%Y-%m-%d %H:%M:%S")
    db_manager.set_setting(key, f"{retry_at}|{next_count}")
    print(f"[Scheduler] Slot #{sched_id}: retry {next_count}/{SCHEDULER_MAX_RETRIES} scheduled at {retry_at}.")


def _mark_inflight(sched_id: int) -> None:
    """Before a scheduled cycle starts, pre-arm a retry so that a crash/restart mid-dispatch is retried after boot."""
    key = f"retry_state_{sched_id}"
    if not db_manager.get_setting(key, ""):
        retry_at = (datetime.now() + timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M:%S")
        db_manager.set_setting(key, f"{retry_at}|0")


def check_manual_cooldown(report_type: str) -> Optional[Dict[str, Any]]:
    """Enforces cooldown between manual runs to prevent duplicate WhatsApp alerts."""
    now = time.time()
    last = _last_manual_runs.get(report_type, 0.0)
    elapsed = now - last
    if elapsed < MANUAL_RUN_COOLDOWN_SECONDS:
        remaining = int(MANUAL_RUN_COOLDOWN_SECONDS - elapsed)
        return {
            "status": "COOLDOWN",
            "message": f"Cooldown active. Please wait {remaining} second(s) before running this report again.",
            "remaining_seconds": remaining,
        }
    return None


def _result_status_text(res: Dict[str, Any]) -> str:
    """Builds the 'Last Result' text shown in the schedules table."""
    status = str(res.get("status", "OK"))
    if status == "ERROR":
        detail = res.get("message") or res.get("error") or "Unknown error"
        return f"ERROR: {detail}"
    return status


async def _send_test_to_phone(cycle_fn, target: str, clean_msg: str) -> Dict[str, Any]:
    """Shared implementation for test sends to a single phone / group."""
    if _cycle_lock.locked():
        return {"status": "BUSY", "message": "A cycle is already running in the background. Please try again shortly.", "sent_to": target}
    try:
        async with _cycle_lock:
            res = await asyncio.to_thread(
                cycle_fn,
                region_id=DEFAULT_REGION_ID,
                download_fresh=False,
                send_whatsapp=False,
            )
            if res.get("status") == "ERROR":
                return {"status": "ERROR", "message": res.get("message", ""), "sent_to": target}
            msgs = res.get("alert_messages", [])
            if not msgs:
                return {"status": "CLEAN", "message": clean_msg, "sent_to": target}
            success = await asyncio.to_thread(
                send_whatsapp_text_messages,
                msgs,
                target_recipients=[target],
            )
            return {
                "status": "OK" if success else "ERROR",
                "message": "" if success else "WhatsApp delivery failed. Check WhatsApp session / logs.",
                "sent_to": target,
                "messages_sent": len(msgs) if success else 0,
            }
    except Exception as e:
        print(f"[Test Send Error] {e}")
        return {"status": "ERROR", "message": str(e), "sent_to": target}

async def background_scheduler_loop():
    print("[Scheduler] 24/7 Outage Alert Background Scheduler started.")
    while True:
        try:
            await asyncio.sleep(20)

            if db_manager.get_setting("scheduler_enabled", "1") != "1":
                continue

            schedules = db_manager.get_schedule_times()

            for sched in schedules:
                if not sched.get("is_enabled", 1):
                    continue

                # Fresh clock read per schedule so a slow earlier schedule cannot leak past end_time
                now = datetime.now()

                sched_id = sched["id"]
                rpt_type = sched.get("report_type", "")
                interval = sched.get("interval_minutes", 45)
                start_time = sched.get("start_time") or "00:00"
                end_time = sched.get("end_time") or "23:59"
                last_run = sched.get("last_run")
                retry_key = f"retry_state_{sched_id}"

                # Check if current time is within active operating window
                if not is_time_within_window(start_time, end_time, now=now):
                    # Drop any pending retry once outside operating hours so it never fires after end_time
                    if db_manager.get_setting(retry_key, ""):
                        db_manager.set_setting(retry_key, "")
                    continue

                # Pending retry after a failed / interrupted dispatch (persisted across restarts)
                retry_raw = db_manager.get_setting(retry_key, "")
                retry_due = False
                retry_count = 0
                if retry_raw:
                    try:
                        retry_ts_str, retry_count_str = retry_raw.split("|")
                        retry_count = int(retry_count_str)
                        retry_due = now >= datetime.strptime(retry_ts_str, "%Y-%m-%d %H:%M:%S")
                    except Exception:
                        db_manager.set_setting(retry_key, "")

                if retry_due or is_interval_due(last_run, interval, now=now):
                    tag = f" (retry {retry_count}/{SCHEDULER_MAX_RETRIES})" if retry_due else ""
                    async with _cycle_lock:
                        # Re-verify end_time AFTER acquiring the lock (in case another run kept the lock past end_time)
                        if not is_time_within_window(start_time, end_time, now=datetime.now()):
                            print(f"[Scheduler] Skipping '{sched.get('label', rpt_type)}' — active window ({start_time}-{end_time}) ended while waiting for lock.")
                            db_manager.set_setting(retry_key, "")
                            continue
                        print(f"\n[Scheduler] Due trigger reached for '{sched.get('label', rpt_type)}'{tag} (Interval: {interval}m, Hours: {start_time}-{end_time})!")
                        _mark_inflight(sched_id)
                        try:
                            res = await asyncio.to_thread(
                                _execute_report_type,
                                rpt_type,
                                sched.get("region_id", DEFAULT_REGION_ID),
                                True,
                                True,
                            )

                            status_str = _result_status_text(res)
                            db_manager.update_schedule_last_run(sched_id, status=status_str)
                            print(f"[Scheduler] Slot #{sched_id} completed: {status_str}")
                            _schedule_retry(sched_id, retry_count, failed=status_str.startswith("ERROR"))
                        except Exception as cycle_err:
                            print(f"[Scheduler Error] Slot #{sched_id} failed: {cycle_err}")
                            db_manager.update_schedule_last_run(sched_id, status=f"ERROR: {cycle_err}")
                            _schedule_retry(sched_id, retry_count, failed=True)

        except asyncio.CancelledError:
            print("[Scheduler] Scheduler loop cancelled.")
            break
        except Exception as e:
            print(f"[Scheduler Loop Fatal] {e}")


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _scheduler_task
    _scheduler_task = asyncio.create_task(background_scheduler_loop())
    yield
    if _scheduler_task:
        _scheduler_task.cancel()
        try:
            await _scheduler_task
        except asyncio.CancelledError:
            pass


app = FastAPI(title="Asianet Outage Alert & Notification System", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/output", StaticFiles(directory=str(OUTPUT_DIR)), name="output")


# --- Pydantic Payloads ---

class ThresholdPayload(BaseModel):
    region_id: str = DEFAULT_REGION_ID
    adl_min_tickets: int
    adtv_min_tickets: int


class DispatchRulePayload(BaseModel):
    region_id: str = DEFAULT_REGION_ID
    rule_name: str
    report_type: str
    target_recipients: str
    description: Optional[str] = ""
    dispatch_mode: Optional[str] = "group"
    is_enabled: Optional[int] = 1


class DispatchModePayload(BaseModel):
    dispatch_mode: str


class SchedulePayload(BaseModel):
    interval_minutes: int
    label: str
    report_type: Optional[str] = "adl_node_complaint"
    region_id: Optional[str] = DEFAULT_REGION_ID
    start_time: Optional[str] = "00:00"
    end_time: Optional[str] = "23:59"
    is_enabled: Optional[int] = 1


class TestSendPayload(BaseModel):
    target: str


class ReportRunPayload(BaseModel):
    report_type: str
    send_whatsapp: Optional[bool] = True
    download_fresh: Optional[bool] = True


class EmployeeEntryPayload(BaseModel):
    emp_code: Optional[str] = ""
    emp_name: str
    position: Optional[str] = "Team Leader"
    phone: Optional[str] = ""
    email: Optional[str] = ""
    center_display_name: str
    crm_name: Optional[str] = ""
    adl_center: Optional[str] = ""
    adtv_center: Optional[str] = ""
    prepaid_center: Optional[str] = ""
    is_active: Optional[int] = 1


class CenterDispatchSettingsPayload(BaseModel):
    fiber_node_enabled: Optional[bool] = None
    crm_outage_enabled: Optional[bool] = None
    positions: str


class ExcelImportPayload(BaseModel):
    filename: Optional[str] = "Employee_Directory.xlsx"
    content_base64: str


# --- Web UI Endpoint ---

@app.get("/", response_class=HTMLResponse)
def serve_dashboard():
    template_path = BASE_DIR / "templates" / "index.html"
    if template_path.exists():
        content = template_path.read_text(encoding="utf-8")
        return content.replace("__REGION_NAME__", html.escape(DEFAULT_REGION_NAME))
    return "<h1>Outage Alert System Active</h1><p>Dashboard template loading...</p>"


# --- System Status Endpoints ---

@app.get("/api/status")
def get_system_status():
    schedules = db_manager.get_schedule_times()
    rules = db_manager.get_dispatch_rules()
    thresh = db_manager.get_thresholds()
    sched_enabled = db_manager.get_setting("scheduler_enabled", "1") == "1"
    wa_status = get_whatsapp_status()

    return {
        "status": "OK",
        "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "scheduler_enabled": sched_enabled,
        "region": DEFAULT_REGION_NAME,
        "thresholds": thresh,
        "schedules": schedules,
        "rules_count": len(rules),
        "whatsapp": wa_status,
        "images": {
            "fiber_node_alert": f"/output/{FIBER_NODE_ALERT_IMAGE_PATH.name}" if FIBER_NODE_ALERT_IMAGE_PATH.exists() else None,
            "crm_outage": f"/output/{CRM_OUTAGE_ALERT_IMAGE_PATH.name}" if CRM_OUTAGE_ALERT_IMAGE_PATH.exists() else None,
        }
    }


@app.post("/api/scheduler/toggle")
def toggle_scheduler():
    curr = db_manager.get_setting("scheduler_enabled", "1")
    new_state = "0" if curr == "1" else "1"
    db_manager.set_setting("scheduler_enabled", new_state)
    return {"scheduler_enabled": new_state == "1"}


# --- 1. Fiber Node Outage Alert Endpoints ---

@app.get("/api/fiber-node/status")
def get_fiber_node_status():
    thresh = db_manager.get_thresholds()
    cached_file = OUTPUT_DIR / "fiber_node_messages.json"
    messages = []
    updated_at = None
    if cached_file.exists():
        try:
            with open(cached_file, "r", encoding="utf-8") as f:
                data = json.load(f)
                messages = data.get("messages", [])
                updated_at = data.get("updated_at")
        except Exception:
            pass

    if not messages:
        try:
            from crm_downloader import get_latest_local_tickets
            from fiber_node_engine import analyze_fiber_node_complaints, get_fiber_node_whatsapp_messages
            adl_file, adtv_file = get_latest_local_tickets()
            if adl_file and adtv_file:
                df_adl = pd.read_excel(adl_file)
                df_adtv = pd.read_excel(adtv_file)
                analysis = analyze_fiber_node_complaints(
                    df_adl, df_adtv,
                    adl_threshold=thresh["adl_min_tickets"],
                    adtv_threshold=thresh["adtv_min_tickets"],
                )
                messages = get_fiber_node_whatsapp_messages(
                    analysis,
                    adl_thresh=thresh["adl_min_tickets"],
                    adtv_thresh=thresh["adtv_min_tickets"],
                )
        except Exception:
            pass

    return {
        "thresholds": thresh,
        "messages": messages,
        "updated_at": updated_at,
    }


@app.post("/api/fiber-node/run-now")
async def run_fiber_node_now(request: Request):
    data = await request.json() if (await request.body()) else {}
    send_wa = data.get("send_whatsapp", True)
    download_fresh = data.get("download_fresh", True)

    # 1. Cooldown Check
    cd = check_manual_cooldown("fiber_node_alert")
    if cd:
        return cd

    # 2. Busy Check (Do not queue duplicate runs)
    if _cycle_lock.locked():
        return {
            "status": "BUSY",
            "message": "A cycle is already running in the background. Please wait for it to finish.",
        }

    try:
        async with _cycle_lock:
            res = await asyncio.to_thread(
                execute_fiber_node_alert_cycle,
                region_id=DEFAULT_REGION_ID,
                download_fresh=download_fresh,
                send_whatsapp=send_wa,
            )
            _last_manual_runs["fiber_node_alert"] = time.time()
            status_str = _result_status_text(res)
            for s in db_manager.get_schedule_times():
                if s.get("report_type") in ("fiber_node_alert", "adl_node_complaint", "adtv_node_complaint"):
                    db_manager.update_schedule_last_run(s["id"], status=status_str)
                    if not status_str.startswith("ERROR"):
                        _schedule_retry(s["id"], 0, failed=False)
        return res
    except Exception as e:
        err_msg = str(e)
        print(f"[Run Now Error] Fiber Node: {err_msg}")
        for s in db_manager.get_schedule_times():
            if s.get("report_type") in ("fiber_node_alert", "adl_node_complaint", "adtv_node_complaint"):
                db_manager.update_schedule_last_run(s["id"], status=f"ERROR: {err_msg}")
        return {"status": "ERROR", "error": err_msg}


@app.post("/api/fiber-node/send-to-phone")
async def send_fiber_node_to_phone(payload: TestSendPayload):
    target = payload.target.strip()
    if not target:
        raise HTTPException(status_code=400, detail="Target phone number or group name required.")

    return await _send_test_to_phone(
        execute_fiber_node_alert_cycle,
        target,
        "No Fiber Nodes exceed thresholds. No alert required.",
    )


@app.post("/api/fiber-node/thresholds")
def set_fiber_node_thresholds(payload: ThresholdPayload):
    db_manager.update_thresholds(
        region_id=payload.region_id,
        adl_min=payload.adl_min_tickets,
        adtv_min=payload.adtv_min_tickets,
    )
    try:
        (OUTPUT_DIR / "fiber_node_messages.json").unlink(missing_ok=True)
    except Exception:
        pass
    return {"status": "OK", "thresholds": db_manager.get_thresholds(payload.region_id)}


# --- 2. CRM Pending Outages Endpoints ---

@app.get("/api/crm-outage/status")
def get_crm_outage_status():
    cached_file = OUTPUT_DIR / "crm_outage_messages.json"
    messages = []
    updated_at = None
    if cached_file.exists():
        try:
            with open(cached_file, "r", encoding="utf-8") as f:
                data = json.load(f)
                messages = data.get("messages", [])
                updated_at = data.get("updated_at")
        except Exception:
            pass

    if not messages:
        try:
            from crm_downloader import get_latest_local_outages
            from crm_outage_engine import analyze_crm_outages, get_crm_outage_whatsapp_messages
            adl_file, adtv_file = get_latest_local_outages()
            if adl_file and adtv_file:
                df_adl = pd.read_excel(adl_file)
                df_adtv = pd.read_excel(adtv_file)
                analysis = analyze_crm_outages(df_adl, df_adtv)
                messages = get_crm_outage_whatsapp_messages(analysis)
        except Exception:
            pass

    return {
        "messages": messages,
        "updated_at": updated_at,
    }


@app.post("/api/crm-outage/run-now")
async def run_crm_outage_now(request: Request):
    data = await request.json() if (await request.body()) else {}
    send_wa = data.get("send_whatsapp", True)
    download_fresh = data.get("download_fresh", True)

    # 1. Cooldown Check
    cd = check_manual_cooldown("crm_outage")
    if cd:
        return cd

    # 2. Busy Check (Do not queue duplicate runs)
    if _cycle_lock.locked():
        return {
            "status": "BUSY",
            "message": "A cycle is already running in the background. Please wait for it to finish.",
        }

    try:
        async with _cycle_lock:
            res = await asyncio.to_thread(
                execute_crm_outages_cycle,
                region_id=DEFAULT_REGION_ID,
                download_fresh=download_fresh,
                send_whatsapp=send_wa,
            )
            _last_manual_runs["crm_outage"] = time.time()
            status_str = _result_status_text(res)
            for s in db_manager.get_schedule_times():
                if s.get("report_type") in ("crm_outage", "adl_outage", "adtv_outage"):
                    db_manager.update_schedule_last_run(s["id"], status=status_str)
                    if not status_str.startswith("ERROR"):
                        _schedule_retry(s["id"], 0, failed=False)
        return res
    except Exception as e:
        err_msg = str(e)
        print(f"[Run Now Error] CRM Outage: {err_msg}")
        for s in db_manager.get_schedule_times():
            if s.get("report_type") in ("crm_outage", "adl_outage", "adtv_outage"):
                db_manager.update_schedule_last_run(s["id"], status=f"ERROR: {err_msg}")
        return {"status": "ERROR", "error": err_msg}


@app.post("/api/crm-outage/send-to-phone")
async def send_crm_outage_to_phone(payload: TestSendPayload):
    target = payload.target.strip()
    if not target:
        raise HTTPException(status_code=400, detail="Target phone number or group name required.")

    return await _send_test_to_phone(
        execute_crm_outages_cycle,
        target,
        "No pending outages in CRM. No alert required.",
    )


@app.post("/api/reports/run-now")
async def run_single_report_now(payload: ReportRunPayload):
    rpt_type = payload.report_type.strip()
    cd = check_manual_cooldown(rpt_type)
    if cd:
        return cd

    if _cycle_lock.locked():
        return {
            "status": "BUSY",
            "message": "A cycle is already running in the background. Please wait for it to finish.",
        }

    try:
        async with _cycle_lock:
            res = await asyncio.to_thread(
                _execute_report_type,
                rpt_type,
                DEFAULT_REGION_ID,
                bool(payload.download_fresh),
                bool(payload.send_whatsapp),
            )
            _last_manual_runs[rpt_type] = time.time()
            status_str = _result_status_text(res)
            for s in db_manager.get_schedule_times():
                if s.get("report_type") == rpt_type:
                    db_manager.update_schedule_last_run(s["id"], status=status_str)
                    if not status_str.startswith("ERROR"):
                        _schedule_retry(s["id"], 0, failed=False)
        return res
    except Exception as e:
        err_msg = str(e)
        print(f"[Run Now Error] {rpt_type}: {err_msg}")
        for s in db_manager.get_schedule_times():
            if s.get("report_type") == rpt_type:
                db_manager.update_schedule_last_run(s["id"], status=f"ERROR: {err_msg}")
        return {"status": "ERROR", "error": err_msg}


@app.post("/api/reports/{report_type}/mode")
def set_report_mode(report_type: str, payload: DispatchModePayload):
    mode = db_manager.set_report_dispatch_mode(report_type, payload.dispatch_mode)
    return {"status": "OK", "report_type": report_type, "dispatch_mode": mode}


# --- 3. Dispatch Rules Endpoints ---

@app.get("/api/dispatch-rules")
def list_rules():
    return db_manager.get_dispatch_rules()


@app.post("/api/dispatch-rules")
def create_rule(payload: DispatchRulePayload):
    rule_id = db_manager.add_dispatch_rule(
        region_id=payload.region_id,
        rule_name=payload.rule_name,
        report_type=payload.report_type,
        target_recipients=payload.target_recipients,
        description=payload.description or "",
        dispatch_mode=payload.dispatch_mode or "group",
    )
    return {"status": "OK", "rule_id": rule_id}


@app.put("/api/dispatch-rules/{rule_id}")
def edit_rule(rule_id: int, payload: DispatchRulePayload):
    db_manager.update_dispatch_rule(
        rule_id=rule_id,
        rule_name=payload.rule_name,
        report_type=payload.report_type,
        target_recipients=payload.target_recipients,
        description=payload.description or "",
        is_enabled=payload.is_enabled if payload.is_enabled is not None else 1,
        dispatch_mode=payload.dispatch_mode,
    )
    return {"status": "OK"}


@app.post("/api/dispatch-rules/{rule_id}/mode")
def set_rule_mode(rule_id: int, payload: DispatchModePayload):
    mode = db_manager.set_dispatch_rule_mode(rule_id, payload.dispatch_mode)
    return {"status": "OK", "id": rule_id, "dispatch_mode": mode}


@app.post("/api/dispatch-rules/{rule_id}/toggle")
def toggle_rule(rule_id: int):
    new_state = db_manager.toggle_dispatch_rule(rule_id)
    return {"status": "OK", "is_enabled": new_state}


@app.delete("/api/dispatch-rules/{rule_id}")
def delete_rule(rule_id: int):
    db_manager.delete_dispatch_rule(rule_id)
    return {"status": "OK"}


# --- 4. Schedules Endpoints ---

@app.get("/api/schedules")
def list_schedules():
    return db_manager.get_schedule_times()


@app.post("/api/schedules")
def create_schedule(payload: SchedulePayload):
    sched_id = db_manager.add_schedule_time(
        region_id=payload.region_id or DEFAULT_REGION_ID,
        report_type=payload.report_type or "fiber_node_alert",
        interval_minutes=payload.interval_minutes,
        label=payload.label,
        start_time=payload.start_time or "00:00",
        end_time=payload.end_time or "23:59",
        is_enabled=payload.is_enabled if payload.is_enabled is not None else 1,
    )
    return {"status": "OK", "schedule_id": sched_id}


@app.put("/api/schedules/{schedule_id}")
def edit_schedule(schedule_id: int, payload: SchedulePayload):
    db_manager.update_schedule_time(
        schedule_id=schedule_id,
        interval_minutes=payload.interval_minutes,
        label=payload.label,
        report_type=payload.report_type,
        start_time=payload.start_time,
        end_time=payload.end_time,
        is_enabled=payload.is_enabled if payload.is_enabled is not None else 1,
    )
    return {"status": "OK"}


@app.delete("/api/schedules/{schedule_id}")
def delete_schedule(schedule_id: int):
    db_manager.delete_schedule_time(schedule_id)
    return {"status": "OK"}


@app.post("/api/schedules/{schedule_id}/toggle")
def toggle_schedule(schedule_id: int):
    new_state = db_manager.toggle_schedule_time(schedule_id)
    return {"status": "OK", "is_enabled": new_state}


# --- 5. WhatsApp Web Session Endpoints ---

@app.get("/api/whatsapp/status")
def api_whatsapp_status():
    return get_whatsapp_status()


@app.post("/api/whatsapp/start-login")
def api_start_login():
    return start_login_flow()


@app.post("/api/whatsapp/cancel-login")
def api_cancel_login():
    return cancel_login()


@app.post("/api/whatsapp/logout")
def api_logout():
    return logout_session()


# --- 6. Logs & Diagnostics Endpoints ---

@app.get("/api/logs/files")
def api_log_files():
    return logger_setup.get_log_files()


@app.get("/api/logs/view")
def api_view_log(filename: Optional[str] = None):
    return logger_setup.read_log_file(filename=filename, max_lines=300)


@app.post("/api/logs/cleanup")
def api_cleanup_logs():
    purged = logger_setup.cleanup_old_logs(retention_days=3)
    return {"status": "OK", "purged_files": purged}


# --- 7. Employee Directory & Center-Wise Dispatch Endpoints ---

@app.get("/api/directory")
def api_get_directory():
    return {
        "employees": db_manager.get_employee_directory(),
        "settings": db_manager.get_center_dispatch_settings(),
    }


@app.post("/api/directory")
def api_add_directory_entry(payload: EmployeeEntryPayload):
    if not payload.emp_name.strip() or not payload.center_display_name.strip():
        raise HTTPException(status_code=400, detail="Employee name and Center display name are required.")
    entry_id = db_manager.add_employee_entry(payload.model_dump())
    return {"status": "OK", "id": entry_id}


@app.post("/api/directory/settings")
def api_update_directory_settings(payload: CenterDispatchSettingsPayload):
    cur = db_manager.get_center_dispatch_settings()
    updated = db_manager.update_center_dispatch_settings(
        fiber_node_enabled=cur["fiber_node_enabled"] if payload.fiber_node_enabled is None else payload.fiber_node_enabled,
        crm_outage_enabled=cur["crm_outage_enabled"] if payload.crm_outage_enabled is None else payload.crm_outage_enabled,
        positions=payload.positions,
    )
    return {"status": "OK", "settings": updated}


@app.post("/api/directory/import-excel")
def api_import_directory_excel(payload: ExcelImportPayload):
    b64 = payload.content_base64.strip()
    if "," in b64 and b64.startswith("data:"):
        b64 = b64.split(",", 1)[1]
    try:
        raw_bytes = base64.b64decode(b64)
        res = db_manager.import_employee_directory_from_excel(io.BytesIO(raw_bytes))
        try:
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            (DATA_DIR / "Employee_Directory_local.xlsx").write_bytes(raw_bytes)
        except Exception:
            pass
        return {"status": "OK", **res}
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Invalid Excel file: {e}")


@app.get("/api/directory/export-excel")
def api_export_directory_excel():
    rows = db_manager.get_employee_directory()
    export_data = [
        {
            "Emp Code": r.get("emp_code", ""),
            "Employee Display name": r.get("emp_name", ""),
            "Position": r.get("position", ""),
            "Phone Number": r.get("phone", ""),
            "Gmail": r.get("email", ""),
            "Center Display name": r.get("center_display_name", ""),
            "Name in Postpaid CRM": r.get("crm_name", ""),
            "Center Name in Postpaid ADL": r.get("adl_center", ""),
            "Center Name in Postpaid ADTv": r.get("adtv_center", ""),
            "Center name in Prepaid": r.get("prepaid_center", ""),
        }
        for r in rows
    ]
    buf = io.BytesIO()
    pd.DataFrame(export_data).to_excel(buf, sheet_name="Employee Directory", index=False)
    buf.seek(0)
    return Response(
        content=buf.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="Employee_Directory_{DEFAULT_REGION_NAME}.xlsx"'},
    )


@app.get("/api/directory/template-excel")
def api_download_directory_template():
    """Download an Excel template matching the exact 10-column Employee Directory import schema."""
    from openpyxl.styles import Font, PatternFill

    reg_label = DEFAULT_REGION_NAME or "Region"
    sample_rows = [
        {
            "Emp Code": "E1001",
            "Employee Display name": "Sample ACSO (Replace Me)",
            "Position": "ACSO",
            "Phone Number": "9876543210",
            "Gmail": "sample.acso@example.com",
            "Center Display name": f"{reg_label} North",
            "Name in Postpaid CRM": "Sample ACSO",
            "Center Name in Postpaid ADL": f"{reg_label} North",
            "Center Name in Postpaid ADTv": f"{reg_label.upper()} NORTH (XX01)",
            "Center name in Prepaid": f"{reg_label} North",
        },
        {
            "Emp Code": "E1002",
            "Employee Display name": "Sample Team Leader (Replace Me)",
            "Position": "Team Leader",
            "Phone Number": "9876543211",
            "Gmail": "sample.tl@example.com",
            "Center Display name": f"{reg_label} South",
            "Name in Postpaid CRM": "Sample TL",
            "Center Name in Postpaid ADL": f"{reg_label} South",
            "Center Name in Postpaid ADTv": f"{reg_label.upper()} SOUTH (XX02)",
            "Center name in Prepaid": f"{reg_label} South",
        },
    ]

    instructions_rows = [
        {"Field / Column": "Emp Code", "Required": "Optional", "Notes": "Employee code (e.g. E1001)."},
        {"Field / Column": "Employee Display name", "Required": "REQUIRED", "Notes": "Staff display name shown in dashboard & alerts."},
        {"Field / Column": "Position", "Required": "REQUIRED", "Notes": "Use 'ACSO' or 'Team Leader' for targeted Individual dispatch filtering."},
        {"Field / Column": "Phone Number", "Required": "REQUIRED", "Notes": "10-digit WhatsApp number (e.g. 9876543210) or with country code."},
        {"Field / Column": "Gmail", "Required": "Optional", "Notes": "Staff email address."},
        {"Field / Column": "Center Display name", "Required": "REQUIRED", "Notes": "Friendly center name used for grouping & display."},
        {"Field / Column": "Name in Postpaid CRM", "Required": "Optional", "Notes": "Exact teamLeaderName in Softcode CRM (helps highlight Team Leader in Node alerts)."},
        {"Field / Column": "Center Name in Postpaid ADL", "Required": "Recommended", "Notes": "Exact AREA column value from ADL CRM export (e.g. Trichur South)."},
        {"Field / Column": "Center Name in Postpaid ADTv", "Required": "Recommended", "Notes": "Exact SERVICEAMO / CENTER value from ADTv CRM export (e.g. THRISSUR SOUTH (HA02))."},
        {"Field / Column": "Center name in Prepaid", "Required": "Optional", "Notes": "Prepaid CRM center alias if applicable."},
        {"Field / Column": "IMPORTANT NOTE", "Required": "-", "Notes": "Delete or replace the 2 sample rows in the 'Employee Directory' tab before uploading."},
    ]

    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as writer:
        pd.DataFrame(sample_rows).to_excel(writer, sheet_name="Employee Directory", index=False)
        pd.DataFrame(instructions_rows).to_excel(writer, sheet_name="Instructions", index=False)

        header_fill = PatternFill(start_color="0F172A", end_color="0F172A", fill_type="solid")
        header_font = Font(color="FFFFFF", bold=True)

        for sheet_name in ("Employee Directory", "Instructions"):
            ws = writer.sheets[sheet_name]
            for cell in ws[1]:
                cell.fill = header_fill
                cell.font = header_font
            for col_cells in ws.columns:
                max_len = max((len(str(c.value or "")) for c in col_cells), default=12)
                ws.column_dimensions[col_cells[0].column_letter].width = min(max(max_len + 4, 16), 55)

    buf.seek(0)
    return Response(
        content=buf.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="Employee_Directory_Template.xlsx"'},
    )


@app.put("/api/directory/{entry_id}")
def api_update_directory_entry(entry_id: int, payload: EmployeeEntryPayload):
    if not payload.emp_name.strip() or not payload.center_display_name.strip():
        raise HTTPException(status_code=400, detail="Employee name and Center display name are required.")
    ok = db_manager.update_employee_entry(entry_id, payload.model_dump())
    if not ok:
        raise HTTPException(status_code=404, detail="Directory entry not found.")
    return {"status": "OK"}


@app.post("/api/directory/{entry_id}/toggle")
def api_toggle_directory_entry(entry_id: int):
    new_state = db_manager.toggle_employee_entry(entry_id)
    return {"status": "OK", "is_active": new_state}


@app.delete("/api/directory/{entry_id}")
def api_delete_directory_entry(entry_id: int):
    db_manager.delete_employee_entry(entry_id)
    return {"status": "OK"}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("web_server:app", host="0.0.0.0", port=PORT, reload=True)
