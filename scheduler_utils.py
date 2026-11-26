"""
scheduler_utils.py
==================
Time and interval helpers for the 24/7 Outage Alert Scheduler.
"""

from datetime import datetime, timedelta
from typing import Any, Dict, Optional, Tuple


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


def _parse_hhmm(time_str: str) -> Optional[Tuple[int, int]]:
    """Parses 'H:MM', 'HH:MM', or 'HH:MM:SS' (and '24:00') into (hour, minute)."""
    parts = time_str.strip().split(":")
    if len(parts) < 2:
        return None
    try:
        hour = int(parts[0])
        minute = int(parts[1])
    except ValueError:
        return None
    if hour == 24 and minute == 0:
        return (24, 0)
    if 0 <= hour <= 23 and 0 <= minute <= 59:
        return (hour, minute)
    return None


def is_time_within_window(
    start_time: Optional[str],
    end_time: Optional[str],
    now: Optional[datetime] = None,
) -> bool:
    """
    Returns True if current time is strictly inside [start_time, end_time).
    - Guarantees NO report is triggered at or after end_time (e.g. 22:00:00+ is blocked when end_time is 22:00).
    - If start_time or end_time are missing or default (00:00 - 23:59 / 24:00), returns True (runs 24/7).
    - Handles overnight ranges (e.g. 22:00 to 06:00).
    """
    if not start_time or not end_time:
        return True

    st = str(start_time).strip()
    et = str(end_time).strip()

    if not st or not et:
        return True

    st_hm = _parse_hhmm(st)
    et_hm = _parse_hhmm(et)
    if st_hm is None or et_hm is None:
        return True

    # 24/7 sentinel windows
    if (st_hm == (0, 0) and et_hm in ((23, 59), (24, 0))) or (st_hm == et_hm):
        return True

    now_dt = now or datetime.now()
    cur_sec = now_dt.hour * 3600 + now_dt.minute * 60 + now_dt.second
    start_sec = st_hm[0] * 3600 + st_hm[1] * 60
    # Treat 23:59 as end-of-day (24:00:00) so e.g. 06:00 - 23:59 covers the full day
    end_sec = 24 * 3600 if et_hm in ((23, 59), (24, 0)) else (et_hm[0] * 3600 + et_hm[1] * 60)

    # Daytime window: e.g. 06:00 to 22:00 -> active [06:00:00, 22:00:00), strictly blocked from 22:00:00 onward
    if start_sec < end_sec:
        return start_sec <= cur_sec < end_sec

    # Overnight window: e.g. 22:00 to 06:00 -> active [22:00:00, 24:00:00) U [00:00:00, 06:00:00)
    return cur_sec >= start_sec or cur_sec < end_sec

