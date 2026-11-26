"""
fiber_node_engine.py
====================
Core Processing & Graphic Alert Generation Engine for Fiber Node Outage Alerts.

Operational Logic:
- Downloads/reads latest ADL (RFCRM014) and ADTv (RFCRM015) pending complaints.
- Groups tickets by 'FIBRENODE'.
- Filters nodes where:
    * ADL Pending Complaints >= 3 (configurable)
    * ADTv Pending Complaints >= 5 (configurable)
- Renders ultra-sharp Retina JPEG card (output/Fiber_Node_Outage_Alert.jpg).
- Formats structured WhatsApp text notification.
- Dispatches via WhatsApp Web to configured recipient groups.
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
    DEFAULT_REGION_ID,
    DEFAULT_REGION_NAME,
    FIBER_NODE_ALERT_IMAGE_PATH,
    OUTPUT_DIR,
    TARGET_REGION,
)
from crm_downloader import download_pending_tickets, get_latest_local_tickets
from whatsapp_sender import flash_report_image


def analyze_fiber_node_complaints(
    df_adl: pd.DataFrame,
    df_adtv: pd.DataFrame,
    adl_threshold: int = 3,
    adtv_threshold: int = 5,
) -> Dict[str, Any]:
    """Analyzes ADL and ADTv tickets, grouping by FIBRENODE and filtering breaches."""
    # Normalize column names to uppercase
    df_adl.columns = [str(c).strip().upper() for c in df_adl.columns]
    df_adtv.columns = [str(c).strip().upper() for c in df_adtv.columns]

    adl_breaches = []
    adtv_breaches = []

    # 1. Analyze ADL Broadband
    if "FIBRENODE" in df_adl.columns and len(df_adl) > 0:
        # Exclude empty/blank node names
        valid_adl = df_adl[df_adl["FIBRENODE"].notna() & (df_adl["FIBRENODE"].astype(str).str.strip() != "")]
        for node, grp in valid_adl.groupby("FIBRENODE"):
            count = len(grp)
            if count >= adl_threshold:
                center = str(grp["CENTER"].iloc[0] if "CENTER" in grp.columns else grp.get("AREA", ["-"]).iloc[0]).strip()
                tl = str(grp["TEAMLEADERNAME"].iloc[0] if "TEAMLEADERNAME" in grp.columns else "-").strip()
                tickets = grp["TICKETNO"].astype(str).tolist() if "TICKETNO" in grp.columns else []
                oldest_days = float(pd.to_numeric(grp.get("DAYSELAPSED", [0]), errors="coerce").fillna(0).max())
                oldest_hours = float(pd.to_numeric(grp.get("HOURSELAPSED", [0]), errors="coerce").fillna(0).max())

                adl_breaches.append({
                    "service": "ADL Broadband",
                    "node": str(node).strip(),
                    "center": center,
                    "team_leader": tl,
                    "count": count,
                    "tickets": tickets,
                    "oldest_days": oldest_days,
                    "oldest_hours": oldest_hours,
                })

    # Sort descending by count
    adl_breaches.sort(key=lambda x: x["count"], reverse=True)

    # 2. Analyze ADTv Digital TV
    if "FIBRENODE" in df_adtv.columns and len(df_adtv) > 0:
        valid_adtv = df_adtv[df_adtv["FIBRENODE"].notna() & (df_adtv["FIBRENODE"].astype(str).str.strip() != "")]
        for node, grp in valid_adtv.groupby("FIBRENODE"):
            count = len(grp)
            if count >= adtv_threshold:
                center = str(grp["SERVICEAMO"].iloc[0] if "SERVICEAMO" in grp.columns else "-").strip()
                tl = str(grp["TEAMLEADERNAME"].iloc[0] if "TEAMLEADERNAME" in grp.columns else "-").strip()
                tickets = grp["TICKETNO"].astype(str).tolist() if "TICKETNO" in grp.columns else []
                oldest_days = float(pd.to_numeric(grp.get("DAYSELAPSED", [0]), errors="coerce").fillna(0).max())
                oldest_hours = float(pd.to_numeric(grp.get("HOURSELAPSED", [0]), errors="coerce").fillna(0).max())

                adtv_breaches.append({
                    "service": "ADTv Digital TV",
                    "node": str(node).strip(),
                    "center": center,
                    "team_leader": tl,
                    "count": count,
                    "tickets": tickets,
                    "oldest_days": oldest_days,
                    "oldest_hours": oldest_hours,
                })

    adtv_breaches.sort(key=lambda x: x["count"], reverse=True)

    return {
        "adl_breaches": adl_breaches,
        "adtv_breaches": adtv_breaches,
        "total_adl_nodes": len(adl_breaches),
        "total_adtv_nodes": len(adtv_breaches),
        "total_breached_nodes": len(adl_breaches) + len(adtv_breaches),
        "total_adl_tickets": len(df_adl),
        "total_adtv_tickets": len(df_adtv),
    }


def format_fiber_node_whatsapp_message(
    analysis: Dict[str, Any],
    region_name: str = DEFAULT_REGION_NAME,
    adl_thresh: int = 3,
    adtv_thresh: int = 5,
) -> str:
    """Builds an actionable WhatsApp text alert with emojis."""
    now_str = datetime.now().strftime("%d-%b-%Y %I:%M %p")
    total_breaches = analysis["total_breached_nodes"]

    lines = [
        "🚨 *ASIANET FIBER NODE OUTAGE ALERT* 🚨",
        f"📍 *Region:* {region_name} | ⏰ *Time:* {now_str}",
        f"⚙️ *Alert Thresholds:* ADL >= {adl_thresh} | ADTv >= {adtv_thresh} tickets",
        "────────────────────────────",
    ]

    if total_breaches == 0:
        lines.append("✅ *STATUS: ALL FIBER NODES NORMAL*")
        lines.append(f"No Fiber Nodes exceed thresholds (ADL >= {adl_thresh}, ADTv >= {adtv_thresh}).")
        lines.append(f"Total Pending Tickets Monitored: ADL: {analysis['total_adl_tickets']} | ADTv: {analysis['total_adtv_tickets']}")
        return "\n".join(lines)

    lines.append(f"⚠️ *OUTAGE ALERT:* {total_breaches} Fiber Node(s) exceeding complaint threshold!\n")

    # ADL
    if analysis["adl_breaches"]:
        lines.append(f"🔴 *ADL BROADBAND ({len(analysis['adl_breaches'])} Nodes >= {adl_thresh} Complaints):*")
        for idx, b in enumerate(analysis["adl_breaches"], 1):
            tkts = ", ".join(b["tickets"][:6])
            if len(b["tickets"]) > 6:
                tkts += f" (+{len(b['tickets']) - 6} more)"
            age_str = f"{int(b['oldest_hours'])} hrs" if b['oldest_hours'] < 48 else f"{b['oldest_days']:.1f} days"
            lines.append(f"{idx}. *Node:* `{b['node']}`")
            lines.append(f"   Center: {b['center']} | TL: {b['team_leader']}")
            lines.append(f"   Pending: *{b['count']} tickets* (Oldest: {age_str})")
            lines.append(f"   Tickets: {tkts}\n")

    # ADTv
    if analysis["adtv_breaches"]:
        lines.append(f"🔵 *ADTV DIGITAL TV ({len(analysis['adtv_breaches'])} Nodes >= {adtv_thresh} Complaints):*")
        for idx, b in enumerate(analysis["adtv_breaches"], 1):
            tkts = ", ".join(b["tickets"][:6])
            if len(b["tickets"]) > 6:
                tkts += f" (+{len(b['tickets']) - 6} more)"
            age_str = f"{int(b['oldest_hours'])} hrs" if b['oldest_hours'] < 48 else f"{b['oldest_days']:.1f} days"
            lines.append(f"{idx}. *Node:* `{b['node']}`")
            lines.append(f"   AMO: {b['center']} | TL: {b['team_leader']}")
            lines.append(f"   Pending: *{b['count']} tickets* (Oldest: {age_str})")
            lines.append(f"   Tickets: {tkts}\n")

    lines.append("────────────────────────────")
    lines.append("🤖 _Automated 45-min Outage Notification System_")
    return "\n".join(lines)


def render_fiber_node_alert_image(
    analysis: Dict[str, Any],
    region_name: str = DEFAULT_REGION_NAME,
    adl_thresh: int = 3,
    adtv_thresh: int = 5,
    dest_path: Optional[Path] = None,
) -> Path:
    """Renders pixel-perfect High-DPI Retina JPEG card using Playwright."""
    dest = dest_path or FIBER_NODE_ALERT_IMAGE_PATH
    dest.parent.mkdir(parents=True, exist_ok=True)
    now_str = datetime.now().strftime("%d-%b-%Y %I:%M %p")

    adl_breaches = analysis["adl_breaches"]
    adtv_breaches = analysis["adtv_breaches"]
    total_breaches = analysis["total_breached_nodes"]

    # Build Table Rows HTML
    rows_html = ""
    row_num = 1

    for b in adl_breaches:
        age_str = f"{int(b['oldest_hours'])}h" if b['oldest_hours'] < 48 else f"{b['oldest_days']:.1f}d"
        rows_html += f"""
        <tr class="row-adl">
            <td class="col-num">{row_num}</td>
            <td class="col-service service-adl">ADL Broadband</td>
            <td class="col-node"><strong>{html.escape(b['node'])}</strong></td>
            <td class="col-center">{html.escape(b['center'])}</td>
            <td class="col-tl">{html.escape(b['team_leader'])}</td>
            <td class="col-count count-bad">{b['count']}</td>
            <td class="col-age">{age_str}</td>
            <td class="col-status"><span class="badge badge-adl">BREACH &ge; {adl_thresh}</span></td>
        </tr>
        """
        row_num += 1

    for b in adtv_breaches:
        age_str = f"{int(b['oldest_hours'])}h" if b['oldest_hours'] < 48 else f"{b['oldest_days']:.1f}d"
        rows_html += f"""
        <tr class="row-adtv">
            <td class="col-num">{row_num}</td>
            <td class="col-service service-adtv">ADTv Digital TV</td>
            <td class="col-node"><strong>{html.escape(b['node'])}</strong></td>
            <td class="col-center">{html.escape(b['center'])}</td>
            <td class="col-tl">{html.escape(b['team_leader'])}</td>
            <td class="col-count count-bad">{b['count']}</td>
            <td class="col-age">{age_str}</td>
            <td class="col-status"><span class="badge badge-adtv">BREACH &ge; {adtv_thresh}</span></td>
        </tr>
        """
        row_num += 1

    if total_breaches == 0:
        rows_html = f"""
        <tr>
            <td colspan="8" class="col-empty">
                <div class="empty-banner">
                    <span class="empty-icon">&#10004;</span>
                    <strong>ALL FIBER NODES NORMAL</strong>
                    <p>No Fiber Nodes currently exceed pending ticket thresholds (ADL &ge; {adl_thresh}, ADTv &ge; {adtv_thresh}).</p>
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
            min-width: 1400px;
        }}
        .card {{
            background: #ffffff;
            border-radius: 12px;
            overflow: hidden;
            box-shadow: 0 10px 25px rgba(0,0,0,0.3);
            border: 2px solid #cbd5e1;
        }}
        /* Header Banner */
        .header {{
            background: linear-gradient(135deg, #b91c1c 0%, #7f1d1d 100%);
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
            color: #fecaca;
            margin-top: 4px;
        }}
        .header-meta {{
            text-align: right;
            display: flex;
            gap: 16px;
        }}
        .meta-pill {{
            background: rgba(255,255,255,0.18);
            border: 1px solid rgba(255,255,255,0.3);
            padding: 8px 16px;
            border-radius: 8px;
            font-size: 13px;
            font-weight: 700;
        }}
        .meta-pill strong {{
            display: block;
            font-size: 16px;
            color: #fef08a;
        }}

        /* Table Styling */
        table {{
            width: 100%;
            border-collapse: collapse;
            font-size: 14px;
        }}
        thead {{
            background: #f1f5f9;
            border-bottom: 2px solid #cbd5e1;
        }}
        th {{
            padding: 14px 16px;
            font-weight: 800;
            text-transform: uppercase;
            font-size: 12px;
            letter-spacing: 0.05em;
            color: #475569;
            text-align: left;
            border-right: 1px solid #e2e8f0;
        }}
        th.text-center, td.text-center {{ text-align: center; }}
        th.text-right, td.text-right {{ text-align: right; }}

        tbody tr {{
            border-bottom: 1px solid #e2e8f0;
            transition: background 0.1s;
        }}
        tbody tr:nth-child(even) {{ background: #fafafa; }}
        td {{
            padding: 12px 16px;
            border-right: 1px solid #e2e8f0;
            vertical-align: middle;
        }}

        .col-num {{ width: 40px; text-align: center; font-weight: 700; color: #94a3b8; }}
        .col-service {{ width: 140px; font-weight: 800; font-size: 12px; text-transform: uppercase; }}
        .service-adl {{ color: #b91c1c; }}
        .service-adtv {{ color: #0369a1; }}
        .col-node {{ font-family: 'JetBrains Mono', monospace; font-size: 13px; color: #0f172a; max-width: 440px; word-break: break-all; }}
        .col-center {{ font-weight: 600; color: #334155; }}
        .col-tl {{ font-weight: 600; color: #475569; }}
        .col-count {{ width: 90px; text-align: center; font-size: 18px; font-weight: 900; }}
        .count-bad {{ color: #dc2626; background: #fef2f2; }}
        .col-age {{ width: 80px; text-align: center; font-family: 'JetBrains Mono', monospace; font-weight: 700; color: #64748b; }}
        .col-status {{ width: 150px; text-align: center; }}

        .badge {{
            display: inline-block;
            padding: 4px 10px;
            border-radius: 6px;
            font-size: 11px;
            font-weight: 800;
            text-transform: uppercase;
            letter-spacing: 0.04em;
        }}
        .badge-adl {{ background: #fee2e2; color: #991b1b; border: 1px solid #fca5a5; }}
        .badge-adtv {{ background: #e0f2fe; color: #075985; border: 1px solid #7dd3fc; }}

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
        .empty-icon {{
            font-size: 48px;
            color: #16a34a;
        }}
        .empty-banner strong {{
            font-size: 20px;
            color: #16a34a;
        }}
        .empty-banner p {{
            font-size: 14px;
            color: #64748b;
        }}

        /* Footer */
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
                <h1>&#128680; Fiber Node Outage Alert</h1>
                <p>Asianet Operations Monitoring &bull; Region: <strong>{region_name}</strong> &bull; Generated: {now_str}</p>
            </div>
            <div class="header-meta">
                <div class="meta-pill">
                    <span>BREACHED NODES</span>
                    <strong>{total_breaches}</strong>
                </div>
                <div class="meta-pill">
                    <span>CRITERIA</span>
                    <strong>ADL &ge; {adl_thresh} | ADTv &ge; {adtv_thresh}</strong>
                </div>
            </div>
        </div>

        <table>
            <thead>
                <tr>
                    <th class="col-num">#</th>
                    <th class="col-service">Service</th>
                    <th class="col-node">Fiber Node</th>
                    <th class="col-center">Center / Area</th>
                    <th class="col-tl">Team Leader</th>
                    <th class="col-count text-center">Pending</th>
                    <th class="col-age text-center">Age</th>
                    <th class="col-status text-center">Threshold</th>
                </tr>
            </thead>
            <tbody>
                {rows_html}
            </tbody>
        </table>

        <div class="footer">
            <span>&bull; Automated 45-Minute Outage Detection Loop</span>
            <span>Asianet Network Operations Tracker &bull; Confidential</span>
        </div>
    </div>
</body>
</html>"""

    # Render with Playwright
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(device_scale_factor=2.5)
        page.set_content(html_content, wait_until="networkidle")
        card = page.locator(".card")
        card.screenshot(path=str(dest), type="jpeg", quality=95)
        browser.close()

    print(f"[Fiber Node Engine] High-DPI Alert Image rendered: {dest.name}")
    return dest


# --- Full Operational Cycle for 45-min Fiber Node Alert ---

def execute_fiber_node_alert_cycle(
    region_id: str = DEFAULT_REGION_ID,
    download_fresh: bool = True,
    send_whatsapp: bool = True,
) -> Dict[str, Any]:
    """Complete automated operational pipeline for 45-min Fiber Node Outages."""
    now_str = datetime.now().strftime("%d-%b-%Y %I:%M:%S %p")
    print("\n" + "=" * 65)
    print(f"[CYCLE START] 45-MINUTE FIBER NODE OUTAGE CHECK: {now_str}")
    print("=" * 65)

    thresh = db_manager.get_thresholds(region_id)
    adl_t = thresh["adl_min_tickets"]
    adtv_t = thresh["adtv_min_tickets"]
    reg_obj = db_manager.get_region_by_id(region_id)
    reg_name = reg_obj["name"] if reg_obj else DEFAULT_REGION_NAME
    sc_reg = reg_obj["softcode_region"] if reg_obj else TARGET_REGION

    # 1. Download or load latest complaints
    if download_fresh:
        adl_file, adtv_file = download_pending_tickets(region=sc_reg)
    else:
        adl_file, adtv_file = get_latest_local_tickets()

    if not (adl_file and adtv_file):
        msg = "Failed to obtain ADL/ADTv pending ticket workbooks from CRM."
        print(f"[!] Error: {msg}")
        return {"status": "ERROR", "message": msg}

    # 2. Parse DataFrames
    try:
        df_adl = pd.read_excel(adl_file)
        df_adtv = pd.read_excel(adtv_file)
    except Exception as e:
        msg = f"Failed to parse ticket workbooks: {e}"
        print(f"[!] Error: {msg}")
        return {"status": "ERROR", "message": msg}

    # 3. Analyze Fiber Nodes
    analysis = analyze_fiber_node_complaints(
        df_adl,
        df_adtv,
        adl_threshold=adl_t,
        adtv_threshold=adtv_t,
    )
    total_breaches = analysis["total_breached_nodes"]
    print(f"  [+] Analysis complete: {total_breaches} node(s) exceed threshold.")
    print(f"      - ADL breached:  {analysis['total_adl_nodes']} node(s) (threshold >= {adl_t})")
    print(f"      - ADTv breached: {analysis['total_adtv_nodes']} node(s) (threshold >= {adtv_t})")

    # 4. Render High-DPI Retina Card
    img_path = render_fiber_node_alert_image(
        analysis,
        region_name=reg_name,
        adl_thresh=adl_t,
        adtv_thresh=adtv_t,
    )

    # 5. Format WhatsApp text
    alert_text = format_fiber_node_whatsapp_message(
        analysis,
        region_name=reg_name,
        adl_thresh=adl_t,
        adtv_thresh=adtv_t,
    )

    # 6. Dispatch to WhatsApp if enabled
    dispatch_status = "SKIPPED"
    if send_whatsapp:
        rules = db_manager.get_dispatch_rules(region_id, report_type="fiber_node_alert")
        enabled_rules = [r for r in rules if r.get("is_enabled", 1) == 1]
        all_targets: List[str] = []
        for r in enabled_rules:
            for t in str(r.get("target_recipients", "")).split(","):
                clean_t = t.strip()
                if clean_t and clean_t not in all_targets:
                    all_targets.append(clean_t)

        if all_targets:
            # If total_breaches == 0, we can either skip sending to prevent noise,
            # or send only when breaches exist. Here we only dispatch when >= 1 breach exists,
            # or if test mode is requested.
            if total_breaches > 0:
                print(f"  [+] Dispatched alert to {len(all_targets)} recipient(s)...")
                flash_report_image(
                    [img_path],
                    target_recipients=all_targets,
                    follow_up_texts=[alert_text],
                )
                dispatch_status = f"SENT to {len(all_targets)} recipient(s)"
            else:
                dispatch_status = "CLEAN (No nodes breached; alert suppressed)"
                print("  [+] No Fiber Nodes breached threshold. Alert dispatch suppressed.")
        else:
            dispatch_status = "NO_TARGETS (No enabled dispatch rules for fiber_node_alert)"
            print("  [!] Notice: No target recipients configured in dispatch rules.")

    print(f"[CYCLE END] Result: {dispatch_status}\n")
    return {
        "status": "OK",
        "total_breaches": total_breaches,
        "adl_breaches": analysis["total_adl_nodes"],
        "adtv_breaches": analysis["total_adtv_nodes"],
        "dispatch_status": dispatch_status,
        "image_path": str(img_path),
        "alert_text": alert_text,
    }
