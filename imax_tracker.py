import sys
import os
import requests
import json
import re
import time
import subprocess
import logging
import traceback
import platform
from datetime import datetime, timedelta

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
prev_state = {}       # date -> {cinema_count, all_formats, koramangala_formats, cinema_ids, response_bytes}
consecutive_errors = 0
check_count = 0
notified_dates = set()
tracker_start_time = None

# Lifetime stats
total_requests = 0
total_bytes = 0
total_request_time_ms = 0
total_network_errors = 0
total_parse_errors = 0
total_imax_detections = 0


def notify(message):
    logger.info(f"Sending macOS notification: {message}")
    try:
        result = subprocess.run(
            ["osascript", "-e",
             f'display notification "{message}" with title "IMAX Tracker" sound name "Glass"'],
            capture_output=True, text=True, timeout=10,
        )
        if result.returncode != 0:
            logger.error(f"Notification failed: returncode={result.returncode} stderr={result.stderr.strip()}")
        else:
            logger.info("Notification sent successfully")
    except subprocess.TimeoutExpired:
        logger.error("Notification timed out after 10s")
    except FileNotFoundError:
        logger.error("osascript not found — not running on macOS?")
    except Exception as e:
        logger.error(f"Notification exception: {type(e).__name__}: {e}")

    logger.info("Sending voice alert...")
    try:
        result = subprocess.run(
            ["say", "IMAX booking found at PVR Nexus Koramangala"],
            capture_output=True, text=True, timeout=15,
        )
        if result.returncode != 0:
            logger.error(f"Voice alert failed: returncode={result.returncode} stderr={result.stderr.strip()}")
        else:
            logger.info("Voice alert sent successfully")
    except subprocess.TimeoutExpired:
        logger.error("Voice alert timed out after 15s")
    except FileNotFoundError:
        logger.error("'say' command not found — not running on macOS?")
    except Exception as e:
        logger.error(f"Voice alert exception: {type(e).__name__}: {e}")


def fetch_and_parse(date, day_label):
    """Fetch the page for a given date and return parsed server_state, or None on failure."""
    global consecutive_errors, total_requests, total_bytes, total_request_time_ms
    global total_network_errors, total_parse_errors

    url = f"{BASE_URL}?frmtid={FORMAT_GROUP_ID}&fromdate={date}"
    logger.debug(f"[{day_label}] Requesting URL: {url}")

    # ---- HTTP request ----
    total_requests += 1
    request_start = time.time()
    try:
        resp = requests.get(url, headers=HEADERS, timeout=30)
    except requests.exceptions.ConnectionError as e:
        consecutive_errors += 1
        total_network_errors += 1
        error_type = type(e.__cause__).__name__ if e.__cause__ else "ConnectionError"
        logger.error(
            f"[{day_label}] Connection failed (consecutive: {consecutive_errors}, "
            f"total network errors: {total_network_errors}): {error_type}: {e}"
        )
        if consecutive_errors >= MAX_CONSECUTIVE_ERRORS:
            logger.critical(f"{consecutive_errors} consecutive connection failures — check your network")
            notify(f"Tracker broken: {consecutive_errors} connection failures in a row")
        return None
    except requests.exceptions.Timeout:
        consecutive_errors += 1
        total_network_errors += 1
        logger.error(
            f"[{day_label}] Request timed out after 30s "
            f"(consecutive: {consecutive_errors}, total network errors: {total_network_errors})"
        )
        return None
    except requests.exceptions.SSLError as e:
        consecutive_errors += 1
        total_network_errors += 1
        logger.error(f"[{day_label}] SSL error (consecutive: {consecutive_errors}): {e}")
        return None
    except requests.exceptions.TooManyRedirects as e:
        consecutive_errors += 1
        total_network_errors += 1
        logger.error(f"[{day_label}] Too many redirects (consecutive: {consecutive_errors}): {e}")
        return None
    except requests.exceptions.RequestException as e:
        consecutive_errors += 1
        total_network_errors += 1
        logger.error(
            f"[{day_label}] Request exception (consecutive: {consecutive_errors}, "
            f"total network errors: {total_network_errors}): {type(e).__name__}: {e}"
        )
        return None

    elapsed_ms = int((time.time() - request_start) * 1000)
    total_request_time_ms += elapsed_ms
    response_bytes = len(resp.text)
    total_bytes += response_bytes

    logger.info(f"[{day_label}] HTTP {resp.status_code} | {response_bytes:,} bytes | {elapsed_ms}ms")
    logger.debug(f"[{day_label}] Response headers: Content-Type={resp.headers.get('Content-Type', 'N/A')}, "
                 f"Server={resp.headers.get('Server', 'N/A')}, "
                 f"Cache-Control={resp.headers.get('Cache-Control', 'N/A')}, "
                 f"X-Cache={resp.headers.get('X-Cache', 'N/A')}")

    # ---- Validate HTTP response ----
    if resp.status_code != 200:
        consecutive_errors += 1
        logger.error(f"[{day_label}] Non-200 status: {resp.status_code} {resp.reason}")
        logger.debug(f"[{day_label}] All response headers: {dict(resp.headers)}")
        logger.debug(f"[{day_label}] Response body (first 500 chars): {resp.text[:500]}")
        if resp.status_code == 429:
            logger.error(f"[{day_label}] Rate limited (429)! Consider increasing CHECK_INTERVAL.")
        elif resp.status_code == 503:
            logger.error(f"[{day_label}] Service unavailable (503) — site may be deploying or overloaded.")
        elif resp.status_code >= 500:
            logger.error(f"[{day_label}] Server error ({resp.status_code}) — site-side issue.")
        elif resp.status_code in (301, 302, 307, 308):
            logger.error(f"[{day_label}] Redirect to: {resp.headers.get('Location', 'N/A')}")
        return None

    if response_bytes < 1000:
        consecutive_errors += 1
        logger.error(f"[{day_label}] Response suspiciously small ({response_bytes} bytes) — possible block or empty page")
        logger.debug(f"[{day_label}] Full response: {resp.text}")
        return None

    if response_bytes < 50000:
        logger.warning(f"[{day_label}] Response smaller than usual ({response_bytes:,} bytes, normally 500K+) — may be partial")

    # ---- Check for bot detection / captcha / redirect ----
    lower_text = resp.text[:5000].lower()
    title_match = re.search(r'<title>(.*?)</title>', resp.text[:3000], re.DOTALL)
    page_title = title_match.group(1).strip() if title_match else "N/A"
    logger.debug(f"[{day_label}] Page title: {page_title}")

    if "captcha" in lower_text or "challenge" in lower_text:
        consecutive_errors += 1
        logger.error(f"[{day_label}] Response contains 'captcha' or 'challenge' — bot detection triggered")
        logger.error(f"[{day_label}] Page title: {page_title}")
        logger.debug(f"[{day_label}] Response start: {resp.text[:1000]}")
        return None

    if "access denied" in lower_text:
        consecutive_errors += 1
        logger.error(f"[{day_label}] Response body contains 'access denied' — IP may be blocked")
        logger.error(f"[{day_label}] Page title: {page_title}")
        logger.debug(f"[{day_label}] Response start: {resp.text[:1000]}")
        return None

    if "maintenance" in lower_text or "under maintenance" in lower_text:
        consecutive_errors += 1
        logger.warning(f"[{day_label}] Site appears to be under maintenance. Page title: {page_title}")
        return None

    if "cloudflare" in lower_text or "cf-browser-verification" in lower_text:
        consecutive_errors += 1
        logger.error(f"[{day_label}] Cloudflare challenge detected — bot protection active")
        logger.debug(f"[{day_label}] Response start: {resp.text[:1000]}")
        return None

    # ---- Extract __NEXT_DATA__ ----
    match = re.search(
        r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>',
        resp.text, re.DOTALL,
    )
    if not match:
        consecutive_errors += 1
        total_parse_errors += 1
        has_script = "__NEXT_DATA__" in resp.text
        logger.error(
            f"[{day_label}] Could not extract __NEXT_DATA__ JSON. "
            f"'__NEXT_DATA__' string present in HTML: {has_script}. "
            f"Page title: {page_title}. "
            f"Total parse errors: {total_parse_errors}"
        )
        logger.debug(f"[{day_label}] Response first 2000 chars: {resp.text[:2000]}")
        return None

    # ---- Parse JSON ----
    raw_json = match.group(1)
    logger.debug(f"[{day_label}] __NEXT_DATA__ JSON size: {len(raw_json):,} chars")
    try:
        data = json.loads(raw_json)
    except json.JSONDecodeError as e:
        consecutive_errors += 1
        total_parse_errors += 1
        logger.error(f"[{day_label}] Failed to parse __NEXT_DATA__ JSON at line {e.lineno} col {e.colno}: {e.msg}")
        logger.debug(f"[{day_label}] JSON start: {raw_json[:500]}")
        logger.debug(f"[{day_label}] JSON end: {raw_json[-500:]}")
        return None

    logger.debug(f"[{day_label}] __NEXT_DATA__ top-level keys: {list(data.keys())}")

    # ---- Navigate data structure ----
    try:
        props = data.get("props")
        if not props:
            raise KeyError(f"Missing 'props'. Top-level keys: {list(data.keys())}")
        logger.debug(f"[{day_label}] props keys: {list(props.keys())}")

        page_props = props.get("pageProps")
        if not page_props:
            raise KeyError(f"Missing 'pageProps'. 'props' keys: {list(props.keys())}")
        logger.debug(f"[{day_label}] pageProps keys: {list(page_props.keys())}")

        page_data = page_props.get("data")
        if not page_data:
            raise KeyError(f"Missing 'data' in pageProps. pageProps keys: {list(page_props.keys())}")
        logger.debug(f"[{day_label}] pageProps.data keys: {list(page_data.keys())}")

        server_state = page_data.get("serverState")
        if not server_state:
            raise KeyError(f"Missing 'serverState'. data keys: {list(page_data.keys())}")
        logger.debug(f"[{day_label}] serverState keys: {list(server_state.keys())}")

    except KeyError as e:
        consecutive_errors += 1
        total_parse_errors += 1
        logger.error(f"[{day_label}] Page data structure changed (total parse errors: {total_parse_errors}): {e}")
        return None

    # ---- Validate queryState ----
    query_state = server_state.get("queryState", {})
    logger.debug(f"[{day_label}] queryState: {query_state}")
    qs_frmtid = query_state.get("frmtid", "")
    qs_date = query_state.get("fromdate", "")
    if qs_frmtid != FORMAT_GROUP_ID:
        logger.warning(f"[{day_label}] queryState.frmtid mismatch: expected '{FORMAT_GROUP_ID}', got '{qs_frmtid}'")
    if qs_date != date:
        logger.warning(f"[{day_label}] queryState.fromdate mismatch: expected '{date}', got '{qs_date}'")

    return server_state


def check_date(server_state, date, day_label):
    """Check a single date's server_state for IMAX at Koramangala. Returns True if IMAX found."""
    global consecutive_errors, total_imax_detections

    tag = f"[{day_label} {date}]"

    # ---- Validate movie content ----
    movie_contents = server_state.get("movieContents", {})
    logger.debug(f"{tag} movieContents has {len(movie_contents)} content ID(s): {list(movie_contents.keys())}")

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
    is_released = content_data.get("isReleased", "N/A")
    censor = content_data.get("censor", "N/A")
    duration = content_data.get("duration", "N/A")
    primary_lang = content_data.get("primary_language", "N/A")
    logger.debug(f"{tag} Movie: {movie_name} | Released: {is_released} | Censor: {censor} | Duration: {duration}min | Language: {primary_lang}")

    format_groups = content_data.get("languageFormatGroups", [])
    logger.info(f"{tag} Movie '{movie_name}' has {len(format_groups)} format group(s)")
    for fg in format_groups:
        logger.debug(
            f"{tag}   Format group: id={fg.get('fmtGrpId')} | "
            f"lang={fg.get('language')} ({fg.get('native_language', 'N/A')}) | "
            f"sessions={fg.get('number_of_sessions')} | "
            f"preferred={fg.get('is_preferred')}"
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

    our_session_count = our_group.get("number_of_sessions", "?")
    logger.debug(f"{tag} Our format group '{FORMAT_GROUP_ID}': {our_session_count} sessions")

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

    logger.debug(f"{tag} Session data keys: {list(sessions.keys())}")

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

    server_time = sessions.get("serverTime", "N/A")
    logger.debug(f"{tag} Server time: {server_time}")

    entity_meta = meta.get("entityMetaData")
    if not entity_meta:
        consecutive_errors += 1
        logger.error(f"{tag} No 'entityMetaData' in meta. Meta keys: {list(meta.keys())}")
        return False

    # ---- Log entity metadata details ----
    entity_ids_str = entity_meta.get("entity_ids", "")
    entity_ids_list = [eid.strip() for eid in entity_ids_str.split(",") if eid.strip()] if entity_ids_str else []
    logger.debug(f"{tag} entity_ids ({len(entity_ids_list)}): {entity_ids_list}")
    logger.debug(f"{tag} num_show_total: {entity_meta.get('num_show_total', 'N/A')}")
    logger.debug(f"{tag} min_price_cinema: {entity_meta.get('min_price_cinema', 'N/A')}")
    logger.debug(f"{tag} max_price_cinema: {entity_meta.get('max_price_cinema', 'N/A')}")
    logger.debug(f"{tag} cinema_distance: {entity_meta.get('cinema_distance', 'N/A')}")

    # ---- Parse screen_format_dict ----
    screen_format_str = entity_meta.get("screen_format_dict")
    if not screen_format_str:
        consecutive_errors += 1
        logger.error(f"{tag} No 'screen_format_dict' in entityMetaData. Keys: {list(entity_meta.keys())}")
        return False

    logger.debug(f"{tag} screen_format_dict raw length: {len(screen_format_str)} chars")

    try:
        screen_formats = json.loads(screen_format_str)
    except json.JSONDecodeError as e:
        consecutive_errors += 1
        total_parse_errors += 1
        logger.error(f"{tag} Failed to parse screen_format_dict: {e}")
        logger.debug(f"{tag} Raw value: {screen_format_str[:500]}")
        return False

    if not isinstance(screen_formats, dict):
        consecutive_errors += 1
        logger.error(f"{tag} screen_format_dict is {type(screen_formats).__name__}, expected dict")
        return False

    # ---- Parse show_language_dict ----
    show_lang_str = entity_meta.get("show_language_dict", "{}")
    try:
        show_lang_dict = json.loads(show_lang_str)
        koramangala_langs = show_lang_dict.get(THEATRE_ENTITY_ID, [])
        if koramangala_langs:
            logger.debug(f"{tag} Koramangala languages: {koramangala_langs}")
    except (json.JSONDecodeError, AttributeError):
        logger.debug(f"{tag} Could not parse show_language_dict")

    # ---- Analyze results ----
    num_cinemas = len(screen_formats)
    all_formats = sorted({f for fmts in screen_formats.values() for f in fmts})
    koramangala_formats = screen_formats.get(THEATRE_ENTITY_ID, [])
    cinema_ids = sorted(screen_formats.keys())

    # Log state changes per date
    prev = prev_state.get(date, {})

    if prev.get("cinema_count") is not None and num_cinemas != prev["cinema_count"]:
        diff = num_cinemas - prev["cinema_count"]
        direction = "added" if diff > 0 else "removed"
        logger.info(f"{tag} CHANGE: Cinema count {prev['cinema_count']} -> {num_cinemas} ({abs(diff)} {direction})")
        # Log which cinema IDs were added or removed
        prev_ids = set(prev.get("cinema_ids", []))
        curr_ids = set(cinema_ids)
        added = curr_ids - prev_ids
        removed = prev_ids - curr_ids
        if added:
            logger.info(f"{tag}   New cinema IDs: {sorted(added)}")
        if removed:
            logger.info(f"{tag}   Removed cinema IDs: {sorted(removed)}")

    if prev.get("all_formats") is not None and all_formats != prev["all_formats"]:
        old_set = set(prev["all_formats"])
        new_set = set(all_formats)
        added_fmts = new_set - old_set
        removed_fmts = old_set - new_set
        logger.info(f"{tag} CHANGE: All formats {prev['all_formats']} -> {all_formats}")
        if added_fmts:
            logger.info(f"{tag}   New formats: {sorted(added_fmts)}")
        if removed_fmts:
            logger.info(f"{tag}   Removed formats: {sorted(removed_fmts)}")

    if prev.get("koramangala_formats") is not None and koramangala_formats != prev["koramangala_formats"]:
        logger.info(f"{tag} CHANGE: Koramangala formats {prev['koramangala_formats']} -> {koramangala_formats}")

    if prev.get("response_bytes") is not None:
        byte_diff = abs((prev.get("response_bytes", 0) or 0) - num_cinemas)
        # only log large response size changes (>20% difference)
        prev_bytes = prev.get("response_bytes", 0) or 1
        # (we skip this to avoid noise)

    prev_state[date] = {
        "cinema_count": num_cinemas,
        "all_formats": all_formats,
        "koramangala_formats": koramangala_formats,
        "cinema_ids": cinema_ids,
    }

    logger.info(f"{tag} {num_cinemas} cinemas | Formats across all: {all_formats}")

    # Log all cinemas and their formats for full visibility
    logger.debug(f"{tag} Full cinema breakdown:")
    for cid in cinema_ids:
        fmts = screen_formats[cid]
        marker = " <-- TARGET" if cid == THEATRE_ENTITY_ID else ""
        logger.debug(f"{tag}   Cinema {cid}: {fmts}{marker}")

    if THEATRE_ENTITY_ID in screen_formats:
        logger.info(f"{tag} Koramangala ({THEATRE_ENTITY_ID}): {koramangala_formats}")
    else:
        logger.warning(
            f"{tag} Koramangala ({THEATRE_ENTITY_ID}) NOT listed in sessions. "
            f"Listed cinema IDs ({num_cinemas}): {cinema_ids}"
        )

    # ---- IMAX check ----
    has_imax = any("IMAX" in f.upper() for f in koramangala_formats)
    if has_imax:
        total_imax_detections += 1
        url = f"{BASE_URL}?frmtid={FORMAT_GROUP_ID}&fromdate={date}"
        logger.info(f"{tag} *** IMAX AVAILABLE: {koramangala_formats} ***")
        logger.info(f"{tag} Book here: {url}")
        logger.info(f"{tag} Total IMAX detections so far: {total_imax_detections}")
        if date not in notified_dates:
            logger.info(f"{tag} First detection for this date — sending notification")
            notify(f"IMAX at Koramangala on {day_label} {date}! Formats: {koramangala_formats}")
            notified_dates.add(date)
        else:
            logger.debug(f"{tag} Already notified for this date — skipping notification")

    # Log IMAX at other cinemas
    imax_elsewhere = {
        cid: fmts for cid, fmts in screen_formats.items()
        if any("IMAX" in f.upper() for f in fmts)
    }
    if imax_elsewhere:
        for cid, fmts in imax_elsewhere.items():
            if cid != THEATRE_ENTITY_ID:
                logger.info(f"{tag}   IMAX at other cinema {cid}: {fmts}")
    elif not has_imax:
        logger.info(f"{tag}   No IMAX at any cinema yet")

    # Log other premium formats at Koramangala
    non_standard = [f for f in koramangala_formats if f not in ("2D", "3D")]
    if non_standard and not has_imax:
        logger.debug(f"{tag} Koramangala premium formats (non-IMAX): {non_standard}")

    return has_imax


def check_all_dates():
    """Check all target dates. Never stops — keeps checking every cycle."""
    global consecutive_errors, check_count

    check_count += 1
    uptime = str(timedelta(seconds=int(time.time() - tracker_start_time))) if tracker_start_time else "N/A"
    avg_req_ms = total_request_time_ms // max(total_requests, 1)

    logger.info(f"{'=' * 40} Check #{check_count} {'=' * 40}")
    logger.info(
        f"Checking {len(TARGET_DATES)} date(s): "
        f"{', '.join(f'{label} ({d})' for d, label in TARGET_DATES)}"
    )
    logger.debug(
        f"Lifetime stats: uptime={uptime} | checks={check_count} | "
        f"requests={total_requests} | bytes={total_bytes:,} | "
        f"avg_latency={avg_req_ms}ms | "
        f"network_errors={total_network_errors} | parse_errors={total_parse_errors} | "
        f"imax_detections={total_imax_detections} | "
        f"consecutive_errors={consecutive_errors}"
    )

    imax_status = {}

    for i, (date, day_label) in enumerate(TARGET_DATES):
        server_state = fetch_and_parse(date, day_label)
        if server_state is None:
            logger.warning(f"[{day_label}] Skipping analysis — fetch/parse failed")
            imax_status[day_label] = "FETCH FAILED"
            continue

        consecutive_errors = 0

        found = check_date(server_state, date, day_label)
        imax_status[day_label] = "IMAX OPEN" if found else "not yet"

        if i < len(TARGET_DATES) - 1:
            time.sleep(2)

    summary = " | ".join(f"{label}: {imax_status.get(label, '?')}" for _, label in TARGET_DATES)
    logger.info(f"Status: {summary}")

    # Log lifetime stats to console every 50 checks
    if check_count % 50 == 0:
        logger.info(
            f"[Stats] Uptime: {uptime} | Requests: {total_requests} | "
            f"Data: {total_bytes / 1_000_000:.1f} MB | Avg latency: {avg_req_ms}ms | "
            f"Network errors: {total_network_errors} | Parse errors: {total_parse_errors}"
        )


if __name__ == "__main__":
    tracker_start_time = time.time()

    logger.info("=" * 60)
    logger.info("IMAX Tracker started")
    logger.info(f"  Target theatre: {THEATRE_NAME}")
    logger.info(f"  Theatre entity ID: {THEATRE_ENTITY_ID}")
    logger.info(f"  Movie content ID: {CONTENT_ID}")
    logger.info(f"  Format group ID: {FORMAT_GROUP_ID}")
    logger.info(f"  Dates to track (by preference):")
    for date, label in TARGET_DATES:
        logger.info(f"    {label} {date}")
    logger.info(f"  Check interval: {CHECK_INTERVAL}s")
    logger.info(f"  Max consecutive errors before stop: {MAX_CONSECUTIVE_ERRORS}")
    logger.info(f"  Log file: {LOG_FILE}")
    logger.info(f"  Python: {platform.python_version()}")
    logger.info(f"  Platform: {platform.platform()}")
    logger.info(f"  Requests lib: {requests.__version__}")
    logger.info(f"  Started at: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    logger.info("=" * 60)

    while True:
        try:
            check_all_dates()
        except Exception as e:
            consecutive_errors += 1
            logger.critical(f"Unhandled exception: {type(e).__name__}: {e}")
            logger.critical(traceback.format_exc())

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

    uptime = str(timedelta(seconds=int(time.time() - tracker_start_time)))
    logger.info(f"Tracker ran {check_count} checks over {uptime}.")
    logger.info(
        f"Final stats: requests={total_requests} | bytes={total_bytes:,} | "
        f"network_errors={total_network_errors} | parse_errors={total_parse_errors} | "
        f"imax_detections={total_imax_detections}"
    )
    logger.info("Exiting.")
