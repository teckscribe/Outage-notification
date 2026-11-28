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
import re
import sys
import time
from collections import defaultdict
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
from whatsapp_sender import flash_report_image, send_personalized_whatsapp_messages, send_whatsapp_text_messages


def clean_center_name(raw_val: Any) -> str:
    """Cleans center/AMO names by stripping codes like (HA02) or (JA01) and uppercasing."""
    s = str(raw_val or "").strip()
    s = re.sub(r"\s*\([^)]*\)", "", s).strip()
    return s.upper() if s else "UNKNOWN"


def clean_tl_name(raw_val: Any) -> str:
    """Normalizes Team Leader display names (e.g. 'BINEESH BABU' -> 'Bineesh Babu')."""
    s = re.sub(r"\s+", " ", str(raw_val or "").strip())
    if not s or s == "-" or s.lower() == "nan":
        return "Unassigned"
    return s.title() if s.isupper() else s


def _first_non_empty(grp: pd.DataFrame, cols: Tuple[str, ...]) -> str:
    """Returns the first non-NaN, non-blank stripped value across candidate columns."""
    for col in cols:
        if col not in grp.columns:
            continue
        series = grp[col].dropna()
        for val in series:
            s = str(val).strip()
            if s and s.lower() != "nan":
                return s
    return "-"


def analyze_fiber_node_complaints(
    df_adl: pd.DataFrame,
    df_adtv: pd.DataFrame,
    adl_threshold: int = 3,
    adtv_threshold: int = 5,
) -> Dict[str, Any]:
    """
    Analyzes ADL and ADTv tickets, grouping by FIBRENODE and filtering breaches.
    Also groups breached nodes under their respective Center/AMO for Excel-style merged reporting.
    """
    # Normalize column names to uppercase
    df_adl.columns = [str(c).strip().upper() for c in df_adl.columns]
    df_adtv.columns = [str(c).strip().upper() for c in df_adtv.columns]

    adl_breaches: List[Dict[str, Any]] = []
    adtv_breaches: List[Dict[str, Any]] = []

    # 1. Analyze ADL Broadband (AREA holds exact center e.g. 'Trichur South'; CENTER holds coarse hub 'Thrissur')
    if "FIBRENODE" in df_adl.columns and len(df_adl) > 0:
        valid_adl = df_adl[df_adl["FIBRENODE"].notna() & (df_adl["FIBRENODE"].astype(str).str.strip() != "")]
        for node, grp in valid_adl.groupby("FIBRENODE"):
            count = len(grp)
            if count >= adl_threshold:
                raw_center = _first_non_empty(grp, ("AREA", "CENTER"))
                clean_c = clean_center_name(raw_center)
                tl = clean_tl_name(_first_non_empty(grp, ("TEAMLEADERNAME",)))
                tickets = grp["TICKETNO"].astype(str).tolist() if "TICKETNO" in grp.columns else []
                oldest_days = float(pd.to_numeric(grp.get("DAYSELAPSED", [0]), errors="coerce").fillna(0).max())
                oldest_hours = float(pd.to_numeric(grp.get("HOURSELAPSED", [0]), errors="coerce").fillna(0).max())

                adl_breaches.append({
                    "service": "ADL Broadband",
                    "node": str(node).strip().upper(),
                    "center": clean_c,
                    "raw_center": raw_center,
                    "team_leader": tl,
                    "count": count,
                    "tickets": tickets,
                    "oldest_days": oldest_days,
                    "oldest_hours": oldest_hours,
                })

    # 2. Analyze ADTv (ACS) Digital TV
    if "FIBRENODE" in df_adtv.columns and len(df_adtv) > 0:
        valid_adtv = df_adtv[df_adtv["FIBRENODE"].notna() & (df_adtv["FIBRENODE"].astype(str).str.strip() != "")]
        for node, grp in valid_adtv.groupby("FIBRENODE"):
            count = len(grp)
            if count >= adtv_threshold:
                raw_center = _first_non_empty(grp, ("SERVICEAMO", "AREA", "CENTER"))
                clean_c = clean_center_name(raw_center)
                tl = clean_tl_name(_first_non_empty(grp, ("TEAMLEADERNAME",)))
                tickets = grp["TICKETNO"].astype(str).tolist() if "TICKETNO" in grp.columns else []
                oldest_days = float(pd.to_numeric(grp.get("DAYSELAPSED", [0]), errors="coerce").fillna(0).max())
                oldest_hours = float(pd.to_numeric(grp.get("HOURSELAPSED", [0]), errors="coerce").fillna(0).max())

                adtv_breaches.append({
                    "service": "ACS Digital TV",
                    "node": str(node).strip().upper(),
                    "center": clean_c,
                    "raw_center": raw_center,
                    "team_leader": tl,
                    "count": count,
                    "tickets": tickets,
                    "oldest_days": oldest_days,
                    "oldest_hours": oldest_hours,
                })

    # Group breached nodes by Center
    def group_by_center(breaches: List[Dict[str, Any]]) -> List[Tuple[str, List[Dict[str, Any]]]]:
        by_c = defaultdict(list)
        for b in breaches:
            by_c[b["center"]].append(b)
        # Inside each center, sort descending by count, then by node name
        for c in by_c:
            by_c[c].sort(key=lambda x: (-x["count"], x["node"]))
        # Sort centers descending by highest node count, then total complaints
        return sorted(
            by_c.items(),
            key=lambda item: (max(x["count"] for x in item[1]), sum(x["count"] for x in item[1])),
            reverse=True,
        )

    adl_grouped = group_by_center(adl_breaches)
    adtv_grouped = group_by_center(adtv_breaches)

    adl_breaches.sort(key=lambda x: x["count"], reverse=True)
    adtv_breaches.sort(key=lambda x: x["count"], reverse=True)

    return {
        "adl_breaches": adl_breaches,
        "adtv_breaches": adtv_breaches,
        "adl_grouped_centers": adl_grouped,
        "adtv_grouped_centers": adtv_grouped,
        "total_adl_nodes": len(adl_breaches),
        "total_adtv_nodes": len(adtv_breaches),
        "total_breached_nodes": len(adl_breaches) + len(adtv_breaches),
        "total_adl_tickets": len(df_adl),
        "total_adtv_tickets": len(df_adtv),
    }


def build_fiber_node_service_message(
    service_name: str,
    threshold: int,
    grouped_centers: List[Tuple[str, List[Dict[str, Any]]]],
) -> Optional[str]:
    """
    Builds the exact customer message format grouped hierarchically by Center -> TL -> Nodes.
    Returns None if there are no pending breached tickets (no alert required).
    """
    if not grouped_centers:
        return None

    lines = [f"🛑 *{service_name} Pending - Nodes with >= {threshold} Tickets*", ""]

    for idx, (center, nodes) in enumerate(grouped_centers):
        lines.append(f"📍 *{center}*")

        by_tl: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        for n in nodes:
            tl_name = clean_tl_name(n.get("team_leader"))
            by_tl[tl_name].append(n)

        tl_groups = sorted(
            by_tl.items(),
            key=lambda item: (
                -max(x["count"] for x in item[1]),
                -sum(x["count"] for x in item[1]),
                item[0],
            ),
        )

        for t_idx, (tl_name, tl_nodes) in enumerate(tl_groups):
            lines.append(f"   TL: *{tl_name}*")
            sorted_nodes = sorted(tl_nodes, key=lambda x: (-x["count"], x["node"]))
            for n in sorted_nodes:
                lines.append(f"      • `{n['node']}` : *{n['count']} tickets*")
            if t_idx < len(tl_groups) - 1:
                lines.append("")

        if idx < len(grouped_centers) - 1:
            lines.append("")

    return "\n".join(lines)


def get_fiber_node_whatsapp_messages(
    analysis: Dict[str, Any],
    adl_thresh: int = 3,
    adtv_thresh: int = 5,
) -> List[str]:
    """
    Returns separate messages for ADL and ADTv:
    - ADL message (only if ADL has breached nodes)
    - ADTv message (only if ADTv has breached nodes)
    If a service has no pending tickets, no alert is generated for that service.
    """
    messages: List[str] = []

    # 1. ADL message
    adl_grouped = analysis.get("adl_grouped_centers", [])
    adl_msg = build_fiber_node_service_message("ADL", adl_thresh, adl_grouped)
    if adl_msg:
        messages.append(adl_msg)

    # 2. ADTv message
    adtv_grouped = analysis.get("adtv_grouped_centers", [])
    adtv_msg = build_fiber_node_service_message("ADTv", adtv_thresh, adtv_grouped)
    if adtv_msg:
        messages.append(adtv_msg)

    return messages


def format_fiber_node_whatsapp_message(
    analysis: Dict[str, Any],
    region_name: str = DEFAULT_REGION_NAME,
    adl_thresh: int = 3,
    adtv_thresh: int = 5,
) -> str:
    """Builds the combined preview text for UI display."""
    msgs = get_fiber_node_whatsapp_messages(
        analysis,
        adl_thresh=adl_thresh,
        adtv_thresh=adtv_thresh,
    )
    if not msgs:
        return "All Nodes Normal (No pending tickets exceeding thresholds)."
    return "\n\n────────────────────────────\n\n".join(msgs)


def build_center_fiber_node_messages(
    analysis: Dict[str, Any],
    adl_thresh: int = 3,
    adtv_thresh: int = 5,
    region_id: str = DEFAULT_REGION_ID,
    division_filter: Optional[str] = None,
) -> Dict[str, List[str]]:
    """
    Maps each affected center's breached Fiber Nodes to its active directory team members'
    WhatsApp numbers so each member receives only their center(s)'s alerts.
    Optionally restricts to 'ADL' or 'ADTV' via division_filter.
    """
    per_phone: Dict[str, Dict[str, Any]] = {}
    div = division_filter.strip().upper() if division_filter else None

    def _assign(service_key: str, grouped_centers: List[Tuple[str, List[Dict[str, Any]]]]):
        for center, nodes in grouped_centers:
            raw_c = nodes[0].get("raw_center", "") if nodes else ""
            recipients = db_manager.get_recipients_for_center([center, raw_c], region_id=region_id)
            for emp in recipients:
                phone = emp.get("phone", "")
                if not phone:
                    continue
                bucket = per_phone.setdefault(phone, {"adl": [], "adtv": [], "seen_adl": set(), "seen_adtv": set()})
                seen_key = f"seen_{service_key}"
                if center not in bucket[seen_key]:
                    bucket[seen_key].add(center)
                    bucket[service_key].append((center, nodes))

    if div in (None, "ADL"):
        _assign("adl", analysis.get("adl_grouped_centers", []))
    if div in (None, "ADTV"):
        _assign("adtv", analysis.get("adtv_grouped_centers", []))

    result: Dict[str, List[str]] = {}
    for phone, bucket in per_phone.items():
        msgs: List[str] = []
        adl_msg = build_fiber_node_service_message("ADL", adl_thresh, bucket["adl"])
        if adl_msg:
            msgs.append(adl_msg)
        adtv_msg = build_fiber_node_service_message("ADTv", adtv_thresh, bucket["adtv"])
        if adtv_msg:
            msgs.append(adtv_msg)
        if msgs:
            result[phone] = msgs
    return result


def build_node_table_html(
    title: str,
    grouped_centers: List[Tuple[str, List[Dict[str, Any]]]],
    threshold: int,
) -> str:
    """
    Builds pixel-perfect HTML table matching user's Excel specifications:
    - Title banner: #FFC000 (Gold/Amber)
    - Column headers: #D9E1F2 (Light Blue)
    - Borders: 1px solid #000000 (Black)
    - Center cell merged with rowspan across multiple fiber nodes
    """
    if not grouped_centers:
        return f"""
        <table class="report-table">
            <thead>
                <tr><th colspan="3" class="title-cell">{html.escape(title)}</th></tr>
                <tr>
                    <th class="col-center">Center</th>
                    <th class="col-node">Fiber Node</th>
                    <th class="col-count">Ticket Count</th>
                </tr>
            </thead>
            <tbody>
                <tr>
                    <td colspan="3" class="empty-cell">
                        All Nodes Normal (No pending tickets &ge; {threshold} Nos)
                    </td>
                </tr>
            </tbody>
        </table>"""

    tbody = ""
    for center, nodes in grouped_centers:
        rspan = len(nodes)
        for idx, item in enumerate(nodes):
            tbody += "<tr>"
            if idx == 0:
                rowspan_attr = f' rowspan="{rspan}"' if rspan > 1 else ""
                tbody += f'<td{rowspan_attr} class="data-center"><strong>{html.escape(center)}</strong></td>'
            tbody += f'<td class="data-node">{html.escape(item["node"])}</td>'
            tbody += f'<td class="data-count">{item["count"]}</td>'
            tbody += "</tr>\n"

    return f"""
    <table class="report-table">
        <thead>
            <tr><th colspan="3" class="title-cell">{html.escape(title)}</th></tr>
            <tr>
                <th class="col-center">Center</th>
                <th class="col-node">Fiber Node</th>
                <th class="col-count">Ticket Count</th>
            </tr>
        </thead>
        <tbody>
            {tbody}
        </tbody>
    </table>"""


def render_fiber_node_alert_image(
    analysis: Dict[str, Any],
    region_name: str = DEFAULT_REGION_NAME,
    adl_thresh: int = 3,
    adtv_thresh: int = 5,
    dest_path: Optional[Path] = None,
) -> Path:
    """
    Renders pixel-perfect High-DPI JPEG report matching Excel specifications:
    - Exact color codes (#FFC000 title, #D9E1F2 column headers, #000000 borders)
    - Merged Center cells for both ADL Broadband and ACS Digital TV
    """
    dest = dest_path or FIBER_NODE_ALERT_IMAGE_PATH
    dest.parent.mkdir(parents=True, exist_ok=True)
    now_str = datetime.now().strftime("%d-%b-%Y %I:%M %p")

    adl_grouped = analysis.get("adl_grouped_centers", [])
    adtv_grouped = analysis.get("adtv_grouped_centers", [])

    adl_table_html = build_node_table_html(
        f"ADL Nodes - Pending Tickets >= {adl_thresh} Nos",
        adl_grouped,
        adl_thresh,
    )
    adtv_table_html = build_node_table_html(
        f"ACS Nodes - Pending Tickets >= {adtv_thresh} Nos",
        adtv_grouped,
        adtv_thresh,
    )

    html_content = f"""<!DOCTYPE html>
<html>
<head>
    <meta charset="utf-8">
    <style>
        * {{ box-sizing: border-box; margin: 0; padding: 0; }}
        body {{
            font-family: 'Calibri', 'Segoe UI', Arial, Helvetica, sans-serif;
            background: #ffffff;
            padding: 16px;
            display: inline-block;
        }}
        .report-wrapper {{
            display: flex;
            flex-direction: column;
            gap: 20px;
            background: #ffffff;
        }}
        .report-table {{
            border-collapse: collapse;
            width: 620px;
            border: 1px solid #000000;
            background: #ffffff;
            color: #000000;
        }}
        .title-cell {{
            background-color: #FFC000 !important;
            color: #000000 !important;
            font-weight: bold;
            font-size: 15px;
            text-align: center;
            padding: 6px 10px;
            border: 1px solid #000000;
            letter-spacing: 0.3px;
        }}
        th.col-center, th.col-node, th.col-count {{
            background-color: #D9E1F2 !important;
            color: #000000 !important;
            font-weight: bold;
            font-size: 14px;
            padding: 5px 8px;
            border: 1px solid #000000;
        }}
        th.col-center {{ width: 34%; text-align: left; }}
        th.col-node {{ width: 48%; text-align: left; }}
        th.col-count {{ width: 18%; text-align: right; }}

        .data-center {{
            background-color: #FFFFFF;
            color: #000000;
            font-weight: bold;
            text-transform: uppercase;
            vertical-align: middle;
            text-align: left;
            padding: 4px 8px;
            border: 1px solid #000000;
            font-size: 13px;
        }}
        .data-node {{
            background-color: #FFFFFF;
            color: #000000;
            font-weight: normal;
            text-transform: uppercase;
            vertical-align: middle;
            text-align: left;
            padding: 4px 8px;
            border: 1px solid #000000;
            font-size: 13px;
            word-break: break-word;
        }}
        .data-count {{
            background-color: #FFFFFF;
            color: #000000;
            font-weight: normal;
            vertical-align: middle;
            text-align: right;
            padding: 4px 8px;
            border: 1px solid #000000;
            font-size: 13px;
        }}
        .empty-cell {{
            text-align: center;
            padding: 10px;
            font-weight: bold;
            color: #15803d;
            background: #ffffff;
            border: 1px solid #000000;
            font-size: 13px;
        }}
        .footer-note {{
            text-align: right;
            font-size: 11px;
            color: #64748b;
            font-weight: 600;
            margin-top: -12px;
            margin-right: 4px;
        }}
    </style>
</head>
<body>
    <div class="report-wrapper">
        {adl_table_html}
        {adtv_table_html}
        <div class="footer-note">{html.escape(region_name)} &bull; {now_str}</div>
    </div>
</body>
</html>"""

    # Render with Playwright at 2.5x High-DPI scale
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(device_scale_factor=2.5)
        page.set_content(html_content, wait_until="networkidle")
        report = page.locator(".report-wrapper")
        report.screenshot(path=str(dest), type="jpeg", quality=95)
        browser.close()

    print(f"[Fiber Node Engine] Exact Excel-Style Alert Image rendered: {dest.name}")
    return dest


# --- Full Operational Cycle for 45-min Fiber Node Alert ---

def execute_fiber_node_alert_cycle(
    region_id: str = DEFAULT_REGION_ID,
    download_fresh: bool = True,
    send_whatsapp: bool = True,
    division_filter: Optional[str] = None,
) -> Dict[str, Any]:
    """Complete automated operational pipeline for Fiber Node Complaint Tracker (all or single division)."""
    div = division_filter.strip().upper() if division_filter else None
    div_label = "ADL" if div == "ADL" else ("ADTv" if div == "ADTV" else "ALL")
    now_str = datetime.now().strftime("%d-%b-%Y %I:%M:%S %p")
    print("\n" + "=" * 65)
    print(f"[CYCLE START] FIBER NODE COMPLAINT TRACKER ({div_label}): {now_str}")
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

    # 5. Format separate WhatsApp text messages (exact format requested, no image)
    adl_msg = build_fiber_node_service_message("ADL", adl_t, analysis.get("adl_grouped_centers", []))
    adtv_msg = build_fiber_node_service_message("ADTv", adtv_t, analysis.get("adtv_grouped_centers", []))
    all_alert_messages = [m for m in (adl_msg, adtv_msg) if m]
    if div == "ADL":
        alert_messages = [adl_msg] if adl_msg else []
        selected_breaches = analysis["total_adl_nodes"]
    elif div == "ADTV":
        alert_messages = [adtv_msg] if adtv_msg else []
        selected_breaches = analysis["total_adtv_nodes"]
    else:
        alert_messages = all_alert_messages
        selected_breaches = total_breaches

    alert_text = "\n\n────────────────────────────\n\n".join(alert_messages) if alert_messages else "All Nodes Normal (No pending tickets exceeding thresholds)."

    # 6. Dispatch to WhatsApp if enabled (TEXT ONLY, NO IMAGE as requested)
    dispatch_status = "SKIPPED"
    dispatch_ok = True
    if send_whatsapp:
        if not alert_messages:
            dispatch_status = "CLEAN (No nodes breached; alert suppressed)"
            print("  [+] No Fiber Nodes breached threshold. Alert dispatch suppressed.")
        else:
            div_specs: List[Tuple[str, str, Optional[str]]] = []
            if div in (None, "ADL"):
                div_specs.append(("ADL", "adl_node_complaint", adl_msg))
            if div in (None, "ADTV"):
                div_specs.append(("ADTV", "adtv_node_complaint", adtv_msg))

            dispatch_map: Dict[str, List[str]] = {}
            group_targets_used: set[str] = set()
            indiv_targets_used: set[str] = set()

            for d_code, rpt_key, div_msg in div_specs:
                if not div_msg:
                    continue
                cfg = db_manager.get_report_dispatch_config(rpt_key, region_id=region_id)
                for grp in cfg.get("group_targets", []):
                    dispatch_map.setdefault(grp, []).append(div_msg)
                    group_targets_used.add(grp)
                if cfg.get("individual_enabled"):
                    c_map = build_center_fiber_node_messages(
                        analysis,
                        adl_thresh=adl_t,
                        adtv_thresh=adtv_t,
                        region_id=region_id,
                        division_filter=d_code,
                    )
                    for phone, p_msgs in c_map.items():
                        dispatch_map.setdefault(phone, []).extend(p_msgs)
                        indiv_targets_used.add(phone)

            if dispatch_map:
                print(
                    f"  [+] Dispatching Fiber Node ({div_label}) alerts to {len(group_targets_used)} group(s) "
                    f"and {len(indiv_targets_used)} individual center member(s) (no image sent)..."
                )
                send_res = send_personalized_whatsapp_messages(dispatch_map)
                dispatch_ok = bool(send_res.get("ok"))
                failed = send_res.get("failed_recipients", [])
                if dispatch_ok:
                    parts = []
                    if group_targets_used:
                        parts.append(f"Group: {len(group_targets_used)}")
                    if indiv_targets_used:
                        parts.append(f"Individual: {len(indiv_targets_used)} center member(s)")
                    suffix = f" ({len(failed)} failed)" if failed else ""
                    dispatch_status = f"SENT [{', '.join(parts)}]{suffix}"
                else:
                    dispatch_status = (
                        f"FAILED to deliver Fiber Node alert to {len(dispatch_map)} target(s) "
                        "(check WhatsApp session / logs)"
                    )
            else:
                dispatch_status = "NO_TARGETS (All routing rules muted for selected report)"
                print("  [!] Notice: No enabled routing targets for this report.")

    # Cache latest messages for web dashboard (both divisions)
    try:
        import json
        with open(OUTPUT_DIR / "fiber_node_messages.json", "w", encoding="utf-8") as f:
            json.dump({
                "updated_at": now_str,
                "messages": all_alert_messages,
                "total_breaches": total_breaches,
            }, f, indent=2)
    except Exception:
        pass

    print(f"[CYCLE END] Result: {dispatch_status}\n")
    return {
        "status": "OK" if dispatch_ok else "ERROR",
        "message": "" if dispatch_ok else dispatch_status,
        "total_breaches": selected_breaches,
        "adl_breaches": analysis["total_adl_nodes"],
        "adtv_breaches": analysis["total_adtv_nodes"],
        "dispatch_status": dispatch_status,
        "image_path": str(img_path),
        "alert_text": alert_text,
        "alert_messages": alert_messages,
    }
