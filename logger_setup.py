"""
Centralized logging system for Outage Alert & Notification System.
- Intercepts stdout and stderr.
- Writes to both console and dated daily log files (logs/running_YYYY-MM-DD.log).
- Error outputs are also mirrored to logs/error_YYYY-MM-DD.log.
- 3-day retention policy with automatic daily cleanup.
"""

import os
import sys
import threading
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

from config import LOGS_DIR

_LOG_LOCK = threading.Lock()
_ORIGINAL_STDOUT = sys.stdout
_ORIGINAL_STDERR = sys.stderr
_INITIALIZED = False


def get_today_log_path(error: bool = False) -> Path:
    prefix = "error" if error else "running"
    date_str = datetime.now().strftime("%Y-%m-%d")
    return LOGS_DIR / f"{prefix}_{date_str}.log"


def cleanup_old_logs(retention_days: int = 3) -> int:
    """Scans LOGS_DIR and deletes log files older than retention_days (default 3 days)."""
    if not LOGS_DIR.exists():
        return 0
    cutoff = datetime.now() - timedelta(days=retention_days)
    deleted_count = 0
    with _LOG_LOCK:
        for f in LOGS_DIR.glob("*.log"):
            try:
                name_parts = f.stem.split("_")
                if len(name_parts) >= 2:
                    date_part = name_parts[1]
                    file_date = datetime.strptime(date_part, "%Y-%m-%d")
                    if file_date < cutoff:
                        f.unlink()
                        deleted_count += 1
                        _ORIGINAL_STDOUT.write(f"[Log Cleaner] Purged old log file: {f.name}\n")
                        _ORIGINAL_STDOUT.flush()
            except Exception:
                pass
    return deleted_count


class DualLogStream:
    def __init__(self, original_stream, is_error: bool = False):
        self.original_stream = original_stream
        self.is_error = is_error

    def write(self, message):
        try:
            self.original_stream.write(message)
            self.original_stream.flush()
        except Exception:
            pass

        if not message:
            return

        with _LOG_LOCK:
            try:
                log_file = get_today_log_path(error=False)
                with open(log_file, "a", encoding="utf-8", errors="replace") as f:
                    f.write(message)
            except Exception:
                pass

            if self.is_error:
                try:
                    err_file = get_today_log_path(error=True)
                    with open(err_file, "a", encoding="utf-8", errors="replace") as f:
                        f.write(message)
                except Exception:
                    pass

    def flush(self):
        try:
            self.original_stream.flush()
        except Exception:
            pass

    def isatty(self):
        return getattr(self.original_stream, "isatty", lambda: False)()

    def fileno(self):
        return self.original_stream.fileno()

    def __getattr__(self, name):
        return getattr(self.original_stream, name)


def init_logging():
    global _INITIALIZED
    if _INITIALIZED:
        return
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    cleanup_old_logs(retention_days=3)

    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    sys.stdout = DualLogStream(_ORIGINAL_STDOUT, is_error=False)
    sys.stderr = DualLogStream(_ORIGINAL_STDERR, is_error=True)
    _INITIALIZED = True
    print(f"[Logging] System logger active. Daily logs directory: {LOGS_DIR}")


def get_log_files() -> List[Dict[str, Any]]:
    if not LOGS_DIR.exists():
        return []
    logs = []
    with _LOG_LOCK:
        for f in sorted(LOGS_DIR.glob("*.log"), reverse=True):
            try:
                stat = f.stat()
                logs.append({
                    "filename": f.name,
                    "size_bytes": stat.st_size,
                    "size_formatted": f"{stat.st_size / 1024:.1f} KB",
                    "modified_at": datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
                    "type": "error" if f.name.startswith("error") else "running",
                })
            except Exception:
                pass
    return logs


def read_log_file(filename: Optional[str] = None, max_lines: int = 250) -> Dict[str, Any]:
    if not filename:
        target = get_today_log_path(error=False)
    else:
        safe_name = os.path.basename(filename)
        target = LOGS_DIR / safe_name

    if not target.exists():
        return {
            "filename": target.name,
            "lines": ["--- No log file found for this selection ---"],
            "total_lines": 0,
        }

    with _LOG_LOCK:
        try:
            with open(target, "r", encoding="utf-8", errors="replace") as f:
                all_lines = f.readlines()
            tail_lines = all_lines[-max_lines:] if len(all_lines) > max_lines else all_lines
            return {
                "filename": target.name,
                "lines": [l.rstrip("\r\n") for l in tail_lines],
                "total_lines": len(all_lines),
            }
        except Exception as e:
            return {
                "filename": target.name,
                "lines": [f"Error reading log file: {e}"],
                "total_lines": 0,
            }
