import json
import os
import re
import sys
from pathlib import Path
from dotenv import load_dotenv

BASE_DIR = Path(__file__).parent.resolve()
load_dotenv(BASE_DIR / ".env")


def _resolve_data_dir() -> Path:
    """Resolve local persistent data directory (defaults to gitignored ./data)."""
    custom_dir = (os.getenv("OUTAGE_DATA_DIR") or os.getenv("DATA_DIR") or "").strip()
    if custom_dir:
        candidate = Path(custom_dir).expanduser()
        if not candidate.is_absolute():
            candidate = (BASE_DIR / candidate).resolve()
        return candidate
    return BASE_DIR / "data"


# --- Directory Paths ---
DATA_DIR = _resolve_data_dir()
OUTPUT_DIR = BASE_DIR / "output"
LOGS_DIR = BASE_DIR / "logs"

DATA_DIR.mkdir(parents=True, exist_ok=True)
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
LOGS_DIR.mkdir(parents=True, exist_ok=True)

# Allow optional local .env inside DATA_DIR without overriding root .env
load_dotenv(DATA_DIR / ".env", override=False)


# --- Region Configuration ---
def _load_region_config() -> dict[str, str]:
    """Load region configuration, preferring gitignored DATA_DIR/region.json over repo default."""
    for config_path in (DATA_DIR / "region.json", BASE_DIR / "region.json"):
        if config_path.exists():
            try:
                payload = json.loads(config_path.read_text(encoding="utf-8"))
                if isinstance(payload, dict):
                    return {
                        "region_id": str(payload.get("region_id", "thrissur")).strip().lower(),
                        "region_name": str(payload.get("region_name", "Thrissur")).strip(),
                        "softcode_region": str(payload.get("softcode_region", "Thrissur")).strip(),
                    }
            except Exception:
                pass
    return {
        "region_id": "thrissur",
        "region_name": "Thrissur",
        "softcode_region": "Thrissur",
    }

REGION_CONFIG = _load_region_config()
DEFAULT_REGION_ID = REGION_CONFIG.get("region_id", "thrissur")
DEFAULT_REGION_NAME = REGION_CONFIG.get("region_name", "Thrissur")
TARGET_REGION = REGION_CONFIG.get("softcode_region", "Thrissur")

# --- Portal URLs ---
SOFTCODE_PORTAL_URL = "https://portal.asianet.co.in/portal/"
CRMS_URL = "https://portal.asianet.co.in/crms/"
ADL_PENDING_URL = "https://portal.asianet.co.in/crms/serversideDatatable?RptCode=RFCRM014"
ADTV_PENDING_URL = "https://portal.asianet.co.in/crms/serversideDatatable?RptCode=RFCRM015"
ADL_OUTAGE_URL = "https://portal.asianet.co.in/crms/serversideDatatable?RptCode=RFCRM017"
ADTV_OUTAGE_URL = "https://portal.asianet.co.in/crms/serversideDatatable?RptCode=RFCRM018"

CRM_SSL_VERIFY = False

# --- Alert Thresholds ---
ADL_FIBER_NODE_THRESHOLD = int(os.getenv("ADL_FIBER_NODE_THRESHOLD", "3"))
ADTV_FIBER_NODE_THRESHOLD = int(os.getenv("ADTV_FIBER_NODE_THRESHOLD", "5"))

# --- Intervals ---
FIBER_NODE_INTERVAL_MINUTES = int(os.getenv("FIBER_NODE_INTERVAL_MINUTES", "45"))
OUTAGE_REPORT_INTERVAL_HOURS = int(os.getenv("OUTAGE_REPORT_INTERVAL_HOURS", "4"))

# --- Output Report Paths ---
FIBER_NODE_ALERT_IMAGE_PATH = OUTPUT_DIR / "Fiber_Node_Outage_Alert.jpg"
CRM_OUTAGE_ALERT_IMAGE_PATH = OUTPUT_DIR / "CRM_Pending_Outages_Report.jpg"

# --- Credentials ---
SOFTCODE_USER = os.getenv("SOFTCODE_USER", "").strip()
SOFTCODE_PWD = (
    os.getenv("SOFTCODE_PWD")
    or os.getenv("SOFTCODE_PASS")
    or os.getenv("SOFTCODE_PASSWORD")
    or ""
).strip()

WEB_API_TOKEN = os.getenv("WEB_API_TOKEN", "").strip()
PORT = int(os.getenv("PORT", "8301"))

# WhatsApp
CHROME_USER_DATA_DIR = DATA_DIR / "whatsapp_session"
WHATSAPP_BOT_PORT = int(os.getenv("WHATSAPP_BOT_PORT", "8300"))
WHATSAPP_BOT_URL = os.getenv("WHATSAPP_BOT_URL", f"http://localhost:{WHATSAPP_BOT_PORT}").strip()
WHATSAPP_BOT_TOKEN = os.getenv("WHATSAPP_BOT_TOKEN", "asianet").strip()
WHATSAPP_GROUPS = [
    g.strip()
    for g in os.getenv("WHATSAPP_GROUPS", "NW Team TCR- REGION").split(",")
    if g.strip()
]

# Database Path
DB_PATH = DATA_DIR / "outage_alert.db"

# --- Telegram Bot Configuration ---
def _parse_bool_env(name: str, default: bool) -> bool:
    """Parse boolean toggle env vars (true/on/1/yes vs false/off/0/no)."""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    val = raw.strip().lower()
    if val in ("1", "true", "yes", "y", "on", "enable", "enabled"):
        return True
    if val in ("0", "false", "no", "n", "off", "disable", "disabled"):
        return False
    return default


TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_ENABLED = _parse_bool_env("TELEGRAM_ENABLED", default=bool(TELEGRAM_BOT_TOKEN))
raw_tg_users = os.getenv("TELEGRAM_ALLOWED_USERS", "").strip()
TELEGRAM_ALLOWED_USERS = [
    int(u.strip()) for u in raw_tg_users.split(",") if u.strip().isdigit()
]
TELEGRAM_DEFAULT_CHAT_ID = os.getenv("TELEGRAM_DEFAULT_CHAT_ID", "").strip()
TELEGRAM_TEST_PHONE = os.getenv("TELEGRAM_TEST_PHONE", "").strip()
TELEGRAM_WEB_URL = os.getenv("TELEGRAM_WEB_URL", f"http://127.0.0.1:{PORT}").strip()
SYSTEMD_SERVICE_NAME = os.getenv("SYSTEMD_SERVICE_NAME", "asianet-outage-alert").strip()


def get_adl_export_query(region: str | None = None) -> str:
    clean_region = (region or TARGET_REGION).replace("'", "''")
    return (
        " SELECT SubCode,NAME,'NA' AS Address, 'NA' AS MobileNo, TICKETNO, LOGINTIME,TicketStatus,subStatus, "
        "followUpDate,followUpRemarks,modifiedBy as FollowUpBy,ComplaintType, ProblemType,ProblemSubType, "
        "reason,ProblemDescription,problemRaisedBy,UserId,SourceOfComplaint, TicketType,OutageID,category,"
        "WhyPendingDescription,probResolution, DescriptionByWhom, ReopenedRemarks, reopenedByWhom,NoofCalls,"
        "FREQ_Complaints,FibreNode, Area,Center,Region, MAC,SecondMobileNo, PhoneNo, PackageName,DaysElapsed,"
        "HoursElapsed, CallBackStatus,ASSOCIATEID, NewTicketSubCode, ClassDesc ,OutageStatus, Dues,status,"
        "teamLeaderName, RegCode,ModemType,Technology_Type,allotEname,canvassedBy, Apprecom_Analysis, "
        "canvassedByName,activatedOn,GPONSINO,[CRMS].[dbo].[New_AON_ADL_Table].[Age] as AON "
        "FROM crms.dbo.Rpt_Pending_Tickets "
        "LEFT join [CRMS].[dbo].[New_AON_ADL_Table] on [CRMS].[dbo].[New_AON_ADL_Table].BP_Code=SubCode "
        f"where 1=1 and region in ( '{clean_region}' ) and complaintType in ( 'Network' ) and problemType in ( 'Network Complaints','Onsite Visit' ) "
        "ORDER BY LOGINTIME DESC"
    )


def get_adtv_export_query(region: str | None = None) -> str:
    clean_region = (region or TARGET_REGION).replace("'", "''")
    return (
        "  SELECT     Subcode,TICKETNO, CustomerNAME,'NA' as Address,SMSNo,TICKETNO,LOGINTIME,Ticketstatus,ComplaintType,  "
        "problemType,problemSubType,ProblemRemarks,ProblemRaisedBy,WhyPendingDescription,descriptionByWhom,   "
        "ReopenedRemarks,reopenedByWhom,FibreNode,ServiceAMO,Region,TicketType, DaysElapsed,HoursElapsed,NoOfCalls,   "
        "MAC,AMCDueDt, 'NA' as MobileNo,'NA' as PhoneNo, teamLeaderName,SchemeName,CustomerAMO, AMOCHANGENAME,     "
        "AMOCHANGEDATE,Dues, SubscriberStatus, FranchiseeCode,FranchiseeType,  CostDate as UpdatedDate,  "
        "IRResPersonName as UpdatedName,CostNo,allotEname,Technology,modemType,[CRMS].[dbo].[New_AON_ACS_Table].[Age] as AON   "
        "FROM  Rpt_DTV_Pending_Tickets  "
        "LEFT  join [CRMS].[dbo].[New_AON_ACS_Table] on [CRMS].[dbo].[New_AON_ACS_Table].BP_Code=SubCode  "
        f"where 1=1  and region = '{clean_region}' and complaintType in ( 'Network' ) "
        "ORDER BY LOGINTIME DESC"
    )
