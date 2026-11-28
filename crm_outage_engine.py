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
    CRM_OUTAGE_ALERT_IMAGE_PATH,
    DEFAULT_REGION_ID,
    DEFAULT_REGION_NAME,
    OUTPUT_DIR,
    TARGET_REGION,
)
from crm_downloader import download_pending_outages, get_latest_local_outages
from whatsapp_sender import flash_report_image, send_personalized_whatsapp_messages, send_whatsapp_text_messages


def clean_center_name(raw_val: Any) -> str:
    """Cleans center/AMO names by stripping codes like (HE01) or (HA02) and formatting."""
    s = str(raw_val or "").strip()
    s = re.sub(r"\s*\([^)]*\)", "", s).strip()
    if not s:
        return "Unknown"
    # If all uppercase (like IRINJALAKUDA), title-case to Irinjalakuda
    # If already mixed case (like Kodungalloor), preserve it
    return s.title() if s.isupper() else s


def _pick_row_center(row: Any, cols: Tuple[str, ...]) -> str:
    """Returns the first non-NaN, non-blank stripped value across candidate columns."""
    for col in cols:
        val = row.get(col)
        if val is None or pd.isna(val):
            continue
        s = str(val).strip()
        if s and s.lower() != "nan":
            return s
    return "-"


def analyze_crm_outages(
    df_adl_outages: pd.DataFrame,
    df_adtv_outages: pd.DataFrame,
) -> Dict[str, Any]:
    """
    Cleans and filters active pending outages across ADL and ADTv.
    Compiles both divisions into a single unified list grouped by Center for Excel-style reporting.
    """
    df_adl = df_adl_outages.copy()
    df_adtv = df_adtv_outages.copy()

    df_adl.columns = [str(c).strip().upper() for c in df_adl.columns]
    df_adtv.columns = [str(c).strip().upper() for c in df_adtv.columns]

    active_adl: List[Dict[str, Any]] = []
    active_adtv: List[Dict[str, Any]] = []
    all_pending: List[Dict[str, Any]] = []

    # 1. Process ADL Outages (AREA holds exact center e.g. 'Trichur South'; CENTER holds coarse hub 'Thrissur')
    if len(df_adl) > 0 and "STATUS" in df_adl.columns:
        for _, r in df_adl.iterrows():
            status = str(r.get("STATUS", "")).strip()
            if status.lower() in ("closed", "resolved"):
                continue

            outage_id = str(r.get("ID", "")).strip()
            raw_center = _pick_row_center(r, ("AREA", "CENTER"))
            center = clean_center_name(raw_center)
            login_time = str(r.get("LOGINTIME", "-")).strip()

            item = {
                "division": "ADL",
                "center": center,
                "raw_center": raw_center,
                "outage_id": outage_id,
                "login_time": login_time,
                "status": status or "Pending",
                "node": str(r.get("FIBRENODENAME", "-")).strip(),
                "location": str(r.get("LOCATION", "-")).strip(),
                "problem": str(r.get("PROBLEMTYPE", "Network Issue")).strip(),
                "restoration": str(r.get("PROBABLERESTORATION", "-")).strip(),
            }
            active_adl.append(item)
            all_pending.append(item)

    # 2. Process ADTv Outages
    if len(df_adtv) > 0 and "STATUS" in df_adtv.columns:
        for _, r in df_adtv.iterrows():
            status = str(r.get("STATUS", "")).strip()
            if status.lower() in ("closed", "resolved"):
                continue

            outage_id = str(r.get("ID", "")).strip()
            raw_center = _pick_row_center(r, ("AREA", "SERVICEAMO", "CENTER"))
            center = clean_center_name(raw_center)
            login_time = str(r.get("LOGINTIME", "-")).strip()

            item = {
                "division": "ADTv",
                "center": center,
                "raw_center": raw_center,
                "outage_id": outage_id,
                "login_time": login_time,
                "status": status or "Pending",
                "node": str(r.get("FIBRENODENAME", "-")).strip(),
                "location": str(r.get("LOCATION", "-")).strip(),
                "problem": str(r.get("PROBLEMTYPE", "Network Issue")).strip(),
                "restoration": str(r.get("PROBABLERESTORATION", "-")).strip(),
            }
            active_adtv.append(item)
            all_pending.append(item)

    # Group by Center:
    by_center = defaultdict(list)
    for o in all_pending:
        by_center[o["center"]].append(o)

    # Sort outages inside each center by login_time descending (newest first)
    for c in by_center:
        by_center[c].sort(key=lambda x: str(x["login_time"]), reverse=True)

    # Sort centers by outage count descending, then alphabetically
    grouped_centers = sorted(by_center.items(), key=lambda item: (-len(item[1]), item[0]))

    return {
        "adl_outages": active_adl,
        "adtv_outages": active_adtv,
        "all_outages": all_pending,
        "grouped_centers": grouped_centers,
        "total_adl": len(active_adl),
        "total_adtv": len(active_adtv),
        "total_outages": len(all_pending),
    }


def format_outage_time(raw_time: Any) -> str:
    """
    Formats raw login time to 'DD-MM-YYYY  HH:MM'.
    e.g. '2026-11-26 09:17:00.0' -> '26-11-2026  09:17'
    """
    if not raw_time or pd.isna(raw_time):
        return "-"
    time_str = str(raw_time).strip()
    for fmt in (
        "%Y-%m-%d %H:%M:%S.%f",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%d-%m-%Y %H:%M:%S",
        "%d/%m/%Y %H:%M:%S",
        "%d/%m/%Y %H:%M",
        "%d-%m-%Y %H:%M",
    ):
        try:
            dt = datetime.strptime(time_str, fmt)
            return dt.strftime("%d-%m-%Y  %H:%M")
        except ValueError:
            pass
    try:
        ts = pd.to_datetime(time_str)
        if not pd.isna(ts):
            return ts.strftime("%d-%m-%Y  %H:%M")
    except Exception:
        pass
    return time_str


def build_crm_outage_service_message(
    service_name: str,
    outages: List[Dict[str, Any]],
) -> Optional[str]:
    """
    Builds the exact customer message format for a single service (ADL or ADTv).
    Format:
    *🛑 {service_name} Outage Pending*

    📍 *IRINJALAKUDA*

       • Outage ID *104761* 
        Log in Time *26-11-2026  09:17*

       • Outage ID *104767* 
        Log in Time *26-11-2026  10:31*

    Returns None if there are no pending outages (no alert required).
    """
    if not outages:
        return None

    by_center = defaultdict(list)
    for o in outages:
        center_name = o.get("center", "-").strip()
        by_center[center_name].append(o)

    # Sort each center's outages by login_time ascending (oldest pending first)
    for c in by_center:
        by_center[c].sort(key=lambda x: str(x.get("login_time", "")))

    lines = [f"*🛑 {service_name} Outage Pending*", ""]

    center_items = list(by_center.items())
    for c_idx, (center, center_outages) in enumerate(center_items):
        lines.append(f"📍 *{center.upper()}*")
        lines.append("")
        for o_idx, o in enumerate(center_outages):
            oid = str(o.get("outage_id", "-")).strip()
            raw_time = o.get("login_time", "-")
            formatted_time = format_outage_time(raw_time)
            lines.append(f"   • Outage ID *{oid}* ")
            lines.append(f"    Log in Time *{formatted_time}*")
            if o_idx < len(center_outages) - 1:
                lines.append("")
        if c_idx < len(center_items) - 1:
            lines.append("")

    return "\n".join(lines)


def get_crm_outage_whatsapp_messages(
    analysis: Dict[str, Any],
) -> List[str]:
    """
    Returns separate messages for ADL and ADTv:
    - ADL message (only if ADL has pending outages)
    - ADTv message (only if ADTv has pending outages)
    If a service has no pending outages, no alert is generated for that service.
    """
    messages: List[str] = []

    # 1. ADL Outage message
    adl_outages = analysis.get("adl_outages", [])
    adl_msg = build_crm_outage_service_message("ADL", adl_outages)
    if adl_msg:
        messages.append(adl_msg)

    # 2. ADTv Outage message
    adtv_outages = analysis.get("adtv_outages", [])
    adtv_msg = build_crm_outage_service_message("ADTv", adtv_outages)
    if adtv_msg:
        messages.append(adtv_msg)

    return messages


def format_crm_outages_whatsapp_message(
    analysis: Dict[str, Any],
    region_name: str = DEFAULT_REGION_NAME,
) -> str:
    """Builds the combined preview text for UI display."""
    msgs = get_crm_outage_whatsapp_messages(analysis)
    if not msgs:
        return "All Normal (No pending outages in CRM)."
    return "\n\n────────────────────────────\n\n".join(msgs)


def build_center_crm_outage_messages(
    analysis: Dict[str, Any],
    region_id: str = DEFAULT_REGION_ID,
    division_filter: Optional[str] = None,
) -> Dict[str, List[str]]:
    """
    Maps each center's pending CRM outages to its active directory team members'
    WhatsApp numbers so each member receives only their center(s)'s outages.
    Optionally restricts to 'ADL' or 'ADTV' via division_filter.
    """
    per_phone: Dict[str, Dict[str, Any]] = {}
    div = division_filter.strip().upper() if division_filter else None

    def _assign(service_key: str, outage_items: List[Dict[str, Any]]):
        for o in outage_items:
            center = o.get("center", "")
            raw_c = o.get("raw_center", "")
            oid = str(o.get("outage_id", "")).strip()
            recipients = db_manager.get_recipients_for_center([center, raw_c], region_id=region_id)
            for emp in recipients:
                phone = emp.get("phone", "")
                if not phone:
                    continue
                bucket = per_phone.setdefault(phone, {"adl": [], "adtv": [], "seen_adl": set(), "seen_adtv": set()})
                seen_key = f"seen_{service_key}"
                dedup_token = (center, oid)
                if dedup_token not in bucket[seen_key]:
                    bucket[seen_key].add(dedup_token)
                    bucket[service_key].append(o)

    if div in (None, "ADL"):
        _assign("adl", analysis.get("adl_outages", []))
    if div in (None, "ADTV"):
        _assign("adtv", analysis.get("adtv_outages", []))

    result: Dict[str, List[str]] = {}
    for phone, bucket in per_phone.items():
        msgs: List[str] = []
        adl_msg = build_crm_outage_service_message("ADL", bucket["adl"])
        if adl_msg:
            msgs.append(adl_msg)
        adtv_msg = build_crm_outage_service_message("ADTv", bucket["adtv"])
        if adtv_msg:
            msgs.append(adtv_msg)
        if msgs:
            result[phone] = msgs
    return result


def build_outage_table_html(
    title: str,
    grouped_centers: List[Tuple[str, List[Dict[str, Any]]]],
) -> str:
    """
    Builds pixel-perfect HTML table matching user's Excel specifications:
    - Title banner: #FFC000 (Gold/Amber)
    - Column headers: #D9E1F2 (Light Blue)
    - Columns: Center | Division | Outage ID | Log in Time
    - Borders: 1px solid #000000 (Black)
    - Center cell merged with rowspan across multiple outages
    """
    if not grouped_centers:
        return f"""
        <table class="report-table">
            <thead>
                <tr><th colspan="4" class="title-cell">{html.escape(title)}</th></tr>
                <tr>
                    <th class="col-center">Center</th>
                    <th class="col-division">Division</th>
                    <th class="col-id">Outage ID</th>
                    <th class="col-time">Log in Time</th>
                </tr>
            </thead>
            <tbody>
                <tr>
                    <td colspan="4" class="empty-cell">
                        No Pending Outages Reported in CRM
                    </td>
                </tr>
            </tbody>
        </table>"""

    tbody = ""
    for center, outages in grouped_centers:
        rspan = len(outages)
        for idx, item in enumerate(outages):
            tbody += "<tr>"
            if idx == 0:
                rowspan_attr = f' rowspan="{rspan}"' if rspan > 1 else ""
                tbody += f'<td{rowspan_attr} class="data-center"><strong>{html.escape(center)}</strong></td>'
            tbody += f'<td class="data-division">{html.escape(item["division"])}</td>'
            tbody += f'<td class="data-id">{html.escape(str(item["outage_id"]))}</td>'
            tbody += f'<td class="data-time">{html.escape(str(item["login_time"]))}</td>'
            tbody += "</tr>\n"

    return f"""
    <table class="report-table">
        <thead>
            <tr><th colspan="4" class="title-cell">{html.escape(title)}</th></tr>
            <tr>
                <th class="col-center">Center</th>
                <th class="col-division">Division</th>
                <th class="col-id">Outage ID</th>
                <th class="col-time">Log in Time</th>
            </tr>
        </thead>
        <tbody>
            {tbody}
        </tbody>
    </table>"""


def render_crm_outages_report_image(
    analysis: Dict[str, Any],
    region_name: str = DEFAULT_REGION_NAME,
    dest_path: Optional[Path] = None,
) -> Path:
    """
    Renders pixel-perfect High-DPI JPEG report matching Excel specifications:
    - Exact color codes (#FFC000 title, #D9E1F2 column headers, #000000 borders)
    - Unified table with Division (ADL / ADTv)
    - Merged Center cells for multi-outage centers
    """
    dest = dest_path or CRM_OUTAGE_ALERT_IMAGE_PATH
    dest.parent.mkdir(parents=True, exist_ok=True)
    now_str = datetime.now().strftime("%d-%b-%Y %I:%M %p")

    grouped = analysis.get("grouped_centers", [])
    table_html = build_outage_table_html("Pending Outage Report", grouped)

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
            gap: 16px;
            background: #ffffff;
        }}
        .report-table {{
            border-collapse: collapse;
            width: 580px;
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
        th.col-center, th.col-division, th.col-id, th.col-time {{
            background-color: #D9E1F2 !important;
            color: #000000 !important;
            font-weight: bold;
            font-size: 14px;
            padding: 5px 8px;
            border: 1px solid #000000;
        }}
        th.col-center {{ width: 32%; text-align: left; }}
        th.col-division {{ width: 18%; text-align: left; }}
        th.col-id {{ width: 20%; text-align: right; }}
        th.col-time {{ width: 30%; text-align: left; }}

        .data-center {{
            background-color: #FFFFFF;
            color: #000000;
            font-weight: bold;
            vertical-align: middle;
            text-align: left;
            padding: 4px 8px;
            border: 1px solid #000000;
            font-size: 13px;
        }}
        .data-division {{
            background-color: #FFFFFF;
            color: #000000;
            font-weight: normal;
            vertical-align: middle;
            text-align: left;
            padding: 4px 8px;
            border: 1px solid #000000;
            font-size: 13px;
        }}
        .data-id {{
            background-color: #FFFFFF;
            color: #000000;
            font-weight: normal;
            vertical-align: middle;
            text-align: right;
            padding: 4px 8px;
            border: 1px solid #000000;
            font-size: 13px;
        }}
        .data-time {{
            background-color: #FFFFFF;
            color: #000000;
            font-weight: normal;
            vertical-align: middle;
            text-align: left;
            padding: 4px 8px;
            border: 1px solid #000000;
            font-size: 13px;
            white-space: nowrap;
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
            margin-top: -8px;
            margin-right: 4px;
        }}
    </style>
</head>
<body>
    <div class="report-wrapper">
        {table_html}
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

    print(f"[CRM Outage Engine] Exact Excel-Style Outage Image rendered: {dest.name}")
    return dest


# --- Full Operational Cycle for 4-Hour CRM Outages Report ---

def execute_crm_outages_cycle(
    region_id: str = DEFAULT_REGION_ID,
    download_fresh: bool = True,
    send_whatsapp: bool = True,
    division_filter: Optional[str] = None,
) -> Dict[str, Any]:
    """Complete automated operational pipeline for CRM Pending Outage Reports (all or single division)."""
    div = division_filter.strip().upper() if division_filter else None
    div_label = "ADL" if div == "ADL" else ("ADTv" if div == "ADTV" else "ALL")
    now_str = datetime.now().strftime("%d-%b-%Y %I:%M:%S %p")
    print("\n" + "=" * 65)
    print(f"[CYCLE START] CRM PENDING OUTAGES REPORT ({div_label}): {now_str}")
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

    # 5. Format separate WhatsApp text messages (exact format requested, no image)
    adl_msg = build_crm_outage_service_message("ADL", analysis.get("adl_outages", []))
    adtv_msg = build_crm_outage_service_message("ADTv", analysis.get("adtv_outages", []))
    all_outage_messages = [m for m in (adl_msg, adtv_msg) if m]
    if div == "ADL":
        outage_messages = [adl_msg] if adl_msg else []
        selected_outages = analysis["total_adl"]
    elif div == "ADTV":
        outage_messages = [adtv_msg] if adtv_msg else []
        selected_outages = analysis["total_adtv"]
    else:
        outage_messages = all_outage_messages
        selected_outages = total_outages

    outage_text = "\n\n────────────────────────────\n\n".join(outage_messages) if outage_messages else "All Normal (No pending outages in CRM)."

    # 6. Dispatch to WhatsApp if enabled (TEXT ONLY, NO IMAGE as requested)
    dispatch_status = "SKIPPED"
    dispatch_ok = True
    if send_whatsapp:
        if not outage_messages:
            dispatch_status = "CLEAN (No pending outages; alert suppressed)"
            print("  [+] No pending outages in CRM. Alert dispatch suppressed.")
        else:
            div_specs: List[Tuple[str, str, Optional[str]]] = []
            if div in (None, "ADL"):
                div_specs.append(("ADL", "adl_outage", adl_msg))
            if div in (None, "ADTV"):
                div_specs.append(("ADTV", "adtv_outage", adtv_msg))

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
                    c_map = build_center_crm_outage_messages(
                        analysis,
                        region_id=region_id,
                        division_filter=d_code,
                    )
                    for phone, p_msgs in c_map.items():
                        dispatch_map.setdefault(phone, []).extend(p_msgs)
                        indiv_targets_used.add(phone)

            if dispatch_map:
                print(
                    f"  [+] Dispatching CRM Outage ({div_label}) alerts to {len(group_targets_used)} group(s) "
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
                        f"FAILED to deliver CRM Outages alert to {len(dispatch_map)} target(s) "
                        "(check WhatsApp session / logs)"
                    )
            else:
                dispatch_status = "NO_TARGETS (All routing rules muted for selected report)"
                print("  [!] Notice: No enabled routing targets for this report.")

    # Cache latest messages for web dashboard (both divisions)
    try:
        import json
        with open(OUTPUT_DIR / "crm_outage_messages.json", "w", encoding="utf-8") as f:
            json.dump({
                "updated_at": now_str,
                "messages": all_outage_messages,
                "total_outages": total_outages,
            }, f, indent=2)
    except Exception:
        pass

    print(f"[CYCLE END] Result: {dispatch_status}\n")
    return {
        "status": "OK" if dispatch_ok else "ERROR",
        "message": "" if dispatch_ok else dispatch_status,
        "total_outages": selected_outages,
        "adl_outages": analysis["total_adl"],
        "adtv_outages": analysis["total_adtv"],
        "dispatch_status": dispatch_status,
        "image_path": str(img_path),
        "alert_text": outage_text,
        "alert_messages": outage_messages,
    }
