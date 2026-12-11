import argparse
import asyncio
import base64
import csv
import json
import logging
import os
import re
import shutil
import sys
import threading
from datetime import datetime, timedelta, timezone
from logging.handlers import RotatingFileHandler
from urllib.parse import urljoin, urlsplit, urlunsplit

from dotenv import load_dotenv
from playwright.async_api import async_playwright

try:
    import gspread
except ImportError:
    gspread = None

try:
    from google.oauth2.service_account import Credentials as GoogleServiceAccountCredentials
except ImportError:
    GoogleServiceAccountCredentials = None

try:
    import pyotp
except ImportError:
    pyotp = None


def _load_env_file(override: bool = False):
    cwd_env = os.path.join(os.getcwd(), ".env")
    if os.path.exists(cwd_env):
        load_dotenv(dotenv_path=cwd_env, override=override)
    else:
        load_dotenv(override=override)


# --- LOAD ENVIRONMENT VARIABLES ---
_load_env_file()


def _parse_positive_int(value: str | None, default: int = 2) -> int:
    try:
        parsed = int(value) if value is not None else default
        return parsed if parsed >= 1 else default
    except (TypeError, ValueError):
        return default


def _parse_nonneg_int(value: str | None, default: int) -> int:
    try:
        parsed = int(value) if value is not None else default
        return parsed if parsed >= 0 else default
    except (TypeError, ValueError):
        return default


def _default_captcha_wait_seconds() -> int:
    is_ci = (
        os.getenv("CI", "false").lower() == "true"
        or os.getenv("GITHUB_ACTIONS", "false").lower() == "true"
    )
    if is_ci:
        return 0
    return 120


def _is_terminal_skip_status(status: str | None) -> bool:
    s = (status or "").strip().lower()
    return not s.startswith(("blocked", "failed", "error"))


def _is_valid_webhook(url: str | None) -> bool:
    if not url:
        return False
    cleaned = url.strip()
    return bool(cleaned) and "YOUR_WEBHOOK_HERE" not in cleaned


def find_brave_executable() -> str | None:
    """Finds Brave Browser executable across standard Windows/macOS/Linux locations."""
    candidates = []
    if os.name == "nt":
        for env_key in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
            base = os.environ.get(env_key)
            if base:
                candidates.append(
                    os.path.join(base, "BraveSoftware", "Brave-Browser", "Application", "brave.exe")
                )
    elif sys.platform == "darwin":
        candidates.append("/Applications/Brave Browser.app/Contents/MacOS/Brave Browser")
    else:
        for name in ("brave-browser", "brave"):
            found = shutil.which(name)
            if found:
                candidates.append(found)
        candidates.extend(["/usr/bin/brave-browser", "/usr/bin/brave"])

    for path in candidates:
        if path and os.path.exists(path):
            return path
    return None


def find_chrome_executable() -> str | None:
    """Finds Google Chrome executable across standard Windows/macOS/Linux locations."""
    candidates = []
    if os.name == "nt":
        for env_key in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
            base = os.environ.get(env_key)
            if base:
                candidates.append(
                    os.path.join(base, "Google", "Chrome", "Application", "chrome.exe")
                )
    elif sys.platform == "darwin":
        candidates.append("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
    else:
        for name in ("google-chrome", "google-chrome-stable", "chromium"):
            found = shutil.which(name)
            if found:
                candidates.append(found)

    for path in candidates:
        if path and os.path.exists(path):
            return path
    return None


def resolve_browser_launch(is_ci: bool | None = None) -> tuple[str | None, str | None]:
    """Resolves (channel, executable_path) from env vars, defaulting locally to Brave if installed."""
    custom_exec = (os.getenv("BROWSER_EXECUTABLE_PATH") or "").strip()
    if custom_exec:
        if os.path.exists(custom_exec):
            return None, custom_exec
        logger.warning(f"BROWSER_EXECUTABLE_PATH '{custom_exec}' does not exist; ignoring.")

    if is_ci is None:
        is_ci = (
            os.getenv("CI", "false").lower() == "true"
            or os.getenv("GITHUB_ACTIONS", "false").lower() == "true"
        )

    raw_channel = os.getenv("BROWSER_CHANNEL")
    if raw_channel is None:
        if is_ci:
            return None, None
        brave_path = find_brave_executable()
        if brave_path:
            return None, brave_path
        return "chrome", None

    chosen = raw_channel.strip()
    lower = chosen.lower()
    if lower in ("", "none", "chromium", "null"):
        return None, None
    if lower == "brave":
        brave_path = find_brave_executable()
        if brave_path:
            return None, brave_path
        logger.warning("Brave executable not found; falling back to Playwright Chromium.")
        return None, None
    return chosen, None


def normalize_cookies(raw_data) -> list[dict]:
    """Normalizes Playwright storage_state dicts or browser cookie-exporter JSON arrays."""
    if isinstance(raw_data, dict):
        items = raw_data.get("cookies", [])
    elif isinstance(raw_data, list):
        items = raw_data
    else:
        return []

    same_site_map = {
        "no_restriction": "None",
        "none": "None",
        "lax": "Lax",
        "strict": "Strict",
    }

    normalized = []
    for raw in items:
        if not isinstance(raw, dict):
            continue
        name = raw.get("name")
        value = raw.get("value")
        domain = raw.get("domain")
        url = raw.get("url")
        if not name or value is None or (not domain and not url):
            continue

        cookie: dict = {
            "name": str(name),
            "value": str(value),
        }
        if url:
            cookie["url"] = str(url)
        else:
            cookie["domain"] = str(domain)
            cookie["path"] = str(raw.get("path") or "/")

        if "httpOnly" in raw:
            cookie["httpOnly"] = bool(raw["httpOnly"])

        secure = bool(raw.get("secure", False))
        if cookie["name"].startswith(("__Secure-", "__Host-")):
            secure = True

        raw_ss = str(raw.get("sameSite") or "").strip().lower()
        mapped_ss = same_site_map.get(raw_ss)
        if mapped_ss:
            cookie["sameSite"] = mapped_ss
            if mapped_ss == "None":
                secure = True

        cookie["secure"] = secure

        raw_exp = raw.get("expires", raw.get("expirationDate"))
        if raw_exp is not None and not isinstance(raw_exp, bool):
            try:
                exp_val = float(raw_exp)
                if exp_val > 0:
                    cookie["expires"] = exp_val
            except (TypeError, ValueError):
                pass

        normalized.append(cookie)

    return normalized


def load_session_cookies(path: str = "epic_session.json") -> list[dict]:
    """Loads and normalizes cookies from a Playwright storage state or extension export JSON."""
    if not os.path.exists(path):
        return []
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    return normalize_cookies(data)


def has_active_epic_session(cookies: list[dict], now_ts: float | None = None) -> bool:
    """Returns True if the browser context already holds an unexpired Epic auth cookie."""
    import time

    now = time.time() if now_ts is None else now_ts
    for c in cookies or []:
        name = c.get("name") or ""
        if name in ("EPIC_SSO", "EPIC_SSO_RM", "EPIC_BEARER_TOKEN") or name.startswith("EPIC_AUTH_"):
            expires = c.get("expires")
            if expires is None or expires <= 0 or expires > now:
                return True
    return False


def _decode_secret_bytes(raw_value: str) -> bytes:
    """Decodes base64 (or raw JSON) secret text cleanly before writing any file."""
    cleaned = raw_value.strip().lstrip("\ufeff").strip()
    if cleaned.startswith(("{", "[")):
        return cleaned.encode("utf-8")
    compact = re.sub(r"\s+", "", cleaned)
    return base64.b64decode(compact, validate=True)


def is_bot_challenge_page(title: str | None, url: str | None = None) -> bool:
    """Detects Cloudflare / anti-bot interstitial pages."""
    t = (title or "").strip().lower()
    u = (url or "").strip().lower()
    return (
        "just a moment" in t
        or "attention required" in t
        or "/cdn-cgi/challenge" in u
    )


def _default_headless_mode() -> str:
    is_ci = (
        os.getenv("CI", "false").lower() == "true"
        or os.getenv("GITHUB_ACTIONS", "false").lower() == "true"
    )
    if not is_ci and (os.name == "nt" or sys.platform == "darwin"):
        return "false"
    return "true"


# --- CONFIGURATION ---
USER_DATA_DIR = os.getenv("BROWSER_DATA_DIR", "./epic_browser_data")
CREDENTIALS_FILE = os.getenv("GOOGLE_CREDENTIALS_FILE", "credentials.json")
SHEET_NAME = os.getenv("GOOGLE_SHEET_NAME", "EpicGamesLog")
SHEET_URL = (os.getenv("GOOGLE_SHEET_URL") or os.getenv("GOOGLE_SHEET_ID") or "").strip()
CSV_FILE = "claimed_games_lite.csv"  # Local fallback file
MAX_CONCURRENT_GAMES = _parse_positive_int(os.getenv("MAX_CONCURRENT_GAMES"), 2)
HEADLESS_MODE = os.getenv("HEADLESS_MODE", _default_headless_mode()).lower() == "true"
AUTO_LOGIN = os.getenv("AUTO_LOGIN", "true").lower() == "true"
CAPTCHA_WAIT_SECONDS = _parse_nonneg_int(
    os.getenv("CAPTCHA_WAIT_SECONDS"), _default_captcha_wait_seconds()
)
DISCORD_WEBHOOK_URL = os.getenv("DISCORD_WEBHOOK_URL")

# --- GLOBAL VARIABLES ---
gsheet_client = None
gsheet_sheet = None
claimed_cache = set()
LITE_MODE = False  # Flag to track if we are using CSV or Google Sheets
_sheet_lock = threading.Lock()

# Variables for Credentials (loaded dynamically in reload_config)
EPIC_EMAIL = ""
EPIC_PASSWORD = ""
EPIC_TOTP_SECRET = ""

# --- LOGGING SETUP ---
log_formatter = logging.Formatter("%(asctime)s - %(levelname)s - %(message)s")
log_handler = RotatingFileHandler(
    os.getenv("BOT_LOG_FILE", "bot.log"),
    maxBytes=5 * 1024 * 1024,
    backupCount=2,
    encoding="utf-8",
)
log_handler.setFormatter(log_formatter)

console_handler = logging.StreamHandler(sys.stdout)
console_handler.setFormatter(log_formatter)

logger = logging.getLogger("epic_bot")
logger.setLevel(logging.INFO)
logger.propagate = False
if logger.hasHandlers():
    logger.handlers.clear()
logger.addHandler(log_handler)
logger.addHandler(console_handler)

DAY_MAP = {
    "mon": 0,
    "monday": 0,
    "tue": 1,
    "tuesday": 1,
    "wed": 2,
    "wednesday": 2,
    "thu": 3,
    "thursday": 3,
    "fri": 4,
    "friday": 4,
    "sat": 5,
    "saturday": 5,
    "sun": 6,
    "sunday": 6,
}


def reload_config():
    """Refreshes configuration variables from .env and environment."""
    global EPIC_EMAIL, EPIC_PASSWORD, EPIC_TOTP_SECRET, HEADLESS_MODE, AUTO_LOGIN
    global DISCORD_WEBHOOK_URL, USER_DATA_DIR, CREDENTIALS_FILE, SHEET_NAME, SHEET_URL
    global MAX_CONCURRENT_GAMES, CAPTCHA_WAIT_SECONDS

    _load_env_file(override=True)
    EPIC_EMAIL = (os.getenv("EPIC_EMAIL") or "").strip()
    EPIC_PASSWORD = os.getenv("EPIC_PASSWORD") or ""
    EPIC_TOTP_SECRET = re.sub(r"\s+", "", os.getenv("EPIC_TOTP_SECRET") or "")
    HEADLESS_MODE = os.getenv("HEADLESS_MODE", _default_headless_mode()).lower() == "true"
    AUTO_LOGIN = os.getenv("AUTO_LOGIN", "true").lower() == "true"
    CAPTCHA_WAIT_SECONDS = _parse_nonneg_int(
        os.getenv("CAPTCHA_WAIT_SECONDS"), _default_captcha_wait_seconds()
    )
    webhook = (os.getenv("DISCORD_WEBHOOK_URL") or "").strip()
    DISCORD_WEBHOOK_URL = webhook if _is_valid_webhook(webhook) else None

    USER_DATA_DIR = os.getenv("BROWSER_DATA_DIR", "./epic_browser_data")
    CREDENTIALS_FILE = os.getenv("GOOGLE_CREDENTIALS_FILE", "credentials.json")
    SHEET_NAME = os.getenv("GOOGLE_SHEET_NAME", "EpicGamesLog")
    SHEET_URL = (os.getenv("GOOGLE_SHEET_URL") or os.getenv("GOOGLE_SHEET_ID") or "").strip()
    MAX_CONCURRENT_GAMES = _parse_positive_int(os.getenv("MAX_CONCURRENT_GAMES"), 2)


def normalize_game_url(raw_url: str) -> str:
    """Normalizes Epic store URLs to canonical scheme/host/path without query noise."""
    if not raw_url:
        return ""
    joined = urljoin("https://store.epicgames.com", raw_url.strip())
    parts = urlsplit(joined)
    clean_path = parts.path.rstrip("/") or "/"
    return urlunsplit((parts.scheme, parts.netloc, clean_path, "", ""))


def sanitize_filename(name: str, max_length: int = 80) -> str:
    """Sanitizes arbitrary titles into safe cross-platform filenames."""
    sanitized = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", name or "").strip(" .")
    if not sanitized:
        return "unknown"
    return sanitized[:max_length]


def clean_title(title: str | None) -> str:
    """Cleans scraped Epic title text while preserving normal words and years."""
    if not title:
        return "Unknown Game"
    cleaned = re.sub(r"\s+", " ", title).strip()
    # Strip trailing random offer-ID hashes containing both letters and digits (e.g. 'a1b2c3d')
    cleaned = re.sub(r"\s+(?=.*[A-Za-z])(?=.*\d)[A-Za-z0-9]{6,}$", "", cleaned)
    return cleaned.strip() or "Unknown Game"


def parse_schedule_days(days_str: str | None) -> set[int]:
    """Parses comma-separated weekdays or 'daily' into weekday ints (0=Mon..6=Sun)."""
    raw = (days_str or "thu,fri").strip().lower()
    if raw in ("daily", "all", "*"):
        return {0, 1, 2, 3, 4, 5, 6}
    parsed = set()
    for part in raw.split(","):
        token = part.strip()
        if token in DAY_MAP:
            parsed.add(DAY_MAP[token])
    return parsed or {3, 4}


def compute_next_run_utc(
    now_utc: datetime,
    days_str: str = "thu,fri",
    time_utc_str: str = "16:30",
) -> datetime:
    """Computes the next UTC datetime matching SCHEDULE_DAYS and SCHEDULE_TIME_UTC."""
    allowed_days = parse_schedule_days(days_str)
    try:
        hour_str, minute_str = (time_utc_str or "16:30").strip().split(":", 1)
        hour = max(0, min(23, int(hour_str)))
        minute = max(0, min(59, int(minute_str)))
    except (ValueError, AttributeError):
        hour, minute = 16, 30

    base = now_utc.astimezone(timezone.utc)
    for offset_days in range(0, 8):
        candidate_date = (base + timedelta(days=offset_days)).date()
        candidate = datetime(
            candidate_date.year,
            candidate_date.month,
            candidate_date.day,
            hour,
            minute,
            0,
            tzinfo=timezone.utc,
        )
        if candidate > base and candidate.weekday() in allowed_days:
            return candidate

    return base + timedelta(hours=24)


def init_csv():
    """Initialize local CSV storage and load cached URLs."""
    global claimed_cache
    with _sheet_lock:
        try:
            if not os.path.exists(CSV_FILE):
                with open(CSV_FILE, "w", newline="", encoding="utf-8") as f:
                    writer = csv.writer(f)
                    writer.writerow(["Game Name", "URL", "Timestamp", "Status"])

            with open(CSV_FILE, "r", encoding="utf-8") as f:
                reader = csv.reader(f)
                next(reader, None)  # Skip Header
                for row in reader:
                    if len(row) > 1 and row[1].strip():
                        status = row[3] if len(row) > 3 else ""
                        if _is_terminal_skip_status(status):
                            claimed_cache.add(normalize_game_url(row[1]))
            logger.info(f"📚 [Lite] Loaded {len(claimed_cache)} games from {CSV_FILE}")
        except Exception as e:
            logger.error(f"❌ Failed to init CSV: {e}")


def extract_google_sheet_id(value: str | None) -> str | None:
    """Extracts a Google Spreadsheet ID from a sharing URL or bare ID string."""
    raw = (value or "").strip()
    if not raw:
        return None
    m = re.search(r"/spreadsheets/d/([a-zA-Z0-9_-]+)", raw)
    if m:
        return m.group(1)
    if re.fullmatch(r"[a-zA-Z0-9_-]{25,}", raw):
        return raw
    return None


def init_sheets():
    """Initializes Google Sheets (or falls back to CSV Lite Mode) cleanly per run."""
    global gsheet_client, gsheet_sheet, claimed_cache, LITE_MODE

    with _sheet_lock:
        gsheet_client = None
        gsheet_sheet = None
        claimed_cache = set()
        LITE_MODE = False

    # 0. Check for Cloud Secrets (e.g. GitHub Actions / Render / Docker)
    if not os.path.exists(CREDENTIALS_FILE):
        creds_base64 = os.getenv("GOOGLE_CREDENTIALS_BASE64")
        creds_json = os.getenv("GOOGLE_CREDENTIALS_JSON")
        if creds_base64:
            try:
                decoded_creds = _decode_secret_bytes(creds_base64)
                with open(CREDENTIALS_FILE, "wb") as f:
                    f.write(decoded_creds)
                logger.info(
                    f"🔑 Restored {CREDENTIALS_FILE} from GOOGLE_CREDENTIALS_BASE64 secret."
                )
            except Exception as e:
                logger.warning(f"Failed decoding GOOGLE_CREDENTIALS_BASE64: {e}")
        elif creds_json:
            try:
                with open(CREDENTIALS_FILE, "w", encoding="utf-8") as f:
                    f.write(creds_json)
                logger.info(
                    f"🔑 Restored {CREDENTIALS_FILE} from GOOGLE_CREDENTIALS_JSON secret."
                )
            except Exception as e:
                logger.warning(f"Failed writing GOOGLE_CREDENTIALS_JSON: {e}")

    session_base64 = os.getenv("EPIC_SESSION_BASE64")
    if session_base64 and (
        not os.path.exists("epic_session.json") or os.path.getsize("epic_session.json") == 0
    ):
        try:
            decoded_session = _decode_secret_bytes(session_base64)
            with open("epic_session.json", "wb") as f:
                f.write(decoded_session)
            logger.info("🔑 Restored epic_session.json from EPIC_SESSION_BASE64 secret.")
        except Exception as e:
            logger.warning(f"Failed decoding EPIC_SESSION_BASE64: {e}")

    # 1. Check if Credentials File and Google Sheets libraries exist
    if not os.path.exists(CREDENTIALS_FILE):
        logger.warning("⚠️ Google Credentials not found. Switching to LITE MODE (CSV Storage).")
        LITE_MODE = True
        init_csv()
        return

    if gspread is None or GoogleServiceAccountCredentials is None:
        logger.warning(
            "⚠️ gspread/google-auth not available. Switching to LITE MODE (CSV Storage)."
        )
        LITE_MODE = True
        init_csv()
        return

    # 2. Try Connecting to Google Sheets via google-auth
    try:
        scope = [
            "https://www.googleapis.com/auth/spreadsheets",
            "https://www.googleapis.com/auth/drive",
        ]
        creds = GoogleServiceAccountCredentials.from_service_account_file(
            CREDENTIALS_FILE, scopes=scope
        )
        client = gspread.authorize(creds)
        sheet_id = extract_google_sheet_id(SHEET_URL) or extract_google_sheet_id(SHEET_NAME)
        sheet_label = sheet_id or SHEET_NAME
        if sheet_id:
            sheet = client.open_by_key(sheet_id).sheet1
        else:
            sheet = client.open(SHEET_NAME).sheet1

        loaded_urls = set()
        try:
            all_rows = sheet.get_all_values() if hasattr(sheet, "get_all_values") else None
            if isinstance(all_rows, list) and all_rows:
                data_rows = (
                    all_rows[1:]
                    if len(all_rows[0]) > 1 and all_rows[0][1].strip().lower() == "url"
                    else all_rows
                )
                for row in data_rows:
                    if len(row) > 1 and row[1].strip():
                        status = row[3] if len(row) > 3 else ""
                        if _is_terminal_skip_status(status):
                            loaded_urls.add(normalize_game_url(row[1]))
            else:
                urls = sheet.col_values(2)
                if urls and urls[0].lower() == "url":
                    urls = urls[1:]
                loaded_urls = {normalize_game_url(u) for u in urls if u and u.strip()}
        except Exception as e:
            logger.warning(f"⚠️ Could not load cache: {e}")

        with _sheet_lock:
            gsheet_client = client
            gsheet_sheet = sheet
            claimed_cache = loaded_urls

        logger.info(f"✅ Connected to Google Sheet: {sheet_label}")
        logger.info(f"📚 Loaded {len(claimed_cache)} existing games from sheet.")

    except Exception as e:
        logger.error(f"❌ Failed to connect to Google Sheets: {e}")
        logger.warning("⚠️ Falling back to LITE MODE (CSV Storage).")
        with _sheet_lock:
            gsheet_client = None
            gsheet_sheet = None
            LITE_MODE = True
        init_csv()


async def send_discord_alert(context, title: str, message: str, color: int = 15548997):
    """Sends an operational alert embed (e.g. session expired / CAPTCHA) to Discord."""
    if not _is_valid_webhook(DISCORD_WEBHOOK_URL):
        return
    embed_data = {
        "username": "Epic Games Bot",
        "avatar_url": "https://upload.wikimedia.org/wikipedia/commons/thumb/3/31/Epic_Games_logo.svg/1200px-Epic_Games_logo.svg.png",
        "embeds": [
            {
                "title": title,
                "description": message,
                "color": color,
                "footer": {
                    "text": f"Epic Bot • {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
                },
            }
        ],
    }
    try:
        response = await context.request.post(
            DISCORD_WEBHOOK_URL,
            data=embed_data,
            headers={"Content-Type": "application/json"},
        )
        if getattr(response, "status", 200) >= 400:
            logger.warning(f"⚠️ Discord alert returned HTTP {response.status}")
    except Exception as e:
        logger.error(f"⚠️ Failed to send Discord alert: {e}")


async def send_discord_notification(context, game_title, game_url, status="Claimed"):
    if not _is_valid_webhook(DISCORD_WEBHOOK_URL):
        return
    color = 5763719 if status == "Claimed" else 15548997
    embed_data = {
        "username": "Epic Games Bot",
        "avatar_url": "https://upload.wikimedia.org/wikipedia/commons/thumb/3/31/Epic_Games_logo.svg/1200px-Epic_Games_logo.svg.png",
        "embeds": [
            {
                "title": f"🎉 Free Game Status: {game_title}",
                "url": game_url,
                "color": color,
                "fields": [
                    {
                        "name": "Status",
                        "value": f"✅ {status}" if status == "Claimed" else f"⚠️ {status}",
                        "inline": True,
                    },
                    {
                        "name": "Time",
                        "value": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                        "inline": True,
                    },
                ],
                "footer": {"text": "Automated by Amit's Bot 🚀"},
            }
        ],
    }
    try:
        response = await context.request.post(
            DISCORD_WEBHOOK_URL,
            data=embed_data,
            headers={"Content-Type": "application/json"},
        )
        if getattr(response, "status", 200) >= 400:
            logger.warning(
                f"⚠️ Discord webhook returned HTTP {response.status} for: {game_title}"
            )
        else:
            logger.info(f"🔔 Rich Discord Notification sent for: {game_title}")
    except Exception as e:
        logger.error(f"⚠️ Failed to send Discord notification: {e}")


def log_to_sheet_sync(game_name: str, url: str, status: str):
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    normalized_url = normalize_game_url(url)

    with _sheet_lock:
        claimed_cache.add(normalized_url)

        if LITE_MODE:
            try:
                with open(CSV_FILE, "a", newline="", encoding="utf-8") as f:
                    writer = csv.writer(f)
                    writer.writerow([game_name, normalized_url, timestamp, status])
                logger.info(f"📄 [Lite] Logged to CSV: {game_name} ({status})")
            except Exception as e:
                logger.error(f"❌ Failed to log to CSV: {e}")
        else:
            if gsheet_sheet:
                try:
                    gsheet_sheet.append_row([game_name, normalized_url, timestamp, status])
                    logger.info(f"📄 Logged to Google Sheet: {game_name} ({status})")
                except Exception as e:
                    logger.error(f"❌ Failed to log to Google Sheet: {e}")


async def log_to_sheet(game_name: str, url: str, status: str = "Claimed"):
    await asyncio.to_thread(log_to_sheet_sync, game_name, url, status)


def is_free_checkout_text(frame_text: str) -> bool:
    """Verifies checkout modal final total/payable lines do not show a non-zero price."""
    if not frame_text:
        return True

    label_only_re = re.compile(
        r"^(?:your\s+)?(?:total(?:\s+(?:price|cost|due|amount))?|you\s+pay|amount\s+due)\s*[:\-]?\s*$",
        re.IGNORECASE,
    )
    label_with_value_re = re.compile(
        r"^(?:your\s+)?(?:total(?:\s+(?:price|cost|due|amount))?|you\s+pay|amount\s+due)(?:\s*[:\-]|\s+)(.+)$",
        re.IGNORECASE,
    )
    zero_amount_re = re.compile(
        r"\bfree\b|(?:^|\D)0[.,]00(?:\D|$)|[$€£¥₹]\s*0(?:\s|$)|^\s*0(?:\s*(?:USD|EUR|GBP|INR|CAD|AUD))?\s*$",
        re.IGNORECASE,
    )
    nonzero_amount_re = re.compile(
        r"(?:[$€£¥₹]\s*(?:0[.,](?:0[1-9]|[1-9]\d)|[1-9]\d*(?:[.,]\d{1,3})*))|(?:\b(?:0[.,](?:0[1-9]|[1-9]\d)|[1-9]\d*[.,]\d{2})\s*(?:USD|EUR|GBP|INR|CAD|AUD)?\b)",
        re.IGNORECASE,
    )

    lines = [line.strip() for line in frame_text.splitlines() if line.strip()]
    matched_total_line = False
    for idx, line in enumerate(lines):
        if label_only_re.match(line):
            value_text = lines[idx + 1] if idx + 1 < len(lines) else ""
        else:
            m = label_with_value_re.match(line)
            if not m:
                continue
            value_text = m.group(1)

        matched_total_line = True
        if zero_amount_re.search(value_text):
            continue
        if nonzero_amount_re.search(value_text):
            return False

    # Support redesigned checkout modal without 'Total' label (e.g. '₹0.00\nThis is free.')
    if not matched_total_line:
        currency_or_decimal_nonzero = re.compile(
            r"(?:[$€£¥₹]\s*(?:0[.,](?:0[1-9]|[1-9]\d)|[1-9]\d*(?:[.,]\d{1,3})*))|(?:\b(?:0[.,](?:0[1-9]|[1-9]\d)|[1-9]\d*[.,]\d{2})\s*(?:USD|EUR|GBP|INR|CAD|AUD)\b)",
            re.IGNORECASE,
        )
        saw_free_marker = any(zero_amount_re.search(line) for line in lines)
        saw_nonzero = any(currency_or_decimal_nonzero.search(line) for line in lines)
        if saw_nonzero and not saw_free_marker:
            return False

    return True


async def _dismiss_interstitials(page):
    """Dismisses cookie banners, mature-content age gates, and EULA prompts if present."""
    selectors = [
        "#onetrust-accept-btn-handler",
        "button:text-is('Accept All Cookies')",
        "button:text-is('Accept All')",
        "button:text-is('Continue')",  # Mature content age gate (excludes 'Continue Shopping')
    ]
    for selector in selectors:
        try:
            btn = page.locator(selector).first
            if await btn.is_visible():
                await btn.click()
                await asyncio.sleep(0.5)
        except Exception:
            pass

    # EULA / End User License Agreement prompt sometimes appears after clicking Get
    try:
        agree_btn = page.locator("button:text-is('Accept'), button:text-is('I Agree')").first
        if await agree_btn.is_visible():
            checkbox = page.locator("input[type='checkbox']:visible").first
            if await checkbox.is_visible() and not await checkbox.is_checked():
                await checkbox.check()
            await agree_btn.click()
            await asyncio.sleep(0.5)
    except Exception:
        pass


async def _find_purchase_frame(page):
    """Finds the Epic checkout iframe (without relying solely on query param names)."""
    for frame in page.frames:
        url = (frame.url or "").lower()
        if "purchase" in url and "epicgames.com" in url:
            return frame

    confirm_btn_re = re.compile(r"place\s+order|add\s+to\s+library", re.IGNORECASE)
    for frame in page.frames:
        if frame == page.main_frame:
            continue
        try:
            btn = frame.locator("button").filter(has_text=confirm_btn_re).first
            if await btn.is_visible():
                return frame
        except Exception:
            continue

    return None


async def _find_otp_input(page):
    """Finds a visible 2FA/OTP input without misidentifying checkboxes or search boxes."""
    preferred_selectors = [
        "input[autocomplete='one-time-code']:visible",
        "input[name*='code' i]:visible",
        "input[name*='otp' i]:visible",
        "input[name*='totp' i]:visible",
        "input[inputmode='numeric']:visible",
    ]
    for selector in preferred_selectors:
        loc = page.locator(selector)
        if await loc.count() > 0:
            return loc.first

    allowed_types = {"", "text", "tel", "number"}
    inputs = page.locator("input:visible")
    count = await inputs.count()
    for i in range(count):
        inp = inputs.nth(i)
        name = (await inp.get_attribute("name") or "").lower()
        type_attr = (await inp.get_attribute("type") or "").lower()
        aria_label = (await inp.get_attribute("aria-label") or "").lower()
        placeholder = (await inp.get_attribute("placeholder") or "").lower()

        if type_attr not in allowed_types:
            continue
        meta = f"{name} {aria_label} {placeholder}"
        if any(skip in meta for skip in ("email", "password", "search")):
            continue
        return inp

    return None


async def _submit_otp_code(page, otp_input, code: str):
    """Submits TOTP code across either a single input or multi-box 1-char inputs."""
    max_len = await otp_input.get_attribute("maxlength")
    if max_len == "1":
        digit_inputs = page.locator("input[maxlength='1']:visible")
        digit_count = await digit_inputs.count()
        if digit_count >= len(code):
            for idx, ch in enumerate(code):
                await digit_inputs.nth(idx).fill(ch)
        else:
            await otp_input.click()
            await page.keyboard.type(code)
    else:
        await otp_input.fill(code)

    continue_btn = page.locator(
        "button[type='submit'], button:has-text('Continue'), button:has-text('Verify')"
    ).first
    if await continue_btn.is_visible():
        logger.info("Clicking Continue/Verify...")
        await continue_btn.click()
    else:
        await otp_input.press("Enter")


async def _has_visible_captcha(page) -> bool:
    """Detects visible CAPTCHA challenge iframes (ignoring hidden background anti-bot frames)."""
    selectors = (
        "iframe[title*='arkose' i], iframe[src*='arkose' i], "
        "iframe[src*='hcaptcha' i], iframe[title*='hcaptcha' i]"
    )
    try:
        frames = await page.locator(selectors).all()
    except Exception:
        return False

    for frame in frames:
        try:
            if not await frame.is_visible():
                continue
            box = await frame.bounding_box()
            if isinstance(box, dict) and box.get("width", 0) > 40 and box.get("height", 0) > 40:
                if box.get("x", 0) >= 0 and box.get("y", 0) >= 0:
                    return True
        except Exception:
            continue
    return False


async def _wait_for_in_viewport_input(
    page, selector: str, timeout_seconds: float = 20.0
):
    """Waits for a form input to be visible inside the viewport (skipping off-screen inputs)."""
    start = datetime.now()
    while (datetime.now() - start).total_seconds() < timeout_seconds:
        try:
            loc = page.locator(selector).first
            if await loc.is_visible():
                box = await loc.bounding_box()
                if (
                    isinstance(box, dict)
                    and box.get("x", -1) >= 0
                    and box.get("y", -1) >= 0
                    and box.get("width", 0) > 20
                    and box.get("height", 0) > 10
                ):
                    return loc
        except Exception:
            pass
        await asyncio.sleep(0.5)
    raise TimeoutError(f"Timed out waiting for in-viewport input: {selector}")


# --- ROBUST AUTO-LOGIN FUNCTION ---
async def attempt_auto_login(page, context=None):
    logger.info("🤖 Session expired. Attempting God Mode Auto-Login...")

    if not EPIC_EMAIL or not EPIC_PASSWORD:
        logger.error("❌ Auto-Login Failed: Missing Credentials in .env")
        if context is not None:
            await send_discord_alert(
                context,
                "⚠️ Epic Bot Login Required",
                "Session expired and `EPIC_EMAIL` / `EPIC_PASSWORD` are not configured.",
            )
        return False

    try:
        if "/id/login" not in (page.url or ""):
            try:
                sign_in_link = (
                    page.get_by_role("link", name=re.compile(r"sign\s*in", re.I))
                    .or_(page.get_by_role("button", name=re.compile(r"sign\s*in", re.I)))
                    .first
                )
                if await sign_in_link.is_visible():
                    await sign_in_link.click()
                    await page.wait_for_load_state("domcontentloaded")
                    await asyncio.sleep(2)
            except Exception:
                pass

        if "/id/login" not in (page.url or ""):
            logger.info("Navigating to Epic Games login page...")
            await page.goto(
                "https://www.epicgames.com/id/login?lang=en-US&redirectUrl=https%3A%2F%2Fstore.epicgames.com%2Fen-US%2Ffree-games",
                wait_until="domcontentloaded",
            )
            await asyncio.sleep(2)

        login_title = await page.title()
        if is_bot_challenge_page(login_title, page.url):
            logger.critical(
                f"⛔ Blocked by anti-bot verification ('{login_title}') on login page."
            )
            try:
                await page.screenshot(path="login_failed_challenge.png")
            except Exception:
                pass
            if context is not None:
                await send_discord_alert(
                    context,
                    "⛔ Epic Bot Login Blocked by Anti-Bot Gate",
                    f"Login page returned `{login_title}`. Complete verification in Brave or refresh `epic_session.json`.",
                )
            return False

        # If SSO cookie silently completed login and bounced back to Store, verify and return
        if "store.epicgames.com" in (page.url or "") and "/id/login" not in (page.url or ""):
            try:
                sign_in_after = page.get_by_role("link", name=re.compile(r"sign\s*in", re.I)).first
                if not await sign_in_after.is_visible():
                    logger.info("✅ SSO silently restored Epic session on redirect.")
                    return True
            except Exception:
                pass

        epic_login_choice = page.locator("#login-with-epic").first
        email_input = page.locator("input[name='email'], input[type='email']").first
        try:
            await epic_login_choice.or_(email_input).wait_for(state="visible", timeout=15000)
        except Exception:
            pass

        try:
            if await epic_login_choice.is_visible():
                logger.info("Clicking 'Sign in with Epic Games'...")
                await epic_login_choice.click()
        except Exception:
            pass

        logger.info("Typing email...")
        email_input = await _wait_for_in_viewport_input(
            page, "input[name='email'], input[type='email']", timeout_seconds=15
        )
        await email_input.fill(EPIC_EMAIL)
        continue_btn = page.locator("button[type='submit'], button:has-text('Continue')").first
        try:
            if await continue_btn.is_visible() and await continue_btn.is_enabled():
                await continue_btn.click()
            else:
                await email_input.press("Enter")
        except Exception:
            await email_input.press("Enter")

        # Wait for the password input to move into the viewport (Epic hides it at x=-9595 beforehand)
        pass_input = None
        pass_wait_start = datetime.now()
        while (datetime.now() - pass_wait_start).total_seconds() < 25:
            if await _has_visible_captcha(page):
                logger.critical(
                    "⛔ CAPTCHA DETECTED! Please refresh your session locally via auth.py and update EPIC_SESSION_BASE64."
                )
                await page.screenshot(path="login_failed_captcha.png")
                if context is not None:
                    await send_discord_alert(
                        context,
                        "⛔ Epic Bot Blocked by Login CAPTCHA",
                        "Epic login presented a visual CAPTCHA after email submission.\n"
                        "Run `python auth.py` locally to sign in once and save `epic_session.json`.",
                    )
                return False
            try:
                pass_input = await _wait_for_in_viewport_input(
                    page, "input[name='password'], input[type='password']", timeout_seconds=1
                )
                break
            except TimeoutError:
                await asyncio.sleep(0.5)

        if pass_input is None:
            raise TimeoutError("Password field did not appear after submitting email")

        logger.info("Typing password...")
        await pass_input.fill(EPIC_PASSWORD)
        submit_pass_btn = page.locator(
            "button[type='submit'], button:has-text('Sign in'), button:has-text('Log in'), button:has-text('Continue')"
        ).first
        try:
            if await submit_pass_btn.is_visible() and await submit_pass_btn.is_enabled():
                await submit_pass_btn.click()
            else:
                await pass_input.press("Enter")
        except Exception:
            await pass_input.press("Enter")
        await asyncio.sleep(5)

        if await _has_visible_captcha(page):
            logger.critical(
                "⛔ CAPTCHA DETECTED! Please refresh your session locally via auth.py and update EPIC_SESSION_BASE64."
            )
            await page.screenshot(path="login_failed_captcha.png")
            if context is not None:
                await send_discord_alert(
                    context,
                    "⛔ Epic Bot Blocked by Login CAPTCHA",
                    "Your saved Epic session expired and login triggered a CAPTCHA challenge.\n"
                    "Run `python auth.py` locally to save a fresh `epic_session.json` and update `EPIC_SESSION_BASE64`.",
                )
            return False

        logger.info("Scanning for visible 2FA input...")
        otp_input = None
        start_time = datetime.now()
        while (datetime.now() - start_time).total_seconds() < 20:
            otp_input = await _find_otp_input(page)
            if otp_input:
                break
            await asyncio.sleep(1)

        if otp_input:
            if not EPIC_TOTP_SECRET:
                logger.error("❌ 2FA Requested but no Secret Key in .env!")
                return False
            if pyotp is None:
                logger.error("❌ pyotp is not installed; cannot generate 2FA code.")
                return False

            logger.info("🔐 Generating 2FA Code...")
            totp = pyotp.TOTP(EPIC_TOTP_SECRET)
            code = totp.now()

            await _submit_otp_code(page, otp_input, code)
            logger.info("Submitted 2FA Code.")

            try:
                logger.info("Waiting for redirect to Store...")
                await page.wait_for_url(
                    re.compile(r"store\.epicgames\.com|epicgames\.com/store"),
                    timeout=30000,
                )
                logger.info("✅ Redirected to Store. Login successful!")
                await asyncio.sleep(5)
                return True
            except Exception:
                logger.error("❌ 2FA Submitted but page did not redirect to Store.")
                await page.screenshot(path="login_failed_2fa_stuck.png")
                if context is not None:
                    await send_discord_alert(
                        context,
                        "❌ Epic Bot 2FA Verification Stalled",
                        "2FA code was submitted but Epic did not redirect to the store. Please check `EPIC_TOTP_SECRET` or refresh `epic_session.json`.",
                    )
                return False

        logger.info("Verifying login success (No 2FA)...")
        if "/id/login" in page.url:
            logger.error("❌ Still on login URL after attempts. Login failed.")
            await page.screenshot(path="login_stuck_url.png")
            return False

        try:
            await page.wait_for_function(
                "() => !document.querySelector('a[href*=\"/id/login\"]') && !document.querySelector('#login-with-epic')",
                timeout=10000,
            )
            logger.info("✅ 'Sign In' is gone. Login appears successful!")
            await asyncio.sleep(5)
            return True
        except Exception:
            logger.error("❌ Login Verification Timed Out.")
            await page.screenshot(path="login_failed_final.png")
            return False

    except Exception as e:
        logger.error(f"❌ Auto-Login crashed: {e}")
        try:
            await page.screenshot(path="login_crash.png")
        except Exception:
            pass
        return False


async def _needs_login(page) -> bool:
    if "/id/login" in page.url:
        return True
    try:
        if await page.locator("input[name='email'], input[type='email']").first.is_visible():
            return True
    except Exception:
        pass
    return False


async def _ensure_tab_authenticated(
    page,
    game_url: str,
    game_title: str,
    login_lock: asyncio.Lock | None,
    context=None,
) -> bool:
    """Ensures a single tab is logged in without concurrent tabs racing auto-login."""
    if not await _needs_login(page):
        return True

    async def _perform():
        await page.reload(wait_until="domcontentloaded")
        if not await _needs_login(page):
            logger.info(f"🔑 Session already refreshed by sibling tab for {game_title}.")
            await page.goto(game_url, wait_until="domcontentloaded")
            await asyncio.sleep(3)
            return True

        logger.warning(f"⚠️ Redirected to Login on {game_title} tab. Attempting login...")
        success = await attempt_auto_login(page, context=context)
        if not success:
            return False
        logger.info("Refreshing page to apply session...")
        await page.goto(game_url, wait_until="domcontentloaded")
        await asyncio.sleep(5)
        return True

    if login_lock is not None:
        async with login_lock:
            return await _perform()
    return await _perform()


async def _wait_for_enabled_button(button, timeout_seconds: int = 20) -> bool:
    """Waits until a button is both visible and enabled before clicking."""
    start = datetime.now()
    while (datetime.now() - start).total_seconds() < timeout_seconds:
        try:
            if await button.is_visible() and await button.is_enabled():
                return True
        except Exception:
            pass
        await asyncio.sleep(0.5)
    return False


async def _find_purchase_cta_button(page, timeout_ms: int = 20000):
    """Finds the store page's main purchase CTA button (Get / In Library / Owned), with or without data-testid."""
    legacy_cta = page.get_by_test_id("purchase-cta-button")
    try:
        await legacy_cta.wait_for(state="visible", timeout=min(1500, timeout_ms))
        return legacy_cta
    except Exception:
        pass

    cta_re = re.compile(
        r"^\s*(get|in\s+library|owned|buy\s+now|purchase|unavailable|loading)\s*$",
        re.IGNORECASE,
    )
    deadline = datetime.now() + timedelta(milliseconds=max(500, timeout_ms))
    while datetime.now() < deadline:
        for selector in ("aside button", "button"):
            try:
                loc = page.locator(selector).filter(has_text=cta_re).first
                if await loc.is_visible():
                    return loc
            except Exception:
                continue
        await asyncio.sleep(0.5)

    raise TimeoutError(f"Purchase CTA button did not appear within {timeout_ms}ms")


async def _wait_for_order_confirmation(page, purchase_frame, place_order_btn, game_title: str):
    """Waits for purchase confirmation across parent page, purchase iframe, or CTA state."""
    confirm_pattern = re.compile(
        r"Thanks for your order|Thank you for buying|An email receipt has been sent|"
        r"Order confirmed|Added to (?:your )?library|You now own|View in library",
        re.IGNORECASE,
    )
    page_confirm = page.locator("text=Thanks for your order").or_(
        page.locator("text=Thank you for buying")
    )

    try:
        await page_confirm.wait_for(state="visible", timeout=8000)
        return True
    except Exception:
        pass

    # Check inside purchase iframe, parent page confirmation/toast, or retry click if button remained enabled
    for attempt in range(4):
        try:
            parent_confirm = page.get_by_text(confirm_pattern).first
            if await parent_confirm.is_visible():
                return True
        except Exception:
            pass

        if purchase_frame is not None:
            try:
                frame_confirm = purchase_frame.get_by_text(confirm_pattern).first
                if await frame_confirm.is_visible():
                    return True
            except Exception:
                pass
            try:
                body_text = await purchase_frame.locator("body").inner_text()
                if confirm_pattern.search(body_text or ""):
                    return True
            except Exception:
                pass

        try:
            cta_text = (await page.get_by_test_id("purchase-cta-button").text_content() or "").lower()
            if "in library" in cta_text or "owned" in cta_text:
                return True
        except Exception:
            pass
        try:
            owned_btn = page.locator("aside button, button").filter(
                has_text=re.compile(r"^\s*(in\s+library|owned)\s*$", re.IGNORECASE)
            ).first
            if await owned_btn.is_visible():
                return True
        except Exception:
            pass

        if attempt == 0:
            try:
                if await place_order_btn.is_visible() and await place_order_btn.is_enabled():
                    logger.info(f"👉 Retrying Click ({game_title})...")
                    await place_order_btn.click()
            except Exception:
                pass

        await asyncio.sleep(5)

    return False


async def process_single_game(
    context,
    game_url: str,
    game_title: str,
    semaphore: asyncio.Semaphore,
    login_lock: asyncio.Lock | None = None,
    checkout_lock: asyncio.Lock | None = None,
):
    async with semaphore:
        logger.info(f"🚀 Starting Tab: {game_title}")
        page = await context.new_page()
        safe_title = sanitize_filename(clean_title(game_title))
        try:
            await page.goto(game_url, wait_until="domcontentloaded")
            try:
                await page.wait_for_load_state("networkidle", timeout=5000)
            except Exception:
                pass

            if not await _ensure_tab_authenticated(
                page, game_url, game_title, login_lock, context=context
            ):
                logger.error(f"❌ Failed to login on tab {game_title}. Closing.")
                return

            await _dismiss_interstitials(page)

            try:
                cta_btn = await _find_purchase_cta_button(page, timeout_ms=20000)
                btn_text_raw = await cta_btn.text_content()
                btn_text = btn_text_raw.lower().strip() if btn_text_raw else ""

                # Wait out transient 'Loading' state before classifying button state
                if "loading" in btn_text:
                    logger.info("Button says Loading, waiting...")
                    for _ in range(5):
                        await asyncio.sleep(2)
                        btn_text_raw = await cta_btn.text_content()
                        btn_text = btn_text_raw.lower().strip() if btn_text_raw else ""
                        if "loading" not in btn_text:
                            break

                if "in library" in btn_text or "owned" in btn_text:
                    logger.info(f"✅ Already In Library: {game_title}")
                    await log_to_sheet(game_title, game_url, status="Already Owned")
                    return

                if any(x in btn_text for x in ["get", "purchase", "free", "add to cart"]):
                    async def _checkout_flow():
                        try:
                            await page.bring_to_front()
                        except Exception:
                            pass

                        logger.info(f"👆 Clicking '{btn_text_raw}' ({game_title})...")
                        await cta_btn.scroll_into_view_if_needed()
                        await cta_btn.click()

                        await asyncio.sleep(2)
                        if "/id/login" in page.url:
                            if not await _ensure_tab_authenticated(
                                page, game_url, game_title, login_lock, context=context
                            ):
                                return
                            await _dismiss_interstitials(page)
                            retry_cta = await _find_purchase_cta_button(page, timeout_ms=10000)
                            updated_raw = await retry_cta.text_content()
                            updated_text = updated_raw.lower().strip() if updated_raw else ""
                            if "in library" in updated_text or "owned" in updated_text:
                                logger.info(f"✅ Already In Library: {game_title}")
                                await log_to_sheet(game_title, game_url, status="Already Owned")
                                return
                            await retry_cta.click()

                        # Dismiss EULA / cookie interstitials that sometimes open before checkout modal
                        await _dismiss_interstitials(page)

                        logger.info(f"⏳ Waiting for Purchase Modal ({game_title})...")
                        purchase_frame = None
                        checkout_captcha = False
                        for _ in range(30):
                            if await _has_visible_captcha(page):
                                checkout_captcha = True
                                break
                            purchase_frame = await _find_purchase_frame(page)
                            if purchase_frame:
                                break
                            await asyncio.sleep(1)

                        if checkout_captcha:
                            is_ci = (
                                os.getenv("CI", "false").lower() == "true"
                                or os.getenv("GITHUB_ACTIONS", "false").lower() == "true"
                            )
                            if not HEADLESS_MODE and not is_ci and CAPTCHA_WAIT_SECONDS > 0:
                                logger.warning(
                                    f"⏸️ Security check required for {game_title}. Please complete it in the open browser window (waiting up to {CAPTCHA_WAIT_SECONDS}s)..."
                                )
                                try:
                                    await page.bring_to_front()
                                except Exception:
                                    pass
                                wait_deadline = datetime.now() + timedelta(
                                    seconds=CAPTCHA_WAIT_SECONDS
                                )
                                already_owned = False
                                while datetime.now() < wait_deadline:
                                    purchase_frame = await _find_purchase_frame(page)
                                    if purchase_frame:
                                        checkout_captcha = False
                                        break
                                    try:
                                        owned_btn = page.locator("aside button, button").filter(
                                            has_text=re.compile(
                                                r"^\s*(in\s+library|owned)\s*$", re.IGNORECASE
                                            )
                                        ).first
                                        if await owned_btn.is_visible():
                                            already_owned = True
                                            checkout_captcha = False
                                            break
                                    except Exception:
                                        pass
                                    await asyncio.sleep(1)

                                if already_owned:
                                    logger.info(f"🎉 Claimed / In Library: {game_title}!")
                                    await log_to_sheet(game_title, game_url, status="Claimed")
                                    await send_discord_notification(
                                        context, game_title, game_url, status="Claimed"
                                    )
                                    return

                        if checkout_captcha:
                            logger.critical(
                                f"⛔ Checkout CAPTCHA triggered for {game_title}. Human verification is required."
                            )
                            try:
                                await page.screenshot(
                                    path=f"debug_checkout_captcha_{safe_title}.png"
                                )
                            except Exception:
                                pass
                            await log_to_sheet(
                                game_title, game_url, status="Blocked - Checkout CAPTCHA"
                            )
                            await send_discord_alert(
                                context,
                                f"⛔ Checkout CAPTCHA: {game_title}",
                                "Epic Store requested a human security check during checkout. Please claim this game manually in Brave.",
                            )
                            return

                        if purchase_frame:
                            try:
                                confirm_btn_re = re.compile(
                                    r"^\s*(place\s+order|add\s+to\s+library)\s*$",
                                    re.IGNORECASE,
                                )
                                place_order_btn = purchase_frame.locator(
                                    "button", has_text=confirm_btn_re
                                ).first
                                await place_order_btn.wait_for(state="visible", timeout=30000)
                                await _wait_for_enabled_button(place_order_btn, timeout_seconds=15)

                                try:
                                    modal_text = await purchase_frame.locator("body").inner_text()
                                except Exception:
                                    modal_text = ""

                                if not is_free_checkout_text(modal_text):
                                    logger.warning(
                                        f"🛑 Non-free price detected in checkout for {game_title}; aborting order."
                                    )
                                    await log_to_sheet(
                                        game_title, game_url, status="Skipped - Non-free price"
                                    )
                                    return

                                logger.info(f"💰 Placing Order ({game_title})...")
                                await place_order_btn.scroll_into_view_if_needed()
                                await place_order_btn.click()

                                confirmed = await _wait_for_order_confirmation(
                                    page, purchase_frame, place_order_btn, game_title
                                )
                                if not confirmed:
                                    raise TimeoutError("Order confirmation did not appear")

                                logger.info(f"🎉 Claimed Successfully: {game_title}!")
                                await log_to_sheet(game_title, game_url, status="Claimed")
                                await send_discord_notification(
                                    context, game_title, game_url, status="Claimed"
                                )
                            except Exception as e:
                                logger.error(f"❌ Failed during checkout for {game_title}: {e}")
                                try:
                                    await page.screenshot(
                                        path=f"debug_checkout_error_{safe_title}.png"
                                    )
                                except Exception:
                                    pass
                                await send_discord_notification(
                                    context, game_title, game_url, status="Failed (Checkout)"
                                )
                        else:
                            logger.error(f"❌ Purchase frame timed out for {game_title}.")
                            try:
                                await page.screenshot(path=f"debug_no_iframe_{safe_title}.png")
                            except Exception:
                                pass

                    if checkout_lock is not None:
                        async with checkout_lock:
                            await _checkout_flow()
                    else:
                        await _checkout_flow()
                else:
                    logger.warning(f"⚠️ Unknown Button State '{btn_text}': {game_title}")
                    await log_to_sheet(game_title, game_url, status=f"Skipped - {btn_text}")

            except Exception as e:
                logger.error(f"❌ Error finding button for {game_title}: {e}")
                try:
                    await page.screenshot(path=f"debug_button_error_{safe_title}.png")
                except Exception:
                    pass
        except Exception as e:
            logger.error(f"💥 Error processing '{game_title}': {e}")
        finally:
            try:
                await page.close()
            except Exception:
                pass
            logger.info(f"💤 Tab closed: {game_title}")


async def _discover_free_now_games(page) -> list[dict[str, str]]:
    """Scrolls Epic Free Games page and extracts unique active 'Free Now' offers."""
    for fraction in (0.4, 0.8, 1.0, 0.0):
        await page.evaluate(f"window.scrollTo(0, document.body.scrollHeight * {fraction})")
        await asyncio.sleep(1.2)

    free_now_re = re.compile(r"\bfree\s+now\b", re.IGNORECASE)
    free_now_loose_re = re.compile(r"free\s+now", re.IGNORECASE)
    try:
        await page.get_by_text(free_now_re).first.wait_for(state="visible", timeout=30000)
    except Exception:
        logger.warning("Timed out waiting for 'Free Now'.")

    detected_games = []
    seen_urls = set()

    # Match card links containing '/p/' or '/bundles/' with 'Free Now' text.
    # Avoid \b inside Playwright's has_text regex because Epic concatenates adjacent nodes without spaces (e.g. 'EditionFree Now').
    free_links = page.locator("a[href*='/p/'], a[href*='/bundles/']").filter(
        has_text=free_now_loose_re
    )
    count = await free_links.count()
    logger.info(f"Found {count} candidate offer cards with 'Free Now'.")

    for i in range(count):
        try:
            link = free_links.nth(i)
            if not await link.is_visible(timeout=2000):
                continue
            try:
                card_text = await link.inner_text()
                if card_text and not free_now_re.search(card_text):
                    continue
            except Exception:
                pass
            url_raw = await link.get_attribute("href")
            if not url_raw:
                continue
            full_url = normalize_game_url(url_raw)
            if not full_url or full_url in seen_urls:
                continue
            seen_urls.add(full_url)

            title = "Unknown Game"
            title_loc = link.locator("[data-testid='offer-card-title'], h6, h2, h3").first
            if await title_loc.is_visible():
                title = await title_loc.text_content()
            elif url_raw:
                title = url_raw.rstrip("/").split("/")[-1].replace("-", " ").title()
            title = clean_title(title)
            detected_games.append({"title": title, "url": full_url})
        except Exception:
            continue

    return detected_games


async def main_job() -> bool:
    # RELOAD CONFIG TO CATCH GUI OR ENV CHANGES
    reload_config()

    logger.info("🚀 Job Started (Async Mode).")
    logger.info(f"📁 Browser Data Dir: {USER_DATA_DIR}")
    init_sheets()

    run_ok = False
    context = None
    async with async_playwright() as p:
        try:
            logger.info(f"🌍 Launching Browser (Headless: {HEADLESS_MODE})...")

            is_ci = (
                os.getenv("CI", "false").lower() == "true"
                or os.getenv("GITHUB_ACTIONS", "false").lower() == "true"
            )
            launch_args = [
                "--disable-blink-features=AutomationControlled",
                "--disable-infobars",
                "--window-position=0,0",
            ]
            if is_ci or sys.platform.startswith("linux"):
                launch_args.extend([
                    "--no-sandbox",
                    "--disable-setuid-sandbox",
                    "--disable-dev-shm-usage",
                ])

            chosen_channel, executable_path = resolve_browser_launch(is_ci=is_ci)

            context_kwargs = {
                "user_data_dir": USER_DATA_DIR,
                "headless": HEADLESS_MODE,
                "ignore_default_args": ["--enable-automation"],
                "args": launch_args,
                "viewport": {"width": 1920, "height": 1080},
            }
            if executable_path:
                context_kwargs["executable_path"] = executable_path
                logger.info(f"🦁 Using browser binary: {executable_path}")
            elif chosen_channel:
                context_kwargs["channel"] = chosen_channel

            custom_ua = (os.getenv("USER_AGENT") or "").strip()
            if custom_ua:
                context_kwargs["user_agent"] = custom_ua

            try:
                context = await p.chromium.launch_persistent_context(**context_kwargs)
            except Exception as launch_err:
                if not chosen_channel and not executable_path:
                    raise
                logger.warning(
                    f"Browser target unavailable ({launch_err}); falling back to Chromium..."
                )
                context_kwargs.pop("channel", None)
                context_kwargs.pop("executable_path", None)
                context = await p.chromium.launch_persistent_context(**context_kwargs)

            # Seed from epic_session.json only if persistent browser has no active session (or CI secret is set),
            # and never overwrite a persistent profile with expired/unauthenticated epic_session.json cookies.
            existing_cookies = await context.cookies("https://store.epicgames.com")
            force_seed = bool(os.getenv("EPIC_SESSION_BASE64"))
            if os.path.exists("epic_session.json") and (
                force_seed or not has_active_epic_session(existing_cookies)
            ):
                try:
                    cookies = load_session_cookies("epic_session.json")
                    if cookies and (force_seed or has_active_epic_session(cookies)):
                        try:
                            await context.add_cookies(cookies)
                            logger.info(
                                f"🍪 Seeded {len(cookies)} cookies from epic_session.json"
                            )
                        except Exception:
                            added = 0
                            for c in cookies:
                                try:
                                    await context.add_cookies([c])
                                    added += 1
                                except Exception:
                                    pass
                            logger.info(
                                f"🍪 Seeded {added}/{len(cookies)} cookies from epic_session.json"
                            )
                except Exception as e:
                    logger.warning(f"Could not inject epic_session.json cookies: {e}")
            elif has_active_epic_session(existing_cookies):
                logger.info("🔐 Using active persistent session from browser profile.")

            page = context.pages[0] if context.pages else await context.new_page()

            logger.info("🌍 Scanning Free Games List...")
            await page.goto(
                "https://store.epicgames.com/en-US/free-games",
                wait_until="domcontentloaded",
            )
            page_title = await page.title()
            if is_bot_challenge_page(page_title, page.url):
                logger.critical(
                    f"⛔ Blocked by anti-bot verification ('{page_title}') on {page.url}."
                )
                try:
                    await page.screenshot(path="debug_challenge_blocked.png")
                except Exception:
                    pass
                await send_discord_alert(
                    context,
                    "⛔ Epic Bot Blocked by Anti-Bot Gate",
                    f"Store page returned `{page_title}` on this runner IP.\n"
                    "Cloud datacenter IPs are often challenged by Cloudflare; try running locally on your residential IP or refresh `EPIC_SESSION_BASE64`.",
                )
                return False

            await _dismiss_interstitials(page)
            try:
                await page.wait_for_load_state("networkidle", timeout=5000)
            except Exception:
                pass

            login_needed = False
            if "/id/login" in page.url:
                login_needed = True
            else:
                try:
                    sign_in_link = (
                        page.get_by_role("link", name=re.compile(r"sign\s*in", re.I))
                        .or_(page.get_by_role("button", name=re.compile(r"sign\s*in", re.I)))
                        .first
                    )
                    if await sign_in_link.is_visible():
                        login_needed = True
                except Exception:
                    pass

            if login_needed:
                if not AUTO_LOGIN:
                    logger.critical(
                        "⚠️ Not signed in and AUTO_LOGIN=false. Run `python auth.py` (or click 'SIGN IN IN BROWSER' in GUI) once to create a permanent session."
                    )
                    await send_discord_alert(
                        context,
                        "⚠️ Epic Bot Sign-In Needed",
                        "Persistent browser session is signed out and `AUTO_LOGIN=false`.\n"
                        "Run `python auth.py` locally once to sign in normally.",
                    )
                    return False
                logger.warning("⚠️ Session Expired! Triggering Auto-Login...")
                success = await attempt_auto_login(page, context=context)
                if not success:
                    logger.critical("⛔ Auto-Login Failed. Exiting.")
                    return False
                await page.goto(
                    "https://store.epicgames.com/en-US/free-games",
                    wait_until="domcontentloaded",
                )
                page_title = await page.title()
                if is_bot_challenge_page(page_title, page.url):
                    logger.critical(
                        f"⛔ Blocked by anti-bot verification ('{page_title}') after login."
                    )
                    try:
                        await page.screenshot(path="debug_challenge_blocked.png")
                    except Exception:
                        pass
                    return False
                await _dismiss_interstitials(page)

            detected_games = await _discover_free_now_games(page)

            games_to_process = []
            skipped_count = 0
            with _sheet_lock:
                cached_snapshot = set(claimed_cache)

            for game in detected_games:
                if game["url"] in cached_snapshot:
                    skipped_count += 1
                else:
                    games_to_process.append(game)

            if len(detected_games) == 0:
                current_title = await page.title()
                if is_bot_challenge_page(current_title, page.url):
                    logger.critical(
                        f"⛔ Blocked by anti-bot verification ('{current_title}') on {page.url}."
                    )
                    try:
                        await page.screenshot(path="debug_challenge_blocked.png")
                    except Exception:
                        pass
                    await send_discord_alert(
                        context,
                        "⛔ Epic Bot Blocked by Anti-Bot Gate",
                        f"Store page returned `{current_title}` on this runner IP.\n"
                        "Cloud datacenter IPs or headless browsers are often challenged by Cloudflare; try running locally with `HEADLESS_MODE=false` or refresh `EPIC_SESSION_BASE64`.",
                    )
                else:
                    logger.warning(
                        f"⚠️ No 'Free Now' offers found on page (title='{current_title}', url='{page.url}')."
                    )
                    try:
                        await page.screenshot(path="debug_free_games.png")
                    except Exception:
                        pass
                run_ok = False
            elif len(games_to_process) == 0:
                logger.info(
                    f"🎉 All {len(detected_games)} detected games are already in your sheet! All Games are Already Claimed!"
                )
                run_ok = True
            else:
                logger.info(
                    f"📋 Found {len(games_to_process)} new games to process (Skipped {skipped_count} already owned)."
                )
                if _is_valid_webhook(DISCORD_WEBHOOK_URL):
                    try:
                        await context.request.post(
                            DISCORD_WEBHOOK_URL,
                            data={
                                "content": f"🚀 **Epic Bot Started:** Found {len(games_to_process)} new games to claim!"
                            },
                        )
                    except Exception:
                        pass
                logger.info(
                    f"🔥 Starting parallel loading ({MAX_CONCURRENT_GAMES} tabs; serialized checkout)..."
                )
                semaphore = asyncio.Semaphore(MAX_CONCURRENT_GAMES)
                login_lock = asyncio.Lock()
                checkout_lock = asyncio.Lock()
                tasks = [
                    asyncio.create_task(
                        process_single_game(
                            context,
                            game["url"],
                            game["title"],
                            semaphore,
                            login_lock=login_lock,
                            checkout_lock=checkout_lock,
                        )
                    )
                    for game in games_to_process
                ]
                await asyncio.gather(*tasks)
                logger.info("🏁 All tasks completed.")
                run_ok = True

        except Exception as e:
            logger.critical(f"FATAL ERROR: {e}")
        finally:
            if context is not None:
                try:
                    end_cookies = await context.cookies("https://store.epicgames.com")
                    if run_ok or has_active_epic_session(end_cookies):
                        await context.storage_state(path="epic_session.json")
                        logger.info("💾 Persisted updated session state to epic_session.json")
                except Exception:
                    pass
                try:
                    await context.close()
                except Exception:
                    pass

    print("\n" + "=" * 40)
    print("Thanks for Using Me, Cr - Amit")
    print("=" * 40 + "\n")
    return run_ok


async def run_daemon():
    """Runs main_job on a persistent schedule suitable for Docker / VPS servers."""
    run_on_start = os.getenv("RUN_ON_START", "true").lower() == "true"
    if run_on_start:
        await main_job()

    while True:
        days_str = os.getenv("SCHEDULE_DAYS", "thu,fri")
        time_utc_str = os.getenv("SCHEDULE_TIME_UTC", "16:30")
        now_utc = datetime.now(timezone.utc)
        next_run = compute_next_run_utc(now_utc, days_str=days_str, time_utc_str=time_utc_str)
        wait_seconds = max(1.0, (next_run - now_utc).total_seconds())
        logger.info(
            f"⏰ Daemon sleeping until {next_run.strftime('%Y-%m-%d %H:%M UTC')} "
            f"(days={days_str}, in {wait_seconds / 3600:.2f}h)."
        )
        await asyncio.sleep(wait_seconds)
        await main_job()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Epic Games Free Game Auto-Claimer")
    parser.add_argument(
        "--daemon",
        action="store_true",
        help="Run continuously on SCHEDULE_DAYS / SCHEDULE_TIME_UTC (for Docker/VPS).",
    )
    args = parser.parse_args()

    daemon_env = os.getenv("DAEMON_MODE", "false").lower() == "true"
    if args.daemon or daemon_env:
        asyncio.run(run_daemon())
    else:
        success = asyncio.run(main_job())
        sys.exit(0 if success else 1)
