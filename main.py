"""
main.py
=======
CLI entrypoint for Asianet Outage Alert System.
Usage:
  python main.py --server           # Starts Web Operations Portal on port 8301
  python main.py --run-fn-now       # Executes 45-min Fiber Node Outage check & dispatch immediately
  python main.py --run-outage-now   # Executes 4-hour CRM Outage report & dispatch immediately
"""

import argparse
import sys
import uvicorn

import db_manager
import logger_setup
from config import PORT
from crm_outage_engine import execute_crm_outages_cycle
from fiber_node_engine import execute_fiber_node_alert_cycle


def main():
    logger_setup.init_logging()
    db_manager.init_db()

    parser = argparse.ArgumentParser(description="Asianet Outage Alert & Notification System")
    parser.add_argument("--server", action="store_true", help="Launch FastAPI web portal and 24/7 background scheduler")
    parser.add_argument("--run-fn-now", action="store_true", help="Run 45-min Fiber Node Outage check and dispatch now")
    parser.add_argument("--run-outage-now", action="store_true", help="Run 4-hour CRM Outage report and dispatch now")
    parser.add_argument("--no-send", action="store_true", help="Skip sending to WhatsApp (generate image & text only)")

    args = parser.parse_args()

    if args.run_fn_now:
        send_wa = not args.no_send
        print(f"[CLI] Executing Fiber Node Outage Cycle (Send WhatsApp: {send_wa})...")
        execute_fiber_node_alert_cycle(download_fresh=True, send_whatsapp=send_wa)
    elif args.run_outage_now:
        send_wa = not args.no_send
        print(f"[CLI] Executing CRM Outage Report Cycle (Send WhatsApp: {send_wa})...")
        execute_crm_outages_cycle(download_fresh=True, send_whatsapp=send_wa)
    else:
        # Default: Start web server
        print(f"[CLI] Launching Web Operations Portal on port {PORT}...")
        uvicorn.run("web_server:app", host="0.0.0.0", port=PORT, reload=False)


if __name__ == "__main__":
    main()
