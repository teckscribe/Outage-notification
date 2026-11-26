"""
scheduler_utils.py
==================
Time and interval helpers for the 24/7 Outage Alert Scheduler.
"""

from datetime import datetime, timedelta
from typing import Any, Dict, Optional


def is_interval_due(
    last_run_str: Optional[str],
    interval_minutes: int,
    now: Optional[datetime] = None,
) -> bool:
    """
    Returns True if interval_minutes have elapsed since last_run_str,
    or if last_run_str is empty/None.
    """
    if interval_minutes <= 0:
        return False

    if not last_run_str or not str(last_run_str).strip():
        return True

    now_dt = now or datetime.now()
    clean_str = str(last_run_str).strip()

    parsed_dt = None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            parsed_dt = datetime.strptime(clean_str, fmt)
            break
        except ValueError:
            continue

    if not parsed_dt:
        return True

    elapsed = now_dt - parsed_dt
    return elapsed >= timedelta(minutes=interval_minutes)


def is_time_within_window(
    start_time: Optional[str],
    end_time: Optional[str],
    now: Optional[datetime] = None,
) -> bool:
    """
    Returns True if current time is between start_time (HH:MM) and end_time (HH:MM).
    If start_time or end_time are missing or default (00:00 - 23:59), returns True (runs 24/7).
    Handles overnight ranges (e.g. 22:00 to 06:00).
    """
    if not start_time or not end_time:
        return True

    st = str(start_time).strip()
    et = str(end_time).strip()

    if not st or not et:
        return True

    # Normalize format e.g. "8:00" -> "08:00"
    if len(st) == 4 and st[1] == ":":
        st = "0" + st
    if len(et) == 4 and et[1] == ":":
        et = "0" + et

    if (st == "00:00" and et in ("23:59", "24:00")) or (st == et):
        return True

    now_dt = now or datetime.now()
    cur_str = now_dt.strftime("%H:%M")

    # Daytime window: e.g. 08:00 to 22:00
    if st <= et:
        return st <= cur_str <= et

    # Overnight window: e.g. 22:00 to 06:00
    return cur_str >= st or cur_str <= et

