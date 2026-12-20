"""Send NSE Top Gainers, Top Losers, and OI Spurts to Telegram (no CSV output).

Self-contained single-file script designed for GitHub Actions cron
(09:30 IST and 16:00 IST) or direct CLI use:
  python server.py
  python server.py --category NIFTY --top 5
"""

from __future__ import annotations

import argparse
import html
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_ENV_PATH = BASE_DIR / ".env"
TELEGRAM_API_BASE = "https://api.telegram.org"

NSE_BASE_URL = "https://www.nseindia.in"
NSE_HOME_URL = f"{NSE_BASE_URL}/"
NSE_VARIATIONS_API_URL = f"{NSE_BASE_URL}/api/live-analysis-variations"
NSE_OI_REFERER_URL = f"{NSE_BASE_URL}/market-data/oi-spurts"
NSE_OI_API_URL = f"{NSE_BASE_URL}/api/live-analysis-oi-spurts-underlyings"

CATEGORIES = (
    "NIFTY",
    "BANKNIFTY",
    "NIFTYNEXT50",
    "SecGtr20",
    "SecLwr20",
    "FOSec",
    "allSec",
)

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
}

# IST is fixed UTC+5:30 (India has no DST), so no external tzdata package is required.
IST = timezone(timedelta(hours=5, minutes=30), name="IST")
DEFAULT_CATEGORY = "NIFTY"
DEFAULT_TOP = 5


def _now_ist() -> datetime:
    return datetime.now(IST)


def load_env_file(env_path: Path = DEFAULT_ENV_PATH) -> None:
    """Load key=value pairs from a .env file into os.environ without overriding existing vars."""
    if not env_path.is_file():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def resolve_credentials(env_path: Path = DEFAULT_ENV_PATH) -> tuple[str, str]:
    """Read Telegram credentials from environment variables or .env file."""
    load_env_file(env_path)
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or token == "your_bot_token_here":
        raise ValueError("TELEGRAM_BOT_TOKEN is not configured.")
    if not chat_id or chat_id == "your_chat_id_here":
        raise ValueError("TELEGRAM_CHAT_ID is not configured.")
    return token, chat_id


def _post_telegram(token: str, chat_id: str, html_text: str, timeout: int = 15) -> None:
    """Send an HTML-formatted message via the Telegram Bot API."""
    url = f"{TELEGRAM_API_BASE}/bot{token}/sendMessage"
    resp = requests.post(
        url,
        json={
            "chat_id": chat_id,
            "text": html_text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        },
        timeout=timeout,
    )
    resp.raise_for_status()
    result = resp.json()
    if not result.get("ok"):
        raise RuntimeError(f"Telegram API returned error: {result}")


def create_nse_session(referer: str = NSE_HOME_URL, timeout: int = 15) -> requests.Session:
    """Create a requests session primed with NSE page cookies."""
    session = requests.Session()
    session.headers.update({**DEFAULT_HEADERS, "Referer": referer})
    resp = session.get(referer, timeout=timeout)
    resp.raise_for_status()
    return session


def fetch_variations(
    session: requests.Session,
    index: str,
    retries: int = 3,
    timeout: int = 15,
) -> dict[str, Any]:
    """Fetch gainers or loosers JSON payload from NSE."""
    last_error: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            resp = session.get(
                NSE_VARIATIONS_API_URL,
                params={"index": index},
                timeout=timeout,
            )
            resp.raise_for_status()
            payload = resp.json()
            if not isinstance(payload, dict):
                raise ValueError(f"Unexpected NSE API response format for '{index}'.")
            return payload
        except (requests.RequestException, ValueError) as exc:
            last_error = exc
            if attempt < retries:
                time.sleep(1.5 * attempt)
                # Refresh session cookies on retry in case of 401/403 expiry.
                try:
                    resp = session.get(NSE_HOME_URL, timeout=timeout)
                    resp.raise_for_status()
                except requests.RequestException:
                    pass

    raise RuntimeError(
        f"Failed to fetch NSE '{index}' data after {retries} attempts: {last_error}"
    )


def format_change(item: dict[str, Any]) -> str:
    """Compute price change (LTP - prev_price)."""
    ltp = item.get("ltp")
    prev = item.get("prev_price")
    if isinstance(ltp, (int, float)) and isinstance(prev, (int, float)):
        return f"{ltp - prev:,.2f}"
    return "-"


def format_table(title: str, rows: list[dict[str, Any]], timestamp: str | None = None) -> str:
    """Format rows as a text table matching the NSE Market Snapshot layout."""
    header = f"{'SYMBOL':<12} {'LTP':>9} {'CHNG':>9} {'%CHNG':>7} {'VOLUME':>10} {'VALUE':>12}"
    separator = "-" * len(header)

    heading = title
    if timestamp:
        heading += f" (As of {timestamp})"

    lines = [heading, separator, header, separator]
    if not rows:
        lines.append("No data available.")
        lines.append(separator)
        return "\n".join(lines)

    for item in rows:
        symbol = str(item.get("symbol", ""))
        ltp = item.get("ltp")
        ltp_str = f"{ltp:,.2f}" if isinstance(ltp, (int, float)) else "-"
        chng_str = format_change(item)
        pct = item.get("perChange")
        pct_str = f"{pct:.2f}" if isinstance(pct, (int, float)) else "-"
        volume = str(item.get("trade_quantity", "-"))
        value = str(item.get("turnover", "-"))
        lines.append(
            f"{symbol:<12} {ltp_str:>9} {chng_str:>9} {pct_str:>7} {volume:>10} {value:>12}"
        )
    lines.append(separator)
    return "\n".join(lines)


def fetch_and_build_report(category: str, top: int) -> tuple[str, str]:
    """Fetch gainers and losers and return (plain_text, telegram_html)."""
    session = create_nse_session(referer=NSE_HOME_URL)
    gainers_payload = fetch_variations(session, index="gainers")
    # NSE's backend spells the query parameter as "loosers".
    losers_payload = fetch_variations(session, index="loosers")

    gainers_section = gainers_payload.get(category, {})
    losers_section = losers_payload.get(category, {})

    gainers = gainers_section.get("data", [])[:top]
    losers = losers_section.get("data", [])[:top]

    gainers_table = format_table(
        f"Top {len(gainers)} Gainers [{category}]",
        gainers,
        timestamp=gainers_section.get("timestamp"),
    )
    losers_table = format_table(
        f"Top {len(losers)} Losers [{category}]",
        losers,
        timestamp=losers_section.get("timestamp"),
    )

    plain_text = f"{gainers_table}\n\n{losers_table}"
    # Compact monospaced layout fits cleanly on mobile Telegram screens.
    tg_lines = [
        f"<b>NSE Market Snapshot [{html.escape(category)}]</b>",
    ]
    g_ts = gainers_section.get("timestamp")
    if g_ts:
        tg_lines.append(f"<i>As of {html.escape(str(g_ts))}</i>")

    def build_compact_block(label: str, items: list[dict[str, Any]]) -> str:
        rows = [f"{'SYMBOL':<10} {'LTP':>9} {'%CHNG':>7}", "-" * 28]
        for item in items:
            sym = str(item.get("symbol", ""))[:10]
            ltp = item.get("ltp")
            ltp_s = f"{ltp:,.2f}" if isinstance(ltp, (int, float)) else "-"
            pct = item.get("perChange")
            pct_s = f"{pct:+.2f}%" if isinstance(pct, (int, float)) else "-"
            rows.append(f"{sym:<10} {ltp_s:>9} {pct_s:>7}")
        return f"\n<b>{html.escape(label)}</b>\n<pre>{html.escape(chr(10).join(rows))}</pre>"

    tg_lines.append(build_compact_block(f"Top {len(gainers)} Gainers", gainers))
    tg_lines.append(build_compact_block(f"Top {len(losers)} Losers", losers))
    return plain_text, "\n".join(tg_lines)


def fetch_oi_spurts(retries: int = 3, timeout: int = 15) -> dict[str, Any]:
    """Create a primed NSE session and fetch the OI spurts JSON payload."""
    session = requests.Session()
    session.headers.update({**DEFAULT_HEADERS, "Referer": NSE_OI_REFERER_URL})

    last_error: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            # NSE requires valid session cookies from a page visit before API calls.
            page_resp = session.get(NSE_OI_REFERER_URL, timeout=timeout)
            page_resp.raise_for_status()

            api_resp = session.get(NSE_OI_API_URL, timeout=timeout)
            api_resp.raise_for_status()

            payload = api_resp.json()
            if "data" not in payload or not isinstance(payload["data"], list):
                raise ValueError("Unexpected NSE API response format: missing 'data' list.")
            return payload
        except (requests.RequestException, ValueError) as exc:
            last_error = exc
            if attempt < retries:
                time.sleep(1.5 * attempt)

    raise RuntimeError(f"Failed to fetch NSE OI Spurts data after {retries} attempts: {last_error}")


def get_top_bottom_by_oi_pct(
    rows: list[dict[str, Any]], count: int = 5
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Sort scrips by '%chng in OI' descending and return top and bottom entries."""
    valid_rows = [r for r in rows if isinstance(r.get("avgInOI"), (int, float))]
    sorted_rows = sorted(valid_rows, key=lambda r: float(r["avgInOI"]), reverse=True)
    top = sorted_rows[:count]
    bottom = list(reversed(sorted_rows[-count:])) if count > 0 else []
    return top, bottom


def build_oi_spurts_telegram_message(payload: dict[str, Any], count: int = 5) -> str:
    """Format the top and bottom OI spurts as a compact HTML message for Telegram."""
    rows = payload.get("data", [])
    top, bottom = get_top_bottom_by_oi_pct(rows, count=count)
    curr_date = payload.get("currTradingDate", "")
    prev_date = payload.get("prevTradingDate", "")
    timestamp = payload.get("timestamp", "")

    lines = ["<b>NSE OI Spurts (Underlyings)</b>"]
    if timestamp:
        lines.append(f"<i>As of {html.escape(str(timestamp))}</i>")
    elif curr_date and prev_date:
        lines.append(f"<i>{html.escape(str(curr_date))} vs {html.escape(str(prev_date))}</i>")

    def build_block(label: str, items: list[dict[str, Any]]) -> str:
        table = [f"{'SYMBOL':<11} {'OI %':>8} {'LTP':>9}", "-" * 30]
        for item in items:
            sym = str(item.get("symbol", ""))[:11]
            oi_pct = item.get("avgInOI")
            oi_s = f"{float(oi_pct):+.2f}%" if isinstance(oi_pct, (int, float)) else "-"
            ltp = item.get("underlyingValue")
            ltp_s = f"{float(ltp):,.2f}" if isinstance(ltp, (int, float)) else "-"
            table.append(f"{sym:<11} {oi_s:>8} {ltp_s:>9}")
        return f"\n<b>{html.escape(label)}</b>\n<pre>{html.escape(chr(10).join(table))}</pre>"

    lines.append(build_block(f"Top {len(top)} by Change in OI %", top))
    lines.append(build_block(f"Bottom {len(bottom)} by Change in OI %", bottom))
    return "\n".join(lines)


def fetch_all_reports(category: str = DEFAULT_CATEGORY, top: int = DEFAULT_TOP) -> dict[str, Any]:
    """Fetch gainers/losers and OI spurts without writing any CSV files."""
    report: dict[str, Any] = {
        "fetched_at": _now_ist().strftime("%Y-%m-%d %H:%M:%S IST"),
        "gl_plain": None,
        "gl_html": None,
        "gl_error": None,
        "oi_payload": None,
        "oi_html": None,
        "oi_error": None,
    }

    try:
        plain_text, tg_html = fetch_and_build_report(category=category, top=top)
        report["gl_plain"] = plain_text
        report["gl_html"] = tg_html
    except Exception as exc:
        report["gl_error"] = str(exc)

    try:
        oi_payload = fetch_oi_spurts()
        report["oi_payload"] = oi_payload
        report["oi_html"] = build_oi_spurts_telegram_message(oi_payload, count=top)
    except Exception as exc:
        report["oi_error"] = str(exc)

    return report


def send_all_updates(
    token: str,
    chat_id: str,
    category: str = DEFAULT_CATEGORY,
    top: int = DEFAULT_TOP,
) -> list[str]:
    """Fetch fresh NSE data and send both Telegram updates. Returns status log lines."""
    report = fetch_all_reports(category=category, top=top)
    logs: list[str] = []

    if report["gl_html"]:
        try:
            _post_telegram(token, chat_id, report["gl_html"])
            logs.append(f"[{_now_ist():%Y-%m-%d %H:%M:%S IST}] Sent Gainers & Losers [{category}].")
        except Exception as exc:
            logs.append(
                f"[{_now_ist():%Y-%m-%d %H:%M:%S IST}] ERROR sending Gainers & Losers: {exc}"
            )
    else:
        logs.append(
            f"[{_now_ist():%Y-%m-%d %H:%M:%S IST}] ERROR fetching Gainers & Losers: "
            f"{report['gl_error']}"
        )

    if report["oi_html"]:
        try:
            _post_telegram(token, chat_id, report["oi_html"])
            logs.append(f"[{_now_ist():%Y-%m-%d %H:%M:%S IST}] Sent OI Spurts.")
        except Exception as exc:
            logs.append(f"[{_now_ist():%Y-%m-%d %H:%M:%S IST}] ERROR sending OI Spurts: {exc}")
    else:
        logs.append(
            f"[{_now_ist():%Y-%m-%d %H:%M:%S IST}] ERROR fetching OI Spurts: {report['oi_error']}"
        )

    return logs


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Send NSE Gainers/Losers and OI Spurts to Telegram (no CSV files)."
    )
    parser.add_argument(
        "-c",
        "--category",
        choices=CATEGORIES,
        default=DEFAULT_CATEGORY,
        help=f"NSE category for gainers/losers (default: {DEFAULT_CATEGORY}).",
    )
    parser.add_argument(
        "-n",
        "--top",
        type=int,
        default=DEFAULT_TOP,
        help=f"Number of rows per section (default: {DEFAULT_TOP}).",
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        default=DEFAULT_ENV_PATH,
        help=f"Path to .env file (default: {DEFAULT_ENV_PATH}).",
    )
    parser.add_argument(
        "--send-now",
        action="store_true",
        help="Optional no-op flag kept for compatibility (sending now is the default).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    token, chat_id = resolve_credentials(env_path=args.env_file)
    logs = send_all_updates(token, chat_id, category=args.category, top=args.top)
    for line in logs:
        print(line, flush=True)

    # Fail non-zero if no message succeeded so GitHub Actions surfaces errors.
    sent_ok = any("] Sent " in line for line in logs)
    return 0 if sent_ok else 1


if __name__ == "__main__":
    sys.exit(main())
