"""
crm_outage_engine.py
====================
Core Processing & Graphic Report Engine for CRM Pending Outages.

Operational Logic:
- Downloads/reads latest ADL (RFCRM017) and ADTv (RFCRM018) Outages from Softcode CRM.
- Filters active / pending outages (excluding closed ones).
- Compiles outage details: Outage ID, Nodes, Location/Center, Logged Time,
  Expected Restoration Time, Affected Tickets/Subscribers.
- Renders ultra-sharp Retina JPEG card (output/CRM_Pending_Outages_Report.jpg).
- Formats structured WhatsApp text summary.
- Dispatches via WhatsApp Web to configured recipient groups every 4 hours.
"""

import html
import os
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd
from playwright.sync_api import sync_playwright

import db_manager
from config import (
    CRM_OUTAGE_ALERT_IMAGE_PATH,
    DEFAULT_REGION_ID,
    DEFAULT_REGION_NAME,
    OUTPUT_DIR,
    TARGET_REGION,
)
from crm_downloader import download_pending_outages, get_latest_local_outages
from whatsapp_sender import flash_report_image


def analyze_crm_outages(
    df_adl_outages: pd.DataFrame,
    df_adtv_outages: pd.DataFrame,
) -> Dict[str, Any]:
    """Cleans and filters active pending outages across ADL and ADTv."""
    df_adl = df_adl_outages.copy()
    df_adtv = df_adtv_outages.copy()

    df_adl.columns = [str(c).strip().upper() for c in df_adl.columns]
    df_adtv.columns = [str(c).strip().upper() for c in df_adtv.columns]

    active_adl = []
    active_adtv = []

    # 1. Process ADL Outages
    if len(df_adl) > 0 and "STATUS" in df_adl.columns:
        # Filter pending/open outages
        for _, r in df_adl.iterrows():
            status = str(r.get("STATUS", "")).strip()
            if status.lower() in ("closed", "resolved"):
                continue

            outage_id = str(r.get("ID", "")).strip()
            node_name = str(r.get("FIBRENODENAME", "")).strip()
            center = str(r.get("CENTER", r.get("AREA", "-"))).strip()
            location = str(r.get("LOCATION", "-")).strip()
            prob_type = str(r.get("PROBLEMTYPE", "Network Issue")).strip()
            login_time = str(r.get("LOGINTIME", "-")).strip()
            restoration = str(r.get("PROBABLERESTORATION", "-")).strip()
            child_count = r.get("NOOFCHILD", 0)
            try:
                child_count = int(float(child_count))
            except Exception:
                child_count = 0

            active_adl.append({
                "service": "ADL Broadband",
                "id": outage_id,
                "node": node_name or "-",
                "center": center,
                "location": location,
                "problem": prob_type,
                "login_time": login_time,
                "restoration": restoration,
                "affected_count": child_count,
                "status": status or "Pending",
            })

    # 2. Process ADTv Outages
    if len(df_adtv) > 0 and "STATUS" in df_adtv.columns:
        for _, r in df_adtv.iterrows():
            status = str(r.get("STATUS", "")).strip()
            if status.lower() in ("closed", "resolved"):
                continue

            outage_id = str(r.get("ID", "")).strip()
            node_name = str(r.get("FIBRENODENAME", "")).strip()
            area = str(r.get("AREA", "-")).strip()
            location = str(r.get("LOCATION", "-")).strip()
            prob_type = str(r.get("PROBLEMTYPE", "Network Issue")).strip()
            login_time = str(r.get("LOGINTIME", "-")).strip()
            restoration = str(r.get("PROBABLERESTORATION", "-")).strip()
            child_count = r.get("NOOFCHILD", 0)
            try:
                child_count = int(float(child_count))
            except Exception:
                child_count = 0

            active_adtv.append({
                "service": "ADTv Digital TV",
                "id": outage_id,
                "node": node_name or "-",
                "center": area,
                "location": location,
                "problem": prob_type,
                "login_time": login_time,
                "restoration": restoration,
                "affected_count": child_count,
                "status": status or "Pending",
            })

    return {
        "adl_outages": active_adl,
        "adtv_outages": active_adtv,
        "total_adl": len(active_adl),
        "total_adtv": len(active_adtv),
        "total_outages": len(active_adl) + len(active_adtv),
    }


def format_crm_outages_whatsapp_message(
    analysis: Dict[str, Any],
    region_name: str = DEFAULT_REGION_NAME,
) -> str:
    """Builds a structured WhatsApp text notification for CRM pending outages."""
    now_str = datetime.now().strftime("%d-%b-%Y %I:%M %p")
    total_outages = analysis["total_outages"]

    lines = [
        "⚡ *ASIANET CRM PENDING OUTAGES REPORT* ⚡",
        f"📍 *Region:* {region_name} | ⏰ *Time:* {now_str}",
        "────────────────────────────",
    ]

    if total_outages == 0:
        lines.append("✅ *STATUS: NO PENDING OUTAGES IN CRM*")
        lines.append("No active or pending outages reported in CRM.")
        return "\n".join(lines)

    lines.append(f"⚠️ *TOTAL PENDING OUTAGES:* {total_outages}\n")

    # ADL
    if analysis["adl_outages"]:
        lines.append(f"🔴 *ADL BROADBAND OUTAGES ({len(analysis['adl_outages'])}):*")
        for idx, o in enumerate(analysis["adl_outages"], 1):
            lines.append(f"{idx}. *Outage #{o['id']}* ({o['status']})")
            lines.append(f"   Center: {o['center']} | Location: {o['location']}")
            lines.append(f"   Node(s): `{o['node'][:60]}`")
            lines.append(f"   Reason: {o['problem']}")
            lines.append(f"   Logged: {o['login_time']} | ETA: {o['restoration']}")
            lines.append(f"   Affected Tickets: *{o['affected_count']}*\n")

    # ADTv
    if analysis["adtv_outages"]:
        lines.append(f"🔵 *ADTV DIGITAL TV OUTAGES ({len(analysis['adtv_outages'])}):*")
        for idx, o in enumerate(analysis["adtv_outages"], 1):
            lines.append(f"{idx}. *Outage #{o['id']}* ({o['status']})")
            lines.append(f"   Area: {o['center']} | Location: {o['location']}")
            lines.append(f"   Node(s): `{o['node'][:60]}`")
            lines.append(f"   Reason: {o['problem']}")
            lines.append(f"   Logged: {o['login_time']} | ETA: {o['restoration']}")
            lines.append(f"   Affected Tickets: *{o['affected_count']}*\n")

    lines.append("────────────────────────────")
    lines.append("🤖 _Automated 4-Hour CRM Outages Operations Dispatcher_")
    return "\n".join(lines)


def render_crm_outages_report_image(
    analysis: Dict[str, Any],
    region_name: str = DEFAULT_REGION_NAME,
    dest_path: Optional[Path] = None,
) -> Path:
    """Renders pixel-perfect High-DPI Retina JPEG card using Playwright."""
    dest = dest_path or CRM_OUTAGE_ALERT_IMAGE_PATH
    dest.parent.mkdir(parents=True, exist_ok=True)
    now_str = datetime.now().strftime("%d-%b-%Y %I:%M %p")

    adl_outages = analysis["adl_outages"]
    adtv_outages = analysis["adtv_outages"]
    total_outages = analysis["total_outages"]

    rows_html = ""
    row_num = 1

    for o in adl_outages:
        node_display = html.escape(o['node'][:70]) + ("..." if len(o['node']) > 70 else "")
        rows_html += f"""
        <tr class="row-adl">
            <td class="col-num">{row_num}</td>
            <td class="col-service service-adl">ADL Broadband</td>
            <td class="col-id"><strong>#{html.escape(o['id'])}</strong></td>
            <td class="col-center">{html.escape(o['center'])}</td>
            <td class="col-node">{node_display}</td>
            <td class="col-problem">{html.escape(o['problem'])}</td>
            <td class="col-time">{html.escape(o['login_time'])}</td>
            <td class="col-eta">{html.escape(o['restoration'])}</td>
            <td class="col-affected text-center"><strong>{o['affected_count']}</strong></td>
            <td class="col-status text-center"><span class="badge badge-pending">{html.escape(o['status'])}</span></td>
        </tr>
        """
        row_num += 1

    for o in adtv_outages:
        node_display = html.escape(o['node'][:70]) + ("..." if len(o['node']) > 70 else "")
        rows_html += f"""
        <tr class="row-adtv">
            <td class="col-num">{row_num}</td>
            <td class="col-service service-adtv">ADTv Digital TV</td>
            <td class="col-id"><strong>#{html.escape(o['id'])}</strong></td>
            <td class="col-center">{html.escape(o['center'])}</td>
            <td class="col-node">{node_display}</td>
            <td class="col-problem">{html.escape(o['problem'])}</td>
            <td class="col-time">{html.escape(o['login_time'])}</td>
            <td class="col-eta">{html.escape(o['restoration'])}</td>
            <td class="col-affected text-center"><strong>{o['affected_count']}</strong></td>
            <td class="col-status text-center"><span class="badge badge-pending">{html.escape(o['status'])}</span></td>
        </tr>
        """
        row_num += 1

    if total_outages == 0:
        rows_html = f"""
        <tr>
            <td colspan="10" class="col-empty">
                <div class="empty-banner">
                    <span class="empty-icon">&#10004;</span>
                    <strong>NO PENDING OUTAGES REPORTED IN CRM</strong>
                    <p>Network status healthy. No open outages recorded in Softcode CRM.</p>
                </div>
            </td>
        </tr>
        """

    html_content = f"""<!DOCTYPE html>
<html>
<head>
    <meta charset="utf-8">
    <link rel="preconnect" href="https://fonts.googleapis.com">
    <link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;600;700;800;900&family=JetBrains+Mono:wght@500;700&display=swap" rel="stylesheet">
    <style>
        * {{ margin: 0; padding: 0; box-sizing: border-box; }}
        body {{
            font-family: 'Inter', -apple-system, sans-serif;
            background: #0f172a;
            color: #1e293b;
            padding: 30px;
            display: inline-block;
            min-width: 1550px;
        }}
        .card {{
            background: #ffffff;
            border-radius: 12px;
            overflow: hidden;
            box-shadow: 0 10px 25px rgba(0,0,0,0.3);
            border: 2px solid #cbd5e1;
        }}
        .header {{
            background: linear-gradient(135deg, #1e3a8a 0%, #0f172a 100%);
            color: #ffffff;
            padding: 24px 30px;
            display: flex;
            justify-content: space-between;
            align-items: center;
        }}
        .header-title h1 {{
            font-size: 26px;
            font-weight: 900;
            letter-spacing: 0.5px;
            text-transform: uppercase;
            display: flex;
            align-items: center;
            gap: 12px;
        }}
        .header-title p {{
            font-size: 14px;
            font-weight: 500;
            color: #93c5fd;
            margin-top: 4px;
        }}
        .header-meta {{
            text-align: right;
            display: flex;
            gap: 16px;
        }}
        .meta-pill {{
            background: rgba(255,255,255,0.15);
            border: 1px solid rgba(255,255,255,0.25);
            padding: 8px 16px;
            border-radius: 8px;
            font-size: 13px;
            font-weight: 700;
        }}
        .meta-pill strong {{
            display: block;
            font-size: 18px;
            color: #fbbf24;
        }}

        table {{
            width: 100%;
            border-collapse: collapse;
            font-size: 13px;
        }}
        thead {{
            background: #f1f5f9;
            border-bottom: 2px solid #cbd5e1;
        }}
        th {{
            padding: 13px 14px;
            font-weight: 800;
            text-transform: uppercase;
            font-size: 11px;
            letter-spacing: 0.05em;
            color: #475569;
            text-align: left;
            border-right: 1px solid #e2e8f0;
        }}
        tbody tr {{
            border-bottom: 1px solid #e2e8f0;
        }}
        tbody tr:nth-child(even) {{ background: #fafafa; }}
        td {{
            padding: 11px 14px;
            border-right: 1px solid #e2e8f0;
            vertical-align: middle;
        }}
        .col-num {{ width: 35px; text-align: center; font-weight: 700; color: #94a3b8; }}
        .col-service {{ width: 130px; font-weight: 800; font-size: 11px; text-transform: uppercase; }}
        .service-adl {{ color: #b91c1c; }}
        .service-adtv {{ color: #0284c7; }}
        .col-id {{ font-family: 'JetBrains Mono', monospace; font-size: 13px; color: #1e293b; width: 90px; }}
        .col-center {{ font-weight: 600; width: 120px; }}
        .col-node {{ font-family: 'JetBrains Mono', monospace; font-size: 12px; color: #0f172a; max-width: 320px; }}
        .col-problem {{ max-width: 180px; font-weight: 500; color: #475569; }}
        .col-time {{ width: 130px; font-size: 12px; color: #64748b; font-family: 'JetBrains Mono', monospace; }}
        .col-eta {{ width: 130px; font-size: 12px; color: #b45309; font-weight: 600; font-family: 'JetBrains Mono', monospace; }}
        .col-affected {{ width: 75px; font-size: 15px; color: #dc2626; }}
        .col-status {{ width: 100px; }}

        .badge {{
            display: inline-block;
            padding: 3px 8px;
            border-radius: 5px;
            font-size: 11px;
            font-weight: 800;
            text-transform: uppercase;
        }}
        .badge-pending {{ background: #fef3c7; color: #92400e; border: 1px solid #fde68a; }}

        .col-empty {{
            text-align: center;
            padding: 60px 20px;
            background: #f8fafc;
        }}
        .empty-banner {{
            display: flex;
            flex-direction: column;
            align-items: center;
            gap: 8px;
        }}
        .empty-icon {{ font-size: 48px; color: #16a34a; }}
        .empty-banner strong {{ font-size: 20px; color: #16a34a; }}
        .empty-banner p {{ font-size: 14px; color: #64748b; }}

        .footer {{
            background: #f8fafc;
            padding: 14px 30px;
            border-top: 1px solid #e2e8f0;
            display: flex;
            justify-content: space-between;
            font-size: 12px;
            color: #64748b;
            font-weight: 600;
        }}
    </style>
</head>
<body>
    <div class="card">
        <div class="header">
            <div class="header-title">
                <h1>&#9889; CRM Pending Outages Report</h1>
                <p>Asianet Softcode CRMS (RFCRM017 &bull; RFCRM018) &bull; Region: <strong>{region_name}</strong> &bull; {now_str}</p>
            </div>
            <div class="header-meta">
                <div class="meta-pill">
                    <span>ACTIVE OUTAGES</span>
                    <strong>{total_outages}</strong>
                </div>
            </div>
        </div>

        <table>
            <thead>
                <tr>
                    <th class="col-num">#</th>
                    <th class="col-service">Service</th>
                    <th class="col-id">Outage ID</th>
                    <th class="col-center">Center / Area</th>
                    <th class="col-node">Fiber Node(s)</th>
                    <th class="col-problem">Problem Type</th>
                    <th class="col-time">Logged Time</th>
                    <th class="col-eta">Expected ETA</th>
                    <th class="col-affected text-center">Affected</th>
                    <th class="col-status text-center">Status</th>
                </tr>
            </thead>
            <tbody>
                {rows_html}
            </tbody>
        </table>

        <div class="footer">
            <span>&bull; Automated 4-Hour Softcode Outage Pipeline</span>
            <span>Asianet Network Operations Tracker &bull; Confidential</span>
        </div>
    </div>
</body>
</html>"""

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(device_scale_factor=2.5)
        page.set_content(html_content, wait_until="networkidle")
        card = page.locator(".card")
        card.screenshot(path=str(dest), type="jpeg", quality=95)
        browser.close()

    print(f"[CRM Outage Engine] High-DPI Outages Image rendered: {dest.name}")
    return dest


# --- Full Operational Cycle for 4-Hour CRM Outages Report ---

def execute_crm_outages_cycle(
    region_id: str = DEFAULT_REGION_ID,
    download_fresh: bool = True,
    send_whatsapp: bool = True,
) -> Dict[str, Any]:
    """Complete automated operational pipeline for 4-hour CRM Outage Reports."""
    now_str = datetime.now().strftime("%d-%b-%Y %I:%M:%S %p")
    print("\n" + "=" * 65)
    print(f"[CYCLE START] 4-HOUR CRM PENDING OUTAGES REPORT: {now_str}")
    print("=" * 65)

    reg_obj = db_manager.get_region_by_id(region_id)
    reg_name = reg_obj["name"] if reg_obj else DEFAULT_REGION_NAME
    sc_reg = reg_obj["softcode_region"] if reg_obj else TARGET_REGION

    # 1. Download or load latest outage workbooks
    if download_fresh:
        adl_file, adtv_file = download_pending_outages(region=sc_reg)
    else:
        adl_file, adtv_file = get_latest_local_outages()

    if not (adl_file and adtv_file):
        msg = "Failed to obtain ADL/ADTv outage workbooks from CRM."
        print(f"[!] Error: {msg}")
        return {"status": "ERROR", "message": msg}

    # 2. Parse DataFrames
    try:
        df_adl = pd.read_excel(adl_file)
        df_adtv = pd.read_excel(adtv_file)
    except Exception as e:
        msg = f"Failed to parse outage workbooks: {e}"
        print(f"[!] Error: {msg}")
        return {"status": "ERROR", "message": msg}

    # 3. Analyze Outages
    analysis = analyze_crm_outages(df_adl, df_adtv)
    total_outages = analysis["total_outages"]
    print(f"  [+] Analysis complete: {total_outages} active outage(s) identified.")
    print(f"      - ADL active outages:  {analysis['total_adl']}")
    print(f"      - ADTv active outages: {analysis['total_adtv']}")

    # 4. Render High-DPI Retina Card
    img_path = render_crm_outages_report_image(analysis, region_name=reg_name)

    # 5. Format WhatsApp text
    outage_text = format_crm_outages_whatsapp_message(analysis, region_name=reg_name)

    # 6. Dispatch to WhatsApp if enabled
    dispatch_status = "SKIPPED"
    if send_whatsapp:
        rules = db_manager.get_dispatch_rules(region_id, report_type="crm_outage")
        enabled_rules = [r for r in rules if r.get("is_enabled", 1) == 1]
        all_targets: List[str] = []
        for r in enabled_rules:
            for t in str(r.get("target_recipients", "")).split(","):
                clean_t = t.strip()
                if clean_t and clean_t not in all_targets:
                    all_targets.append(clean_t)

        if all_targets:
            print(f"  [+] Dispatched outage report to {len(all_targets)} recipient(s)...")
            flash_report_image(
                [img_path],
                target_recipients=all_targets,
                follow_up_texts=[outage_text],
            )
            dispatch_status = f"SENT to {len(all_targets)} recipient(s)"
        else:
            dispatch_status = "NO_TARGETS (No enabled dispatch rules for crm_outage)"
            print("  [!] Notice: No target recipients configured in dispatch rules.")

    print(f"[CYCLE END] Result: {dispatch_status}\n")
    return {
        "status": "OK",
        "total_outages": total_outages,
        "adl_outages": analysis["total_adl"],
        "adtv_outages": analysis["total_adtv"],
        "dispatch_status": dispatch_status,
        "image_path": str(img_path),
        "alert_text": outage_text,
    }
