import sys
import os
import requests
import json
import re
import time
import subprocess
import logging
import traceback
from datetime import datetime

sys.stdout.reconfigure(line_buffering=True)

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
BASE_URL = (
    "https://www.district.in/movies/"
    "project-hail-mary-movie-tickets-in-bengaluru-MV200953"
)
THEATRE_ENTITY_ID = "1022297"
THEATRE_NAME = "PVR Nexus (Formerly Forum), Koramangala"
CONTENT_ID = "200953"
FORMAT_GROUP_ID = "etarl9n_zj"

# Dates to check, ordered by preference (first = highest priority)
TARGET_DATES = [
    ("2026-03-29", "Sunday"),
    ("2026-03-27", "Friday"),
]

CHECK_INTERVAL = 60
MAX_CONSECUTIVE_ERRORS = 10

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/134.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

LOG_FILE = os.path.expanduser("~/imax_tracker.log")

# ---------------------------------------------------------------------------
# Logging setup — logs to both console and file
# ---------------------------------------------------------------------------
logger = logging.getLogger("imax_tracker")
logger.setLevel(logging.DEBUG)

console_handler = logging.StreamHandler(sys.stdout)
console_handler.setLevel(logging.INFO)
console_handler.setFormatter(logging.Formatter(
    "%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S"
))

file_handler = logging.FileHandler(LOG_FILE)
file_handler.setLevel(logging.DEBUG)
file_handler.setFormatter(logging.Formatter(
    "%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S"
))

logger.addHandler(console_handler)
logger.addHandler(file_handler)

# ---------------------------------------------------------------------------
# State tracking across checks — per date
# ---------------------------------------------------------------------------
prev_state = {}  # date -> {cinema_count, all_formats, koramangala_formats}
consecutive_errors = 0
check_count = 0
dates_found = set()  # dates where IMAX was found


def notify(message):
    logger.info("Sending macOS notification and voice alert...")
    try:
        result = subprocess.run(
            ["osascript", "-e",
             f'display notification "{message}" with title "IMAX Tracker" sound name "Glass"'],
            capture_output=True, text=True, timeout=10,
        )
        if result.returncode != 0:
            logger.error(f"Notification failed: returncode={result.returncode} stderr={result.stderr}")
        else:
            logger.info("Notification sent successfully")
    except Exception as e:
        logger.error(f"Notification exception: {e}")

    try:
        subprocess.run(
            ["say", "IMAX booking found at PVR Nexus Koramangala"],
            capture_output=True, text=True, timeout=15,
        )
    except Exception as e:
        logger.error(f"Voice alert exception: {e}")


def fetch_and_parse(date, day_label):
    """Fetch the page for a given date and return parsed server_state, or None on failure."""
    global consecutive_errors

    url = f"{BASE_URL}?frmtid={FORMAT_GROUP_ID}&fromdate={date}"
    logger.debug(f"[{day_label}] Requesting URL: {url}")

    # ---- HTTP request ----
    request_start = time.time()
    try:
        resp = requests.get(url, headers=HEADERS, timeout=30)
    except requests.exceptions.ConnectionError as e:
        consecutive_errors += 1
        logger.error(f"[{day_label}] Connection failed (consecutive errors: {consecutive_errors}): {e}")
        if consecutive_errors >= MAX_CONSECUTIVE_ERRORS:
            logger.critical(f"{consecutive_errors} consecutive connection failures — check your network")
            notify(f"Tracker broken: {consecutive_errors} connection failures in a row")
        return None
    except requests.exceptions.Timeout:
        consecutive_errors += 1
        logger.error(f"[{day_label}] Request timed out after 30s (consecutive errors: {consecutive_errors})")
        return None
    except requests.exceptions.RequestException as e:
        consecutive_errors += 1
        logger.error(f"[{day_label}] Request exception (consecutive errors: {consecutive_errors}): {type(e).__name__}: {e}")
        return None

    elapsed_ms = int((time.time() - request_start) * 1000)
    logger.info(f"[{day_label}] HTTP {resp.status_code} | {len(resp.text)} bytes | {elapsed_ms}ms")

    # ---- Validate HTTP response ----
    if resp.status_code != 200:
        consecutive_errors += 1
        logger.error(f"[{day_label}] Non-200 status: {resp.status_code}")
        logger.debug(f"[{day_label}] Response headers: {dict(resp.headers)}")
        logger.debug(f"[{day_label}] Response body (first 500 chars): {resp.text[:500]}")
        return None

    if len(resp.text) < 1000:
        consecutive_errors += 1
        logger.error(f"[{day_label}] Response suspiciously small ({len(resp.text)} bytes) — possible block or empty page")
        logger.debug(f"[{day_label}] Full response: {resp.text}")
        return None

    # ---- Check for bot detection / captcha / redirect ----
    lower_text = resp.text[:5000].lower()
    if "captcha" in lower_text or "challenge" in lower_text:
        consecutive_errors += 1
        logger.error(f"[{day_label}] Response contains 'captcha' or 'challenge' — site may be blocking automated requests")
        logger.debug(f"[{day_label}] Response start: {resp.text[:1000]}")
        return None

    if "access denied" in lower_text or "403" in resp.text[:500]:
        consecutive_errors += 1
        logger.error(f"[{day_label}] Response indicates access denied")
        logger.debug(f"[{day_label}] Response start: {resp.text[:1000]}")
        return None

    if "maintenance" in lower_text or "under maintenance" in lower_text:
        consecutive_errors += 1
        logger.warning(f"[{day_label}] Site appears to be under maintenance")
        return None

    # ---- Extract __NEXT_DATA__ ----
    match = re.search(
        r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>',
        resp.text, re.DOTALL,
    )
    if not match:
        consecutive_errors += 1
        has_script = "__NEXT_DATA__" in resp.text
        title_match = re.search(r'<title>(.*?)</title>', resp.text, re.DOTALL)
        page_title = title_match.group(1) if title_match else "N/A"
        logger.error(
            f"[{day_label}] Could not extract __NEXT_DATA__ JSON. "
            f"'__NEXT_DATA__' string present: {has_script}. "
            f"Page title: {page_title}"
        )
        logger.debug(f"[{day_label}] Response first 2000 chars: {resp.text[:2000]}")
        return None

    # ---- Parse JSON ----
    raw_json = match.group(1)
    logger.debug(f"[{day_label}] __NEXT_DATA__ JSON size: {len(raw_json)} chars")
    try:
        data = json.loads(raw_json)
    except json.JSONDecodeError as e:
        consecutive_errors += 1
        logger.error(f"[{day_label}] Failed to parse __NEXT_DATA__ JSON: {e}")
        logger.debug(f"[{day_label}] JSON start: {raw_json[:500]}")
        logger.debug(f"[{day_label}] JSON end: {raw_json[-500:]}")
        return None

    # ---- Navigate data structure ----
    try:
        props = data.get("props")
        if not props:
            raise KeyError(f"Missing 'props'. Top-level keys: {list(data.keys())}")

        page_props = props.get("pageProps")
        if not page_props:
            raise KeyError(f"Missing 'pageProps'. 'props' keys: {list(props.keys())}")

        page_data = page_props.get("data")
        if not page_data:
            raise KeyError(f"Missing 'data' in pageProps. pageProps keys: {list(page_props.keys())}")

        server_state = page_data.get("serverState")
        if not server_state:
            raise KeyError(f"Missing 'serverState'. data keys: {list(page_data.keys())}")

    except KeyError as e:
        consecutive_errors += 1
        logger.error(f"[{day_label}] Page data structure changed: {e}")
        return None

    return server_state


def check_date(server_state, date, day_label):
    """Check a single date's server_state for IMAX at Koramangala. Returns True if IMAX found."""
    global consecutive_errors

    tag = f"[{day_label} {date}]"

    # ---- Validate movie content ----
    movie_contents = server_state.get("movieContents", {})
    content_data = movie_contents.get(CONTENT_ID)
    if not content_data:
        available_ids = list(movie_contents.keys())
        consecutive_errors += 1
        logger.error(
            f"{tag} Content ID '{CONTENT_ID}' not found in movieContents. "
            f"Available IDs: {available_ids}. "
            f"Movie may have been removed or ID changed."
        )
        return False

    movie_name = content_data.get("name", "UNKNOWN")
    logger.debug(f"{tag} Movie: {movie_name} (ID: {CONTENT_ID})")

    format_groups = content_data.get("languageFormatGroups", [])
    logger.info(f"{tag} Movie '{movie_name}' has {len(format_groups)} format group(s)")
    for fg in format_groups:
        logger.debug(
            f"{tag}   Format group: id={fg.get('fmtGrpId')} "
            f"lang={fg.get('language')} "
            f"sessions={fg.get('number_of_sessions')}"
        )

    if not format_groups:
        consecutive_errors += 1
        logger.error(f"{tag} No format groups found — movie may not be showing in Bengaluru anymore")
        return False

    our_group = next(
        (fg for fg in format_groups if fg.get("fmtGrpId", "").lower() == FORMAT_GROUP_ID),
        None,
    )
    if not our_group:
        group_ids = [fg.get("fmtGrpId") for fg in format_groups]
        consecutive_errors += 1
        logger.error(
            f"{tag} Format group '{FORMAT_GROUP_ID}' not found. "
            f"Available groups: {group_ids}. "
            f"Format group ID may have changed — update FORMAT_GROUP_ID in script."
        )
        return False

    logger.debug(f"{tag} Format group '{FORMAT_GROUP_ID}' found: {our_group.get('number_of_sessions')} sessions")

    # ---- Check session data ----
    session_key = f"{FORMAT_GROUP_ID}{date}"
    movie_sessions = server_state.get("movieSessions", {})
    available_session_keys = list(movie_sessions.keys())
    logger.debug(f"{tag} Available session keys: {available_session_keys}")

    sessions = movie_sessions.get(session_key)
    if not sessions:
        logger.warning(
            f"{tag} Session key '{session_key}' not found. "
            f"Available keys: {available_session_keys}. "
            f"{day_label} sessions may not be available yet."
        )
        return False

    # ---- Extract session metadata ----
    meta = sessions.get("meta")
    if not meta:
        consecutive_errors += 1
        logger.error(f"{tag} No 'meta' in sessions. Session keys: {list(sessions.keys())}")
        return False

    show_dates = meta.get("showDates", [])
    logger.debug(f"{tag} Available show dates: {show_dates}")
    if date not in show_dates:
        logger.warning(f"{tag} Target date {date} not in show dates: {show_dates}")

    entity_meta = meta.get("entityMetaData")
    if not entity_meta:
        consecutive_errors += 1
        logger.error(f"{tag} No 'entityMetaData' in meta. Meta keys: {list(meta.keys())}")
        return False

    # ---- Parse screen_format_dict ----
    screen_format_str = entity_meta.get("screen_format_dict")
    if not screen_format_str:
        consecutive_errors += 1
        logger.error(f"{tag} No 'screen_format_dict' in entityMetaData. Keys: {list(entity_meta.keys())}")
        return False

    try:
        screen_formats = json.loads(screen_format_str)
    except json.JSONDecodeError as e:
        consecutive_errors += 1
        logger.error(f"{tag} Failed to parse screen_format_dict: {e}")
        logger.debug(f"{tag} Raw value: {screen_format_str[:500]}")
        return False

    if not isinstance(screen_formats, dict):
        consecutive_errors += 1
        logger.error(f"{tag} screen_format_dict is {type(screen_formats).__name__}, expected dict")
        return False

    # ---- Analyze results ----
    num_cinemas = len(screen_formats)
    all_formats = sorted({f for fmts in screen_formats.values() for f in fmts})
    koramangala_formats = screen_formats.get(THEATRE_ENTITY_ID, [])

    # Log state changes per date
    prev = prev_state.get(date, {})
    if prev.get("cinema_count") is not None and num_cinemas != prev["cinema_count"]:
        logger.info(f"{tag} CHANGE: Cinema count {prev['cinema_count']} -> {num_cinemas}")
    if prev.get("all_formats") is not None and all_formats != prev["all_formats"]:
        logger.info(f"{tag} CHANGE: All formats {prev['all_formats']} -> {all_formats}")
    if prev.get("koramangala_formats") is not None and koramangala_formats != prev["koramangala_formats"]:
        logger.info(f"{tag} CHANGE: Koramangala formats {prev['koramangala_formats']} -> {koramangala_formats}")

    prev_state[date] = {
        "cinema_count": num_cinemas,
        "all_formats": all_formats,
        "koramangala_formats": koramangala_formats,
    }

    logger.info(f"{tag} {num_cinemas} cinemas | Formats across all: {all_formats}")

    if THEATRE_ENTITY_ID in screen_formats:
        logger.info(f"{tag} Koramangala ({THEATRE_ENTITY_ID}): {koramangala_formats}")
    else:
        logger.warning(
            f"{tag} Koramangala ({THEATRE_ENTITY_ID}) NOT listed. "
            f"Listed cinema IDs: {list(screen_formats.keys())}"
        )

    # ---- IMAX check ----
    if any("IMAX" in f.upper() for f in koramangala_formats):
        url = f"{BASE_URL}?frmtid={FORMAT_GROUP_ID}&fromdate={date}"
        msg = f"IMAX at Koramangala on {day_label} {date}! Formats: {koramangala_formats}"
        logger.info(f"{tag} *** FOUND: {msg} ***")
        logger.info(f"{tag} Book here: {url}")
        notify(msg)
        return True

    # Log IMAX at other cinemas
    imax_elsewhere = {
        cid: fmts for cid, fmts in screen_formats.items()
        if any("IMAX" in f.upper() for f in fmts)
    }
    if imax_elsewhere:
        for cid, fmts in imax_elsewhere.items():
            logger.info(f"{tag}   IMAX at other cinema {cid}: {fmts}")
    else:
        logger.info(f"{tag}   No IMAX at any cinema yet")

    return False


def check_all_dates():
    """Check all target dates. Returns True if IMAX found on any remaining date."""
    global consecutive_errors, check_count

    check_count += 1
    logger.info(f"{'=' * 40} Check #{check_count} {'=' * 40}")

    found_any = False
    dates_to_check = [(d, label) for d, label in TARGET_DATES if d not in dates_found]

    if not dates_to_check:
        logger.info("All dates already found IMAX. Nothing left to check.")
        return True

    logger.info(f"Checking {len(dates_to_check)} date(s): {', '.join(f'{label} ({d})' for d, label in dates_to_check)}")

    for date, day_label in dates_to_check:
        server_state = fetch_and_parse(date, day_label)
        if server_state is None:
            logger.warning(f"[{day_label}] Skipping analysis — fetch/parse failed")
            continue

        consecutive_errors = 0  # successful fetch resets error counter

        found = check_date(server_state, date, day_label)
        if found:
            dates_found.add(date)
            found_any = True

        # Small delay between date requests to avoid rate limiting
        if date != dates_to_check[-1][0]:
            time.sleep(2)

    if not found_any:
        remaining = [f"{label} ({d})" for d, label in dates_to_check if d not in dates_found]
        logger.info(f"No IMAX at Koramangala yet. Still watching: {', '.join(remaining)}")

    return len(dates_found) == len(TARGET_DATES)


if __name__ == "__main__":
    logger.info("=" * 60)
    logger.info("IMAX Tracker started")
    logger.info(f"  Target: {THEATRE_NAME}")
    logger.info(f"  Entity ID: {THEATRE_ENTITY_ID}")
    logger.info(f"  Dates (by preference):")
    for date, label in TARGET_DATES:
        logger.info(f"    {label} {date}")
    logger.info(f"  Content ID: {CONTENT_ID}")
    logger.info(f"  Format group: {FORMAT_GROUP_ID}")
    logger.info(f"  Check interval: {CHECK_INTERVAL}s")
    logger.info(f"  Log file: {LOG_FILE}")
    logger.info("=" * 60)

    while True:
        try:
            all_found = check_all_dates()
        except Exception as e:
            consecutive_errors += 1
            logger.critical(f"Unhandled exception: {type(e).__name__}: {e}")
            logger.critical(traceback.format_exc())
            all_found = False

        if all_found:
            logger.info("IMAX found for all dates — tracker stopping. Go book your tickets!")
            break

        if dates_found:
            found_labels = [label for d, label in TARGET_DATES if d in dates_found]
            remaining = [f"{label} ({d})" for d, label in TARGET_DATES if d not in dates_found]
            logger.info(f"Found so far: {found_labels}. Still watching: {', '.join(remaining)}")

        if consecutive_errors >= MAX_CONSECUTIVE_ERRORS:
            logger.critical(
                f"Stopping after {consecutive_errors} consecutive errors. "
                f"Something is fundamentally wrong. Check logs at {LOG_FILE}"
            )
            notify(f"IMAX Tracker stopped: {consecutive_errors} consecutive errors")
            break

        try:
            time.sleep(CHECK_INTERVAL)
        except KeyboardInterrupt:
            logger.info("Stopped by user (Ctrl+C)")
            break

    logger.info(f"Tracker ran {check_count} checks. Exiting.")
