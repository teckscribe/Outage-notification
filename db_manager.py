"""
SQLite database manager for Outage Alert & Notification System.
Handles:
- Regions
- Dispatch routing rules (targets per alert type)
- Schedules (45-min Fiber Node, 4-hr CRM Outages)
- Configurable thresholds (ADL >= 3, ADTv >= 5)
- System settings & state persistence
"""

import re
import sqlite3
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from config import (
    BASE_DIR,
    DATA_DIR,
    DB_PATH,
    DEFAULT_REGION_ID,
    DEFAULT_REGION_NAME,
    TARGET_REGION,
    WHATSAPP_GROUPS,
    ADL_FIBER_NODE_THRESHOLD,
    ADTV_FIBER_NODE_THRESHOLD,
    FIBER_NODE_INTERVAL_MINUTES,
    OUTAGE_REPORT_INTERVAL_HOURS,
)

_DB_LOCK = threading.Lock()


def _find_local_employee_directory_excel() -> Optional[Path]:
    """Locate the local employee directory workbook, prioritizing gitignored DATA_DIR."""
    preferred_names = [
        "Employee_Directory_local.xlsx",
        f"Employee_Directory_{DEFAULT_REGION_NAME}.xlsx",
        "Employee_Directory.xlsx",
    ]
    for name in preferred_names:
        candidate = DATA_DIR / name
        if candidate.is_file():
            return candidate

    for root in (DATA_DIR, BASE_DIR):
        matches = [
            p
            for pattern in ("Employee_Directory*.xlsx", "Employee_Directory*.xls")
            for p in root.glob(pattern)
            if p.is_file() and not p.name.startswith("~$")
        ]
        if matches:
            matches.sort(key=lambda p: p.stat().st_mtime, reverse=True)
            return matches[0]
    return None


def get_connection() -> sqlite3.Connection:
    conn = sqlite3.connect(str(DB_PATH), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db():
    with _DB_LOCK:
        conn = get_connection()
        c = conn.cursor()

        # 1. Regions
        c.execute("""
        CREATE TABLE IF NOT EXISTS regions (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            softcode_region TEXT NOT NULL,
            is_active INTEGER DEFAULT 1,
            created_at TEXT,
            updated_at TEXT
        )
        """)

        # 2. Dispatch Rules
        c.execute("""
        CREATE TABLE IF NOT EXISTS dispatch_rules (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            region_id TEXT NOT NULL,
            rule_name TEXT NOT NULL,
            report_type TEXT NOT NULL,
            target_recipients TEXT NOT NULL,
            description TEXT,
            dispatch_mode TEXT DEFAULT 'group',
            is_enabled INTEGER DEFAULT 1,
            created_at TEXT,
            updated_at TEXT,
            FOREIGN KEY (region_id) REFERENCES regions (id) ON DELETE CASCADE
        )
        """)

        # Migration: Ensure dispatch_mode exists in dispatch_rules
        rule_cols = [row[1] for row in c.execute("PRAGMA table_info(dispatch_rules)").fetchall()]
        if "dispatch_mode" not in rule_cols:
            c.execute("ALTER TABLE dispatch_rules ADD COLUMN dispatch_mode TEXT DEFAULT 'group'")

        # 3. Schedule Settings
        c.execute("""
        CREATE TABLE IF NOT EXISTS schedule_times (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            region_id TEXT NOT NULL,
            report_type TEXT NOT NULL,
            interval_minutes INTEGER NOT NULL,
            label TEXT,
            is_enabled INTEGER DEFAULT 1,
            start_time TEXT DEFAULT '00:00',
            end_time TEXT DEFAULT '23:59',
            last_run TEXT,
            last_status TEXT,
            created_at TEXT,
            FOREIGN KEY (region_id) REFERENCES regions (id) ON DELETE CASCADE
        )
        """)

        # Migration: Ensure start_time and end_time exist in schedule_times
        sched_cols = [row[1] for row in c.execute("PRAGMA table_info(schedule_times)").fetchall()]
        if "start_time" not in sched_cols:
            c.execute("ALTER TABLE schedule_times ADD COLUMN start_time TEXT DEFAULT '00:00'")
        if "end_time" not in sched_cols:
            c.execute("ALTER TABLE schedule_times ADD COLUMN end_time TEXT DEFAULT '23:59'")

        # 4. Alert Thresholds
        c.execute("""
        CREATE TABLE IF NOT EXISTS alert_thresholds (
            region_id TEXT PRIMARY KEY,
            adl_min_tickets INTEGER DEFAULT 3,
            adtv_min_tickets INTEGER DEFAULT 5,
            updated_at TEXT,
            FOREIGN KEY (region_id) REFERENCES regions (id) ON DELETE CASCADE
        )
        """)

        # 5. System Settings
        c.execute("""
        CREATE TABLE IF NOT EXISTS system_settings (
            key TEXT PRIMARY KEY,
            value TEXT
        )
        """)

        # 6. Employee Directory (Center -> WhatsApp Team Mapping)
        c.execute("""
        CREATE TABLE IF NOT EXISTS employee_directory (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            region_id TEXT NOT NULL DEFAULT 'thrissur',
            emp_code TEXT DEFAULT '',
            emp_name TEXT NOT NULL,
            position TEXT DEFAULT '',
            phone TEXT DEFAULT '',
            email TEXT DEFAULT '',
            center_display_name TEXT NOT NULL,
            crm_name TEXT DEFAULT '',
            adl_center TEXT DEFAULT '',
            adtv_center TEXT DEFAULT '',
            prepaid_center TEXT DEFAULT '',
            is_active INTEGER DEFAULT 1,
            created_at TEXT,
            updated_at TEXT
        )
        """)

        # Seed default center-wise dispatch settings (non-destructive)
        for k, v in (
            ("center_dispatch_fiber_node", "1"),
            ("center_dispatch_crm_outage", "1"),
            ("center_dispatch_positions", "ACSO,Team Leader"),
        ):
            c.execute(
                "INSERT OR IGNORE INTO system_settings (key, value) VALUES (?, ?)",
                (k, v),
            )

        conn.commit()

        # Seed Default Region (non-destructive so local region edits survive git updates)
        now_str = datetime.now().isoformat()
        c.execute("""
        INSERT INTO regions (id, name, softcode_region, is_active, created_at, updated_at)
        VALUES (?, ?, ?, 1, ?, ?)
        ON CONFLICT(id) DO NOTHING
        """, (DEFAULT_REGION_ID, DEFAULT_REGION_NAME, TARGET_REGION, now_str, now_str))

        # Seed Default Thresholds
        c.execute("""
        INSERT INTO alert_thresholds (region_id, adl_min_tickets, adtv_min_tickets, updated_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(region_id) DO NOTHING
        """, (DEFAULT_REGION_ID, ADL_FIBER_NODE_THRESHOLD, ADTV_FIBER_NODE_THRESHOLD, now_str))

        # Seed Default Dispatch Rules (4 independent reports) if empty
        c.execute("SELECT COUNT(*) FROM dispatch_rules WHERE region_id = ?", (DEFAULT_REGION_ID,))
        if c.fetchone()[0] == 0:
            recipients_str = ", ".join(WHATSAPP_GROUPS)
            for r_name, r_type, r_desc in (
                ("ADL Pending Outage", "adl_outage", "ADL active/pending CRM outages"),
                ("ADTv Pending Outage", "adtv_outage", "ADTv active/pending CRM outages"),
                ("ADL Node Complaint Tracker", "adl_node_complaint", "ADL Fiber Nodes exceeding ticket threshold"),
                ("ADTv Node Complaint Tracker", "adtv_node_complaint", "ADTv Fiber Nodes exceeding ticket threshold"),
            ):
                c.execute("""
                INSERT INTO dispatch_rules (region_id, rule_name, report_type, target_recipients, description, dispatch_mode, is_enabled, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, 'group', 1, ?, ?)
                """, (DEFAULT_REGION_ID, r_name, r_type, recipients_str, r_desc, now_str, now_str))

        # Seed Default Schedules (4 independent reports) if empty
        c.execute("SELECT COUNT(*) FROM schedule_times WHERE region_id = ?", (DEFAULT_REGION_ID,))
        if c.fetchone()[0] == 0:
            for s_type, s_interval, s_label in (
                ("adl_outage", OUTAGE_REPORT_INTERVAL_HOURS * 60, "ADL Pending Outage"),
                ("adtv_outage", OUTAGE_REPORT_INTERVAL_HOURS * 60, "ADTv Pending Outage"),
                ("adl_node_complaint", FIBER_NODE_INTERVAL_MINUTES, "ADL Node Complaint Tracker"),
                ("adtv_node_complaint", FIBER_NODE_INTERVAL_MINUTES, "ADTv Node Complaint Tracker"),
            ):
                c.execute("""
                INSERT INTO schedule_times (region_id, report_type, interval_minutes, label, is_enabled, created_at)
                VALUES (?, ?, ?, ?, 1, ?)
                """, (DEFAULT_REGION_ID, s_type, s_interval, s_label, now_str))

        # Non-destructive migration from legacy 2-report rows -> 4 independent reports
        legacy_scheds = c.execute(
            "SELECT * FROM schedule_times WHERE report_type IN ('crm_outage', 'fiber_node_alert') ORDER BY id ASC"
        ).fetchall()
        for ls in legacy_scheds:
            ls_dict = dict(ls)
            reg = ls_dict["region_id"]
            if ls_dict["report_type"] == "crm_outage":
                targets = (("adl_outage", "ADL Pending Outage"), ("adtv_outage", "ADTv Pending Outage"))
            else:
                targets = (("adl_node_complaint", "ADL Node Complaint Tracker"), ("adtv_node_complaint", "ADTv Node Complaint Tracker"))

            for new_type, new_label in targets:
                exists = c.execute(
                    "SELECT COUNT(*) FROM schedule_times WHERE region_id = ? AND report_type = ?",
                    (reg, new_type),
                ).fetchone()[0]
                if exists == 0:
                    c.execute("""
                    INSERT INTO schedule_times (region_id, report_type, interval_minutes, label, is_enabled, start_time, end_time, last_run, last_status, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """, (
                        reg,
                        new_type,
                        ls_dict.get("interval_minutes", 45),
                        new_label,
                        ls_dict.get("is_enabled", 1),
                        ls_dict.get("start_time") or "00:00",
                        ls_dict.get("end_time") or "23:59",
                        ls_dict.get("last_run"),
                        ls_dict.get("last_status"),
                        ls_dict.get("created_at") or now_str,
                    ))
            c.execute("DELETE FROM schedule_times WHERE id = ?", (ls_dict["id"],))

        legacy_rules = c.execute(
            "SELECT * FROM dispatch_rules WHERE report_type IN ('crm_outage', 'fiber_node_alert') ORDER BY id ASC"
        ).fetchall()
        for lr in legacy_rules:
            lr_dict = dict(lr)
            reg = lr_dict["region_id"]
            if lr_dict["report_type"] == "crm_outage":
                targets = (("adl_outage", "ADL Pending Outage"), ("adtv_outage", "ADTv Pending Outage"))
            else:
                targets = (("adl_node_complaint", "ADL Node Complaint Tracker"), ("adtv_node_complaint", "ADTv Node Complaint Tracker"))

            for new_type, new_name in targets:
                exists = c.execute(
                    "SELECT COUNT(*) FROM dispatch_rules WHERE region_id = ? AND report_type = ?",
                    (reg, new_type),
                ).fetchone()[0]
                if exists == 0:
                    c.execute("""
                    INSERT INTO dispatch_rules (region_id, rule_name, report_type, target_recipients, description, dispatch_mode, is_enabled, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """, (
                        reg,
                        new_name,
                        new_type,
                        lr_dict.get("target_recipients") or ", ".join(WHATSAPP_GROUPS),
                        lr_dict.get("description") or "",
                        lr_dict.get("dispatch_mode") or "group",
                        lr_dict.get("is_enabled", 1),
                        lr_dict.get("created_at") or now_str,
                        now_str,
                    ))
            c.execute("DELETE FROM dispatch_rules WHERE id = ?", (lr_dict["id"],))

        need_dir_seed = (
            c.execute(
                "SELECT COUNT(*) FROM employee_directory WHERE region_id = ?",
                (DEFAULT_REGION_ID,),
            ).fetchone()[0] == 0
        )

        conn.commit()
        conn.close()

    # Auto-seed employee directory outside _DB_LOCK so lock is never re-acquired
    if need_dir_seed:
        candidate = _find_local_employee_directory_excel()
        if candidate is not None:
            try:
                import_employee_directory_from_excel(candidate, region_id=DEFAULT_REGION_ID)
            except Exception as seed_err:
                print(f"[DB Seed Notice] Could not auto-import {candidate.name}: {seed_err}")


# --- Regions ---

def get_all_regions() -> List[Dict[str, Any]]:
    with _DB_LOCK:
        conn = get_connection()
        rows = conn.execute("SELECT * FROM regions ORDER BY id ASC").fetchall()
        conn.close()
        return [dict(r) for r in rows]


def get_region_by_id(region_id: str) -> Optional[Dict[str, Any]]:
    with _DB_LOCK:
        conn = get_connection()
        row = conn.execute("SELECT * FROM regions WHERE id = ?", (region_id.lower().strip(),)).fetchone()
        conn.close()
        return dict(row) if row else None


# --- Thresholds ---

def get_thresholds(region_id: str = DEFAULT_REGION_ID) -> Dict[str, int]:
    with _DB_LOCK:
        conn = get_connection()
        row = conn.execute("SELECT adl_min_tickets, adtv_min_tickets FROM alert_thresholds WHERE region_id = ?", (region_id.lower().strip(),)).fetchone()
        conn.close()
        if row:
            return {
                "adl_min_tickets": int(row["adl_min_tickets"]),
                "adtv_min_tickets": int(row["adtv_min_tickets"]),
            }
        return {
            "adl_min_tickets": ADL_FIBER_NODE_THRESHOLD,
            "adtv_min_tickets": ADTV_FIBER_NODE_THRESHOLD,
        }


def update_thresholds(region_id: str, adl_min: int, adtv_min: int):
    with _DB_LOCK:
        conn = get_connection()
        now_str = datetime.now().isoformat()
        conn.execute("""
        INSERT INTO alert_thresholds (region_id, adl_min_tickets, adtv_min_tickets, updated_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(region_id) DO UPDATE SET
            adl_min_tickets = excluded.adl_min_tickets,
            adtv_min_tickets = excluded.adtv_min_tickets,
            updated_at = excluded.updated_at
        """, (region_id.lower().strip(), adl_min, adtv_min, now_str))
        conn.commit()
        conn.close()


# --- Dispatch Rules ---

def get_dispatch_rules(region_id: str = DEFAULT_REGION_ID, report_type: Optional[str] = None) -> List[Dict[str, Any]]:
    with _DB_LOCK:
        conn = get_connection()
        if report_type:
            rows = conn.execute(
                "SELECT * FROM dispatch_rules WHERE region_id = ? AND report_type = ? ORDER BY id ASC",
                (region_id.lower().strip(), report_type.strip()),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM dispatch_rules WHERE region_id = ? ORDER BY id ASC",
                (region_id.lower().strip(),),
            ).fetchall()
        conn.close()
        return [dict(r) for r in rows]


REPORT_TYPE_LABELS = {
    "adl_outage": "ADL Pending Outage",
    "adtv_outage": "ADTv Pending Outage",
    "adl_node_complaint": "ADL Node Complaint Tracker",
    "adtv_node_complaint": "ADTv Node Complaint Tracker",
    "fiber_node_alert": "Fiber Node Complaint Check",
    "crm_outage": "CRM pending Outages Report",
}


def _normalize_dispatch_mode(mode: Optional[str]) -> str:
    return "individual" if str(mode or "").strip().lower() == "individual" else "group"


def add_dispatch_rule(
    region_id: str,
    rule_name: str,
    report_type: str,
    target_recipients: str,
    description: str = "",
    dispatch_mode: str = "group",
) -> int:
    with _DB_LOCK:
        conn = get_connection()
        now_str = datetime.now().isoformat()
        cur = conn.cursor()
        cur.execute("""
        INSERT INTO dispatch_rules (region_id, rule_name, report_type, target_recipients, description, dispatch_mode, is_enabled, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?)
        """, (
            region_id.lower().strip(),
            rule_name.strip(),
            report_type.strip(),
            target_recipients.strip(),
            description.strip(),
            _normalize_dispatch_mode(dispatch_mode),
            now_str,
            now_str,
        ))
        rule_id = cur.lastrowid
        conn.commit()
        conn.close()
        return rule_id


def update_dispatch_rule(
    rule_id: int,
    rule_name: str,
    report_type: str,
    target_recipients: str,
    description: str = "",
    is_enabled: int = 1,
    dispatch_mode: Optional[str] = None,
):
    with _DB_LOCK:
        conn = get_connection()
        now_str = datetime.now().isoformat()
        if dispatch_mode is not None:
            conn.execute("""
            UPDATE dispatch_rules
            SET rule_name = ?, report_type = ?, target_recipients = ?, description = ?, dispatch_mode = ?, is_enabled = ?, updated_at = ?
            WHERE id = ?
            """, (
                rule_name.strip(),
                report_type.strip(),
                target_recipients.strip(),
                description.strip(),
                _normalize_dispatch_mode(dispatch_mode),
                is_enabled,
                now_str,
                rule_id,
            ))
        else:
            conn.execute("""
            UPDATE dispatch_rules
            SET rule_name = ?, report_type = ?, target_recipients = ?, description = ?, is_enabled = ?, updated_at = ?
            WHERE id = ?
            """, (rule_name.strip(), report_type.strip(), target_recipients.strip(), description.strip(), is_enabled, now_str, rule_id))
        conn.commit()
        conn.close()


def set_dispatch_rule_mode(rule_id: int, dispatch_mode: str) -> str:
    mode = _normalize_dispatch_mode(dispatch_mode)
    with _DB_LOCK:
        conn = get_connection()
        conn.execute(
            "UPDATE dispatch_rules SET dispatch_mode = ?, updated_at = ? WHERE id = ?",
            (mode, datetime.now().isoformat(), rule_id),
        )
        conn.commit()
        conn.close()
    return mode


def set_report_dispatch_mode(
    report_type: str,
    dispatch_mode: str,
    region_id: str = DEFAULT_REGION_ID,
) -> str:
    mode = _normalize_dispatch_mode(dispatch_mode)
    rtype = report_type.strip()
    reg = region_id.lower().strip()
    now_str = datetime.now().isoformat()
    with _DB_LOCK:
        conn = get_connection()
        cur = conn.execute(
            "UPDATE dispatch_rules SET dispatch_mode = ?, updated_at = ? WHERE region_id = ? AND report_type = ?",
            (mode, now_str, reg, rtype),
        )
        if cur.rowcount == 0:
            conn.execute("""
            INSERT INTO dispatch_rules (region_id, rule_name, report_type, target_recipients, description, dispatch_mode, is_enabled, created_at, updated_at)
            VALUES (?, ?, ?, ?, '', ?, 1, ?, ?)
            """, (reg, REPORT_TYPE_LABELS.get(rtype, rtype), rtype, ", ".join(WHATSAPP_GROUPS), mode, now_str, now_str))
        conn.commit()
        conn.close()
    return mode


def get_report_dispatch_config(
    report_type: str,
    region_id: str = DEFAULT_REGION_ID,
) -> Dict[str, Any]:
    """Resolves whether a report dispatches to configured WhatsApp group(s) or individually to center teams."""
    rules = get_dispatch_rules(region_id=region_id, report_type=report_type)
    enabled_rules = [r for r in rules if r.get("is_enabled", 1) == 1]
    group_targets: List[str] = []
    individual_enabled = False
    for r in enabled_rules:
        mode = _normalize_dispatch_mode(r.get("dispatch_mode"))
        if mode == "individual":
            individual_enabled = True
        else:
            for t in str(r.get("target_recipients", "")).split(","):
                clean_t = t.strip()
                if clean_t and clean_t not in group_targets:
                    group_targets.append(clean_t)
    return {
        "has_enabled_rules": len(enabled_rules) > 0,
        "group_targets": group_targets,
        "individual_enabled": individual_enabled,
        "dispatch_mode": "individual" if individual_enabled and not group_targets else ("individual" if any(_normalize_dispatch_mode(r.get("dispatch_mode")) == "individual" for r in rules) else "group"),
    }


def toggle_dispatch_rule(rule_id: int) -> int:
    with _DB_LOCK:
        conn = get_connection()
        cur = conn.cursor()
        cur.execute("SELECT is_enabled FROM dispatch_rules WHERE id = ?", (rule_id,))
        row = cur.fetchone()
        new_state = 0 if row and row[0] == 1 else 1
        now_str = datetime.now().isoformat()
        cur.execute("UPDATE dispatch_rules SET is_enabled = ?, updated_at = ? WHERE id = ?", (new_state, now_str, rule_id))
        conn.commit()
        conn.close()
        return new_state


def delete_dispatch_rule(rule_id: int):
    with _DB_LOCK:
        conn = get_connection()
        conn.execute("DELETE FROM dispatch_rules WHERE id = ?", (rule_id,))
        conn.commit()
        conn.close()


# --- Schedule Times / Intervals ---

def get_schedule_times(region_id: Optional[str] = None) -> List[Dict[str, Any]]:
    with _DB_LOCK:
        conn = get_connection()
        if region_id:
            rows = conn.execute("SELECT * FROM schedule_times WHERE region_id = ? ORDER BY id ASC", (region_id.lower().strip(),)).fetchall()
        else:
            rows = conn.execute("SELECT * FROM schedule_times ORDER BY id ASC").fetchall()
        conn.close()
        return [dict(r) for r in rows]


def add_schedule_time(
    region_id: str,
    report_type: str,
    interval_minutes: int,
    label: str,
    start_time: str = "00:00",
    end_time: str = "23:59",
    is_enabled: int = 1,
) -> int:
    with _DB_LOCK:
        conn = get_connection()
        now_str = datetime.now().isoformat()
        cur = conn.cursor()
        cur.execute("""
        INSERT INTO schedule_times (region_id, report_type, interval_minutes, label, start_time, end_time, is_enabled, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            region_id.lower().strip(),
            report_type.strip(),
            int(interval_minutes),
            label.strip(),
            start_time.strip() or "00:00",
            end_time.strip() or "23:59",
            1 if is_enabled else 0,
            now_str,
        ))
        sched_id = cur.lastrowid
        conn.commit()
        conn.close()
        return sched_id


def update_schedule_time(
    schedule_id: int,
    interval_minutes: int,
    label: str,
    report_type: Optional[str] = None,
    start_time: Optional[str] = None,
    end_time: Optional[str] = None,
    is_enabled: Optional[int] = None,
):
    with _DB_LOCK:
        conn = get_connection()
        fields = ["interval_minutes = ?", "label = ?"]
        params = [int(interval_minutes), label.strip()]

        if report_type is not None:
            fields.append("report_type = ?")
            params.append(report_type.strip())
        if start_time is not None:
            fields.append("start_time = ?")
            params.append(start_time.strip() or "00:00")
        if end_time is not None:
            fields.append("end_time = ?")
            params.append(end_time.strip() or "23:59")
        if is_enabled is not None:
            fields.append("is_enabled = ?")
            params.append(1 if is_enabled else 0)

        params.append(schedule_id)
        sql = f"UPDATE schedule_times SET {', '.join(fields)} WHERE id = ?"
        conn.execute(sql, tuple(params))
        conn.commit()
        conn.close()


def delete_schedule_time(schedule_id: int):
    with _DB_LOCK:
        conn = get_connection()
        conn.execute("DELETE FROM schedule_times WHERE id = ?", (schedule_id,))
        conn.commit()
        conn.close()



def update_schedule_last_run(schedule_id: int, status: str = "SUCCESS"):
    with _DB_LOCK:
        conn = get_connection()
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        conn.execute("""
        UPDATE schedule_times
        SET last_run = ?, last_status = ?
        WHERE id = ?
        """, (now_str, status, schedule_id))
        conn.commit()
        conn.close()


def toggle_schedule_time(schedule_id: int) -> int:
    with _DB_LOCK:
        conn = get_connection()
        cur = conn.cursor()
        cur.execute("SELECT is_enabled FROM schedule_times WHERE id = ?", (schedule_id,))
        row = cur.fetchone()
        new_state = 0 if row and row[0] == 1 else 1
        cur.execute("UPDATE schedule_times SET is_enabled = ? WHERE id = ?", (new_state, schedule_id))
        conn.commit()
        conn.close()
        return new_state


# --- System Settings ---

def get_setting(key: str, default: str = "") -> str:
    with _DB_LOCK:
        conn = get_connection()
        row = conn.execute("SELECT value FROM system_settings WHERE key = ?", (key,)).fetchone()
        conn.close()
        return row[0] if row else default


def set_setting(key: str, value: str):
    with _DB_LOCK:
        conn = get_connection()
        conn.execute("""
        INSERT INTO system_settings (key, value) VALUES (?, ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value
        """, (key, str(value)))
        conn.commit()
        conn.close()


# --- Employee Directory & Center-Wise Dispatch Routing ---

def _clean_excel_str(val: Any) -> str:
    if val is None:
        return ""
    try:
        import pandas as pd
        if pd.isna(val):
            return ""
    except Exception:
        pass
    s = str(val).strip()
    return "" if s.lower() == "nan" else s


def _clean_phone(val: Any) -> str:
    """Normalizes WhatsApp phone numbers (handles Excel float values like 9876543210.0)."""
    s = _clean_excel_str(val)
    if not s:
        return ""
    if s.endswith(".0") and s[:-2].isdigit():
        s = s[:-2]
    has_plus = s.startswith("+")
    digits = re.sub(r"\D", "", s)
    if not digits:
        return ""
    return f"+{digits}" if has_plus else digits


def _clean_code(val: Any) -> str:
    s = _clean_excel_str(val)
    if s.endswith(".0") and s[:-2].isdigit():
        return s[:-2]
    return s


def _normalize_center_token(val: Any) -> str:
    """Uppercases center name, removes codes like (HA01)/(JA02), and collapses whitespace."""
    s = _clean_excel_str(val)
    s = re.sub(r"\s*\([^)]*\)", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s.upper()


def _extract_center_aliases(entry: Dict[str, Any]) -> Set[str]:
    """Collects all normalized aliases across display/ADL/ADTv/Prepaid center columns."""
    aliases: Set[str] = set()
    for field in ("center_display_name", "adl_center", "adtv_center", "prepaid_center"):
        raw_val = _clean_excel_str(entry.get(field))
        if not raw_val:
            continue
        for part in raw_val.split(","):
            p = part.strip()
            if not p:
                continue
            aliases.add(re.sub(r"\s+", " ", p).upper())
            norm = _normalize_center_token(p)
            if norm:
                aliases.add(norm)
    return aliases


def get_center_dispatch_settings() -> Dict[str, Any]:
    return {
        "fiber_node_enabled": get_setting("center_dispatch_fiber_node", "1") == "1",
        "crm_outage_enabled": get_setting("center_dispatch_crm_outage", "1") == "1",
        "positions": get_setting("center_dispatch_positions", "ACSO,Team Leader") or "ACSO,Team Leader",
    }


def update_center_dispatch_settings(
    fiber_node_enabled: bool,
    crm_outage_enabled: bool,
    positions: str,
) -> Dict[str, Any]:
    set_setting("center_dispatch_fiber_node", "1" if fiber_node_enabled else "0")
    set_setting("center_dispatch_crm_outage", "1" if crm_outage_enabled else "0")
    clean_pos = ",".join(p.strip() for p in str(positions or "").split(",") if p.strip()) or "ACSO,Team Leader"
    set_setting("center_dispatch_positions", clean_pos)
    return get_center_dispatch_settings()


def get_employee_directory(
    region_id: str = DEFAULT_REGION_ID,
    active_only: bool = False,
) -> List[Dict[str, Any]]:
    with _DB_LOCK:
        conn = get_connection()
        if active_only:
            rows = conn.execute(
                "SELECT * FROM employee_directory WHERE region_id = ? AND is_active = 1 ORDER BY center_display_name ASC, position ASC, emp_name ASC",
                (region_id.lower().strip(),),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM employee_directory WHERE region_id = ? ORDER BY center_display_name ASC, position ASC, emp_name ASC",
                (region_id.lower().strip(),),
            ).fetchall()
        conn.close()
        return [dict(r) for r in rows]


def add_employee_entry(data: Dict[str, Any], region_id: str = DEFAULT_REGION_ID) -> int:
    with _DB_LOCK:
        conn = get_connection()
        now_str = datetime.now().isoformat()
        cur = conn.cursor()
        cur.execute("""
        INSERT INTO employee_directory (
            region_id, emp_code, emp_name, position, phone, email,
            center_display_name, crm_name, adl_center, adtv_center, prepaid_center,
            is_active, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            region_id.lower().strip(),
            _clean_code(data.get("emp_code")),
            _clean_excel_str(data.get("emp_name")),
            _clean_excel_str(data.get("position")),
            _clean_phone(data.get("phone")),
            _clean_excel_str(data.get("email")),
            _clean_excel_str(data.get("center_display_name")),
            _clean_excel_str(data.get("crm_name")),
            _clean_excel_str(data.get("adl_center")),
            _clean_excel_str(data.get("adtv_center")),
            _clean_excel_str(data.get("prepaid_center")),
            1 if data.get("is_active", 1) else 0,
            now_str,
            now_str,
        ))
        entry_id = cur.lastrowid
        conn.commit()
        conn.close()
        return entry_id


def update_employee_entry(entry_id: int, data: Dict[str, Any]) -> bool:
    with _DB_LOCK:
        conn = get_connection()
        now_str = datetime.now().isoformat()
        cur = conn.execute("""
        UPDATE employee_directory
        SET emp_code = ?, emp_name = ?, position = ?, phone = ?, email = ?,
            center_display_name = ?, crm_name = ?, adl_center = ?, adtv_center = ?,
            prepaid_center = ?, is_active = ?, updated_at = ?
        WHERE id = ?
        """, (
            _clean_code(data.get("emp_code")),
            _clean_excel_str(data.get("emp_name")),
            _clean_excel_str(data.get("position")),
            _clean_phone(data.get("phone")),
            _clean_excel_str(data.get("email")),
            _clean_excel_str(data.get("center_display_name")),
            _clean_excel_str(data.get("crm_name")),
            _clean_excel_str(data.get("adl_center")),
            _clean_excel_str(data.get("adtv_center")),
            _clean_excel_str(data.get("prepaid_center")),
            1 if data.get("is_active", 1) else 0,
            now_str,
            entry_id,
        ))
        updated = cur.rowcount > 0
        conn.commit()
        conn.close()
        return updated


def toggle_employee_entry(entry_id: int) -> int:
    with _DB_LOCK:
        conn = get_connection()
        cur = conn.cursor()
        row = cur.execute("SELECT is_active FROM employee_directory WHERE id = ?", (entry_id,)).fetchone()
        if not row:
            conn.close()
            return 0
        new_state = 0 if row[0] == 1 else 1
        cur.execute(
            "UPDATE employee_directory SET is_active = ?, updated_at = ? WHERE id = ?",
            (new_state, datetime.now().isoformat(), entry_id),
        )
        conn.commit()
        conn.close()
        return new_state


def delete_employee_entry(entry_id: int):
    with _DB_LOCK:
        conn = get_connection()
        conn.execute("DELETE FROM employee_directory WHERE id = ?", (entry_id,))
        conn.commit()
        conn.close()


def replace_employee_directory(rows: List[Dict[str, Any]], region_id: str = DEFAULT_REGION_ID) -> int:
    with _DB_LOCK:
        conn = get_connection()
        reg = region_id.lower().strip()
        now_str = datetime.now().isoformat()
        conn.execute("DELETE FROM employee_directory WHERE region_id = ?", (reg,))
        inserted = 0
        for row in rows:
            emp_name = _clean_excel_str(row.get("emp_name"))
            center_name = _clean_excel_str(row.get("center_display_name"))
            if not emp_name or not center_name:
                continue
            conn.execute("""
            INSERT INTO employee_directory (
                region_id, emp_code, emp_name, position, phone, email,
                center_display_name, crm_name, adl_center, adtv_center, prepaid_center,
                is_active, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
            """, (
                reg,
                _clean_code(row.get("emp_code")),
                emp_name,
                _clean_excel_str(row.get("position")),
                _clean_phone(row.get("phone")),
                _clean_excel_str(row.get("email")),
                center_name,
                _clean_excel_str(row.get("crm_name")),
                _clean_excel_str(row.get("adl_center")),
                _clean_excel_str(row.get("adtv_center")),
                _clean_excel_str(row.get("prepaid_center")),
                now_str,
                now_str,
            ))
            inserted += 1
        conn.commit()
        conn.close()
        return inserted


def import_employee_directory_from_excel(
    xlsx_source: Any,
    region_id: str = DEFAULT_REGION_ID,
) -> Dict[str, Any]:
    """
    Imports an Employee Directory workbook using the exact column structure from Daily Work Flow:
    Emp Code, Employee Display name, Position, Phone Number, Gmail, Center Display name,
    Name in Postpaid CRM, Center Name in Postpaid ADL, Center Name in Postpaid ADTv, Center name in Prepaid.
    """
    import pandas as pd

    df = pd.read_excel(xlsx_source)
    col_map = {str(c).strip().lower(): c for c in df.columns}

    def pick(row: Any, *candidates: str) -> Any:
        for cand in candidates:
            orig = col_map.get(cand.lower())
            if orig is not None:
                return row.get(orig)
        return ""

    parsed_rows: List[Dict[str, Any]] = []
    centers_seen: Set[str] = set()
    for _, r in df.iterrows():
        emp_name = _clean_excel_str(pick(r, "Employee Display name", "Employee Name", "emp_name"))
        center_name = _clean_excel_str(pick(r, "Center Display name", "Center", "center_display_name"))
        if not emp_name or not center_name:
            continue
        centers_seen.add(center_name)
        parsed_rows.append({
            "emp_code": pick(r, "Emp Code", "emp_code"),
            "emp_name": emp_name,
            "position": pick(r, "Position", "position"),
            "phone": pick(r, "Phone Number", "Phone", "WhatsApp Number", "phone"),
            "email": pick(r, "Gmail", "Email", "email"),
            "center_display_name": center_name,
            "crm_name": pick(r, "Name in Postpaid CRM", "crm_name"),
            "adl_center": pick(r, "Center Name in Postpaid ADL", "adl_center"),
            "adtv_center": pick(r, "Center Name in Postpaid ADTv", "adtv_center"),
            "prepaid_center": pick(r, "Center name in Prepaid", "prepaid_center"),
        })

    imported = replace_employee_directory(parsed_rows, region_id=region_id)
    return {"imported": imported, "centers": len(centers_seen)}


def get_recipients_for_center(
    center_names: List[str],
    region_id: str = DEFAULT_REGION_ID,
) -> List[Dict[str, Any]]:
    """
    Resolves all active directory contacts whose center aliases match any name in center_names
    and whose position is enabled in center_dispatch_positions.
    """
    query_tokens: Set[str] = set()
    for cname in center_names:
        raw = _clean_excel_str(cname)
        if not raw or raw in ("-", "UNKNOWN"):
            continue
        query_tokens.add(re.sub(r"\s+", " ", raw).upper())
        norm = _normalize_center_token(raw)
        if norm and norm != "UNKNOWN":
            query_tokens.add(norm)

    if not query_tokens:
        return []

    settings = get_center_dispatch_settings()
    pos_raw = str(settings.get("positions", "")).strip()
    allowed_positions = [p.strip().lower() for p in pos_raw.split(",") if p.strip()]
    allow_all_positions = (not allowed_positions) or ("all" in allowed_positions)

    employees = get_employee_directory(region_id=region_id, active_only=True)
    matched: List[Dict[str, Any]] = []
    for emp in employees:
        phone = _clean_phone(emp.get("phone"))
        if not phone:
            continue
        emp_pos = _clean_excel_str(emp.get("position")).lower()
        if not allow_all_positions and emp_pos not in allowed_positions:
            continue
        aliases = _extract_center_aliases(emp)
        if aliases & query_tokens:
            emp_copy = dict(emp)
            emp_copy["phone"] = phone
            matched.append(emp_copy)
    return matched


# Auto-initialize database on first import
try:
    init_db()
except Exception:
    pass

