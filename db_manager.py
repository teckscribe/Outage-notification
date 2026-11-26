"""
SQLite database manager for Outage Alert & Notification System.
Handles:
- Regions
- Dispatch routing rules (targets per alert type)
- Schedules (45-min Fiber Node, 4-hr CRM Outages)
- Configurable thresholds (ADL >= 3, ADTv >= 5)
- System settings & state persistence
"""

import sqlite3
import threading
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from config import (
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
            is_enabled INTEGER DEFAULT 1,
            created_at TEXT,
            updated_at TEXT,
            FOREIGN KEY (region_id) REFERENCES regions (id) ON DELETE CASCADE
        )
        """)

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

        conn.commit()

        # Seed Default Region
        now_str = datetime.now().isoformat()
        c.execute("""
        INSERT INTO regions (id, name, softcode_region, is_active, created_at, updated_at)
        VALUES (?, ?, ?, 1, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            name = excluded.name,
            softcode_region = excluded.softcode_region,
            updated_at = excluded.updated_at
        """, (DEFAULT_REGION_ID, DEFAULT_REGION_NAME, TARGET_REGION, now_str, now_str))

        # Seed Default Thresholds
        c.execute("""
        INSERT INTO alert_thresholds (region_id, adl_min_tickets, adtv_min_tickets, updated_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(region_id) DO NOTHING
        """, (DEFAULT_REGION_ID, ADL_FIBER_NODE_THRESHOLD, ADTV_FIBER_NODE_THRESHOLD, now_str))

        # Seed Default Dispatch Rules if empty
        c.execute("SELECT COUNT(*) FROM dispatch_rules WHERE region_id = ?", (DEFAULT_REGION_ID,))
        if c.fetchone()[0] == 0:
            recipients_str = ", ".join(WHATSAPP_GROUPS)
            c.execute("""
            INSERT INTO dispatch_rules (region_id, rule_name, report_type, target_recipients, description, is_enabled, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, 1, ?, ?)
            """, (DEFAULT_REGION_ID, "Fiber Node Complaint Check", "fiber_node_alert", recipients_str, "Alerts when ADL >= 3 or ADTv >= 5 on any Fiber Node", now_str, now_str))

            c.execute("""
            INSERT INTO dispatch_rules (region_id, rule_name, report_type, target_recipients, description, is_enabled, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, 1, ?, ?)
            """, (DEFAULT_REGION_ID, "CRM pending Outages Report", "crm_outage", recipients_str, "Summary of active/pending CRM outages across ADL & ADTv", now_str, now_str))

        # Seed Default Schedules if empty
        c.execute("SELECT COUNT(*) FROM schedule_times WHERE region_id = ?", (DEFAULT_REGION_ID,))
        if c.fetchone()[0] == 0:
            c.execute("""
            INSERT INTO schedule_times (region_id, report_type, interval_minutes, label, is_enabled, created_at)
            VALUES (?, ?, ?, ?, 1, ?)
            """, (DEFAULT_REGION_ID, "fiber_node_alert", FIBER_NODE_INTERVAL_MINUTES, "Fiber Node Complaint Check", now_str))

            c.execute("""
            INSERT INTO schedule_times (region_id, report_type, interval_minutes, label, is_enabled, created_at)
            VALUES (?, ?, ?, ?, 1, ?)
            """, (DEFAULT_REGION_ID, "crm_outage", OUTAGE_REPORT_INTERVAL_HOURS * 60, "CRM pending Outages Report", now_str))

        # Automatically migrate/rename existing schedule labels and rule names
        c.execute("""
        UPDATE schedule_times 
        SET label = 'Fiber Node Complaint Check' 
        WHERE label IN ('45-Minute Fiber Node Complaint Check', 'Fiber Node Outage Alert')
        """)
        c.execute("""
        UPDATE schedule_times 
        SET label = 'CRM pending Outages Report' 
        WHERE label IN ('4-Hour CRM Outages Report', '4-hour CRM Pending Outages Report')
        """)
        c.execute("""
        UPDATE dispatch_rules 
        SET rule_name = 'Fiber Node Complaint Check' 
        WHERE rule_name IN ('45-min Fiber Node Outage Alert', '45-Minute Fiber Node Outage Alert')
        """)
        c.execute("""
        UPDATE dispatch_rules 
        SET rule_name = 'CRM pending Outages Report' 
        WHERE rule_name IN ('4-hour CRM Pending Outages Report', '4-Hour CRM Outages Report')
        """)

        conn.commit()
        conn.close()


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


def add_dispatch_rule(region_id: str, rule_name: str, report_type: str, target_recipients: str, description: str = "") -> int:
    with _DB_LOCK:
        conn = get_connection()
        now_str = datetime.now().isoformat()
        cur = conn.cursor()
        cur.execute("""
        INSERT INTO dispatch_rules (region_id, rule_name, report_type, target_recipients, description, is_enabled, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, 1, ?, ?)
        """, (region_id.lower().strip(), rule_name.strip(), report_type.strip(), target_recipients.strip(), description.strip(), now_str, now_str))
        rule_id = cur.lastrowid
        conn.commit()
        conn.close()
        return rule_id


def update_dispatch_rule(rule_id: int, rule_name: str, report_type: str, target_recipients: str, description: str = "", is_enabled: int = 1):
    with _DB_LOCK:
        conn = get_connection()
        now_str = datetime.now().isoformat()
        conn.execute("""
        UPDATE dispatch_rules
        SET rule_name = ?, report_type = ?, target_recipients = ?, description = ?, is_enabled = ?, updated_at = ?
        WHERE id = ?
        """, (rule_name.strip(), report_type.strip(), target_recipients.strip(), description.strip(), is_enabled, now_str, rule_id))
        conn.commit()
        conn.close()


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


# Auto-initialize database on first import
try:
    init_db()
except Exception:
    pass

