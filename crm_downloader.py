"""
crm_downloader.py
=================
Automated Softcode CRMS Downloader for Outage Alert System.
- Fast Headless HTTP Session Downloader (2-3 seconds execution).
- Playwright Chromium Fallback for browser-emulated exports.
- Downloads:
  1. ADL Pending Complaints (RFCRM014)
  2. ADTv Pending Complaints (RFCRM015)
  3. ADL Pending Outages (RFCRM017)
  4. ADTv Pending Outages (RFCRM018)
- Automatic cleanup of downloaded files older than 24 hours.
"""

import os
import re
import sys
import time
import urllib.parse
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional, Tuple

import requests
import urllib3
from playwright.sync_api import sync_playwright

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

from config import (
    CRM_SSL_VERIFY,
    DATA_DIR,
    SOFTCODE_PORTAL_URL,
    SOFTCODE_PWD,
    SOFTCODE_USER,
    TARGET_REGION,
    get_adl_export_query,
    get_adtv_export_query,
)

last_crm_error: Optional[str] = None


def cleanup_old_download_files(hours: int = 24):
    """Remove stale CRM spreadsheet exports while preserving DB, directory, and config files."""
    cutoff = datetime.now() - timedelta(hours=hours)
    export_suffixes = {".xlsx", ".xls", ".csv"}
    for p in DATA_DIR.iterdir():
        if not p.is_file():
            continue
        if p.suffix.lower() not in export_suffixes:
            continue
        name_lower = p.name.lower()
        if "employee_directory" in name_lower or name_lower.startswith("employee_"):
            continue
        if "pending" not in name_lower and "outage" not in name_lower:
            continue
        try:
            if datetime.fromtimestamp(p.stat().st_mtime) < cutoff:
                p.unlink()
        except Exception:
            pass


def get_adl_outage_query(region: str = TARGET_REGION) -> str:
    clean_reg = region.replace("'", "''")
    return (
        "SELECT id,Region,Center,area,fibreNodeName,location,complaintType,problemType,"
        "bookingComments,probableRestoration,reportedBy,status,closedBy,closedRemarks,"
        "loginTime,resolvedTime,tat,NoOfChild,NoOfFibrenode,resolutionType,NoOfsub,"
        "datediff(HOUR,logintime,resolvedTime) as TatHour "
        f"FROM VWOutageDetailsnewRR where 1=1 and region in ('{clean_reg}') "
        "ORDER BY loginTime DESC"
    )


def get_adtv_outage_query(region: str = TARGET_REGION) -> str:
    clean_reg = region.replace("'", "''")
    return (
        f"SELECT * FROM VWOutageDetailsACS where 1=1 and region in ('{clean_reg}') "
        "ORDER BY LOGINTIME DESC"
    )


# --- HTTP Session Login Helper ---

def _create_authenticated_crm_session() -> Optional[requests.Session]:
    global last_crm_error
    if not (SOFTCODE_USER and SOFTCODE_PWD):
        last_crm_error = "Softcode credentials not set in .env"
        print(f"[CRM Downloader] Error: {last_crm_error}")
        return None

    try:
        s = requests.Session()
        s.verify = CRM_SSL_VERIFY
        s.headers.update({
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36",
        })

        s.get(SOFTCODE_PORTAL_URL, timeout=15)
        login_url = "https://portal.asianet.co.in/portal/loginAuth"
        login_payload = {
            "DUser": SOFTCODE_USER,
            "Pwd": SOFTCODE_PWD,
            "DefCompanyCode": "",
        }
        res_login = s.post(login_url, data=login_payload, timeout=15)

        if "Invalid Credientials" in res_login.text or "Invalid Credentials" in res_login.text:
            last_crm_error = f"Softcode authentication failed for user '{SOFTCODE_USER}'"
            print(f"[CRM Downloader] Error: {last_crm_error}")
            return None

        redirect_url = "https://portal.asianet.co.in/portal/redirect?module=CRMS"
        s.get(redirect_url, timeout=20, allow_redirects=True)
        return s
    except Exception as e:
        last_crm_error = f"CRM connection failed: {e}"
        print(f"[CRM Downloader] Session error: {e}")
        return None


# --- 1. Pending Complaints Download (RFCRM014 & RFCRM015) ---

def download_pending_tickets(region: str = TARGET_REGION) -> Tuple[Optional[Path], Optional[Path]]:
    """Downloads fresh ADL and ADTv pending complaints workbooks."""
    global last_crm_error
    print(f"\n[CRM Downloader] Fetching Pending Complaints for region '{region}'...")
    cleanup_old_download_files(24)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    adl_path = None
    adtv_path = None

    s = _create_authenticated_crm_session()
    if s:
        try:
            # 1. ADL (RFCRM014)
            adl_query = get_adl_export_query(region)
            print("  [+] Requesting ADL Broadband (RFCRM014)...")
            res_adl = s.get(
                "https://portal.asianet.co.in/crms/getReportData",
                params={"RptCode": "RFCRM014", "dataSql": adl_query},
                timeout=60,
            )
            if res_adl.status_code == 200 and len(res_adl.content) > 1000:
                adl_path = DATA_DIR / f"ADL_Pending_{ts}.xlsx"
                adl_path.write_bytes(res_adl.content)
                print(f"  [OK] Saved ADL Pending to: {adl_path.name} ({len(res_adl.content):,} bytes)")

            # 2. ADTv (RFCRM015)
            adtv_query = get_adtv_export_query(region)
            print("  [+] Requesting ADTv Digital TV (RFCRM015)...")
            res_adtv = s.get(
                "https://portal.asianet.co.in/crms/getReportData",
                params={"RptCode": "RFCRM015", "dataSql": adtv_query},
                timeout=60,
            )
            if res_adtv.status_code == 200 and len(res_adtv.content) > 1000:
                adtv_path = DATA_DIR / f"ADTv_Pending_{ts}.xlsx"
                adtv_path.write_bytes(res_adtv.content)
                print(f"  [OK] Saved ADTv Pending to: {adtv_path.name} ({len(res_adtv.content):,} bytes)")

            if adl_path and adtv_path:
                return adl_path, adtv_path
        except Exception as e:
            print(f"  [!] HTTP Session error: {e}. Trying Playwright fallback...")

    # Fallback to Playwright
    return _download_tickets_playwright(region)


def _download_tickets_playwright(region: str = TARGET_REGION) -> Tuple[Optional[Path], Optional[Path]]:
    print("  [CRM Downloader] Running Playwright browser fallback for tickets...")
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    adl_path = None
    adtv_path = None

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page()

            page.goto(SOFTCODE_PORTAL_URL, timeout=60000)
            page.fill("input[name='DUser'], #DUser", SOFTCODE_USER)
            page.fill("input[name='Pwd'], #Pwd", SOFTCODE_PWD)
            if page.locator("#login").count() > 0:
                page.click("#login")
            else:
                page.press("input[name='Pwd']", "Enter")
            page.wait_for_load_state("networkidle")
            time.sleep(2)

            page.goto("https://portal.asianet.co.in/portal/redirect?module=CRMS", timeout=60000)
            page.wait_for_load_state("networkidle")
            time.sleep(1)

            # ADL
            try:
                adl_query = urllib.parse.quote(get_adl_export_query(region))
                url_adl = f"https://portal.asianet.co.in/crms/getReportData?RptCode=RFCRM014&dataSql={adl_query}"
                with page.expect_download(timeout=45000) as dl_info:
                    page.goto(url_adl)
                adl_path = DATA_DIR / f"ADL_Pending_{ts}.xlsx"
                dl_info.value.save_as(str(adl_path))
                print(f"  [Playwright] Saved ADL to: {adl_path.name}")
            except Exception as e:
                print(f"  [Playwright Error] ADL: {e}")

            # ADTv
            try:
                adtv_query = urllib.parse.quote(get_adtv_export_query(region))
                url_adtv = f"https://portal.asianet.co.in/crms/getReportData?RptCode=RFCRM015&dataSql={adtv_query}"
                with page.expect_download(timeout=45000) as dl_info:
                    page.goto(url_adtv)
                adtv_path = DATA_DIR / f"ADTv_Pending_{ts}.xlsx"
                dl_info.value.save_as(str(adtv_path))
                print(f"  [Playwright] Saved ADTv to: {adtv_path.name}")
            except Exception as e:
                print(f"  [Playwright Error] ADTv: {e}")

            browser.close()
    except Exception as exc:
        print(f"  [Playwright Fatal Error] {exc}")

    return adl_path, adtv_path


# --- 2. Pending Outages Download (RFCRM017 & RFCRM018) ---

def download_pending_outages(region: str = TARGET_REGION) -> Tuple[Optional[Path], Optional[Path]]:
    """Downloads fresh ADL and ADTv pending outages workbooks."""
    global last_crm_error
    print(f"\n[CRM Downloader] Fetching Pending Outages for region '{region}'...")
    cleanup_old_download_files(24)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    adl_outage_path = None
    adtv_outage_path = None

    s = _create_authenticated_crm_session()
    if s:
        try:
            # 1. ADL Outage (RFCRM017)
            sql_adl_outage = get_adl_outage_query(region)
            print("  [+] Requesting ADL Outages (RFCRM017)...")
            res_adl = s.get(
                "https://portal.asianet.co.in/crms/getReportData",
                params={"RptCode": "RFCRM017", "dataSql": sql_adl_outage},
                timeout=60,
            )
            if res_adl.status_code == 200 and len(res_adl.content) > 500:
                adl_outage_path = DATA_DIR / f"ADL_Outages_{ts}.xlsx"
                adl_outage_path.write_bytes(res_adl.content)
                print(f"  [OK] Saved ADL Outages to: {adl_outage_path.name} ({len(res_adl.content):,} bytes)")

            # 2. ADTv Outage (RFCRM018)
            sql_adtv_outage = get_adtv_outage_query(region)
            print("  [+] Requesting ADTv Outages (RFCRM018)...")
            res_adtv = s.get(
                "https://portal.asianet.co.in/crms/getReportData",
                params={"RptCode": "RFCRM018", "dataSql": sql_adtv_outage},
                timeout=60,
            )
            if res_adtv.status_code == 200 and len(res_adtv.content) > 500:
                adtv_outage_path = DATA_DIR / f"ADTv_Outages_{ts}.xlsx"
                adtv_outage_path.write_bytes(res_adtv.content)
                print(f"  [OK] Saved ADTv Outages to: {adtv_outage_path.name} ({len(res_adtv.content):,} bytes)")

            if adl_outage_path and adtv_outage_path:
                return adl_outage_path, adtv_outage_path
        except Exception as e:
            print(f"  [!] HTTP Session error for Outages: {e}. Trying Playwright fallback...")

    # Fallback to Playwright
    return _download_outages_playwright(region)


def _download_outages_playwright(region: str = TARGET_REGION) -> Tuple[Optional[Path], Optional[Path]]:
    print("  [CRM Downloader] Running Playwright browser fallback for Outages...")
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    adl_outage_path = None
    adtv_outage_path = None

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page()

            page.goto(SOFTCODE_PORTAL_URL, timeout=60000)
            page.fill("input[name='DUser'], #DUser", SOFTCODE_USER)
            page.fill("input[name='Pwd'], #Pwd", SOFTCODE_PWD)
            if page.locator("#login").count() > 0:
                page.click("#login")
            else:
                page.press("input[name='Pwd']", "Enter")
            page.wait_for_load_state("networkidle")
            time.sleep(2)

            page.goto("https://portal.asianet.co.in/portal/redirect?module=CRMS", timeout=60000)
            page.wait_for_load_state("networkidle")
            time.sleep(1)

            # ADL Outages
            try:
                sql_adl = urllib.parse.quote(get_adl_outage_query(region))
                url_adl = f"https://portal.asianet.co.in/crms/getReportData?RptCode=RFCRM017&dataSql={sql_adl}"
                with page.expect_download(timeout=45000) as dl_info:
                    page.goto(url_adl)
                adl_outage_path = DATA_DIR / f"ADL_Outages_{ts}.xlsx"
                dl_info.value.save_as(str(adl_outage_path))
                print(f"  [Playwright] Saved ADL Outages to: {adl_outage_path.name}")
            except Exception as e:
                print(f"  [Playwright Error] ADL Outage: {e}")

            # ADTv Outages
            try:
                sql_adtv = urllib.parse.quote(get_adtv_outage_query(region))
                url_adtv = f"https://portal.asianet.co.in/crms/getReportData?RptCode=RFCRM018&dataSql={sql_adtv}"
                with page.expect_download(timeout=45000) as dl_info:
                    page.goto(url_adtv)
                adtv_outage_path = DATA_DIR / f"ADTv_Outages_{ts}.xlsx"
                dl_info.value.save_as(str(adtv_outage_path))
                print(f"  [Playwright] Saved ADTv Outages to: {adtv_outage_path.name}")
            except Exception as e:
                print(f"  [Playwright Error] ADTv Outage: {e}")

            browser.close()
    except Exception as exc:
        print(f"  [Playwright Fatal Error] {exc}")

    return adl_outage_path, adtv_outage_path


def get_latest_local_tickets() -> Tuple[Optional[Path], Optional[Path]]:
    """Returns most recent local downloaded ticket files if present."""
    adl_files = sorted(DATA_DIR.glob("ADL_Pending_*.xlsx"), key=lambda p: p.stat().st_mtime, reverse=True)
    adtv_files = sorted(DATA_DIR.glob("ADTv_Pending_*.xlsx"), key=lambda p: p.stat().st_mtime, reverse=True)
    return (adl_files[0] if adl_files else None, adtv_files[0] if adtv_files else None)


def get_latest_local_outages() -> Tuple[Optional[Path], Optional[Path]]:
    """Returns most recent local downloaded outage files if present."""
    adl_files = sorted(DATA_DIR.glob("ADL_Outages_*.xlsx"), key=lambda p: p.stat().st_mtime, reverse=True)
    adtv_files = sorted(DATA_DIR.glob("ADTv_Outages_*.xlsx"), key=lambda p: p.stat().st_mtime, reverse=True)
    return (adl_files[0] if adl_files else None, adtv_files[0] if adtv_files else None)
