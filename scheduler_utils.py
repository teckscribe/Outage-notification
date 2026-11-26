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
