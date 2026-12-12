"""
Vercel Python serverless endpoint to fetch missing tcgcsv market prices on demand.

Authenticated with Firebase Auth ID tokens (owner-only) so the static GitHub Pages
frontend can retrieve historical and today's prices immediately when adding or
viewing new/backdated products without falling back to purchase cost.
"""

from __future__ import annotations

import io
import json
import os
import re
import tempfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler
from typing import Dict, List, Optional, Set, Tuple

import py7zr
import pytz
import requests
from google.auth.transport import requests as google_requests
from google.oauth2 import id_token as google_id_token

FIREBASE_PROJECT_ID = os.environ.get("FIREBASE_PROJECT_ID", "tcg-tracker-b1fb3")
OWNER_EMAIL = os.environ.get("OWNER_EMAIL", "gagarwal003@gmail.com").lower()
ALLOWED_ORIGINS_RAW = os.environ.get(
    "ALLOWED_ORIGINS",
    "https://gauravagarwal003.github.io",
)
REQUEST_HEADERS = {
    "User-Agent": "TCG_Tracker/1.0 (Vercel on-demand price fetcher)"
}
MAX_REQUEST_ITEMS = 30
MAX_DATE_SPAN_DAYS = 120
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
LOCALHOST_ORIGIN_RE = re.compile(r"^http://(localhost|127\.0\.0\.1)(:\d{1,5})?$")

_GOOGLE_AUTH_REQUEST = google_requests.Request()


def today_pst_str() -> str:
    """Return today's date string (YYYY-MM-DD) in US/Pacific."""
    tz = pytz.timezone("US/Pacific")
    return datetime.now(tz).strftime("%Y-%m-%d")


def is_allowed_origin(origin: Optional[str]) -> bool:
    """Allow GitHub Pages production origin and local development origins."""
    if not origin:
        return False
    allowed = {o.strip() for o in ALLOWED_ORIGINS_RAW.split(",") if o.strip()}
    if origin in allowed:
        return True
    return bool(LOCALHOST_ORIGIN_RE.match(origin))


def verify_owner_bearer_token(auth_header: Optional[str]) -> Tuple[bool, int, str]:
    """Verify Firebase Auth Bearer token belongs to the configured owner email."""
    if not auth_header or not auth_header.startswith("Bearer "):
        return False, 401, "Missing Bearer authorization token."

    token = auth_header[len("Bearer "):].strip()
    if not token:
        return False, 401, "Empty Bearer authorization token."

    try:
        claims = google_id_token.verify_firebase_token(
            token,
            _GOOGLE_AUTH_REQUEST,
            audience=FIREBASE_PROJECT_ID,
        )
    except Exception as exc:
        return False, 401, f"Invalid Firebase ID token: {exc}"

    email = str(claims.get("email") or "").lower()
    email_verified = bool(claims.get("email_verified"))
    if not email_verified or email != OWNER_EMAIL:
        return False, 403, "Forbidden: unauthorized user account."

    return True, 200, email


def _parse_market_prices(data: object, wanted_pids: Set[str]) -> Dict[str, float]:
    """Extract {product_id: marketPrice} for positive prices from tcgcsv JSON."""
    if not isinstance(data, dict):
        return {}
    results = data.get("results")
    if not isinstance(results, list):
        return {}

    found: Dict[str, float] = {}
    for entry in results:
        if not isinstance(entry, dict):
            continue
        pid = str(entry.get("productId") or "")
        if pid not in wanted_pids:
            continue
        mp = entry.get("marketPrice")
        if mp is None:
            continue
        try:
            price = float(mp)
        except (TypeError, ValueError):
            continue
        if price > 0:
            found[pid] = price
    return found


def fetch_live_group_prices(
    cat_id: str,
    group_id: str,
    wanted_pids: Set[str],
    session: Optional[requests.Session] = None,
) -> Dict[str, float]:
    """Fetch today's live market prices for one category/group from tcgcsv.com."""
    url = f"https://tcgcsv.com/tcgplayer/{cat_id}/{group_id}/prices"
    http = session or requests
    resp = http.get(url, timeout=20, headers=REQUEST_HEADERS)
    if resp.status_code != 200:
        return {}
    return _parse_market_prices(resp.json(), wanted_pids)


def fetch_archive_prices_for_date(
    date_str: str,
    groups_by_cat: Dict[Tuple[str, str], Set[str]],
    session: Optional[requests.Session] = None,
) -> Dict[Tuple[str, str, str], float]:
    """Download one daily .ppmd.7z archive and extract only the needed group price files."""
    url = f"https://tcgcsv.com/archive/tcgplayer/prices-{date_str}.ppmd.7z"
    http = session or requests
    resp = http.get(url, timeout=45, headers=REQUEST_HEADERS)
    if resp.status_code != 200:
        return {}

    wanted_suffixes: Dict[str, Tuple[str, str]] = {}
    for cat_id, group_id in groups_by_cat:
        wanted_suffixes[f"{cat_id}/{group_id}/prices"] = (cat_id, group_id)
        wanted_suffixes[f"{date_str}/{cat_id}/{group_id}/prices"] = (cat_id, group_id)

    found: Dict[Tuple[str, str, str], float] = {}
    with tempfile.TemporaryDirectory() as exdir:
        exdir_real = os.path.realpath(exdir)
        with py7zr.SevenZipFile(io.BytesIO(resp.content), mode="r") as archive:
            archive_names = archive.getnames()
            target_to_group: Dict[str, Tuple[str, str]] = {}
            for name in archive_names:
                norm_name = name.lstrip("./")
                if norm_name in wanted_suffixes:
                    target_to_group[name] = wanted_suffixes[norm_name]

            if not target_to_group:
                return {}

            archive.extract(path=exdir, targets=list(target_to_group.keys()))

        for target_name, (cat_id, group_id) in target_to_group.items():
            extracted_path = os.path.realpath(os.path.join(exdir, target_name))
            if not extracted_path.startswith(exdir_real + os.sep):
                continue
            if not os.path.isfile(extracted_path):
                continue
            try:
                with open(extracted_path, "r", encoding="utf-8") as fh:
                    parsed = json.load(fh)
            except Exception:
                continue
            wanted_pids = groups_by_cat[(cat_id, group_id)]
            for pid, price in _parse_market_prices(parsed, wanted_pids).items():
                found[(cat_id, group_id, pid)] = price

    return found


def fetch_prices_for_single_date(
    date_str: str,
    today_str: str,
    groups_by_cat: Dict[Tuple[str, str], Set[str]],
) -> Dict[Tuple[str, str, str], float]:
    """Fetch prices for all requested products on a single date (live vs archive)."""
    with requests.Session() as session:
        if date_str >= today_str:
            found: Dict[Tuple[str, str, str], float] = {}
            for (cat_id, group_id), pids in groups_by_cat.items():
                for pid, price in fetch_live_group_prices(
                    cat_id, group_id, pids, session=session
                ).items():
                    found[(cat_id, group_id, pid)] = price
            return found
        return fetch_archive_prices_for_date(date_str, groups_by_cat, session=session)


def fill_price_gaps(
    price_dict: Dict[str, float],
    start_date_str: str,
    end_date_str: str,
) -> Tuple[Dict[str, float], List[str]]:
    """
    Fill gaps in [start_date_str, end_date_str] using carry-forward (and backward
    fill on start_date only from another market price in price_dict), matching engine.py.
    """
    start = datetime.strptime(start_date_str, "%Y-%m-%d").date()
    end = datetime.strptime(end_date_str, "%Y-%m-%d").date()
    filled: Dict[str, float] = {
        k: float(v)
        for k, v in (price_dict or {}).items()
        if DATE_RE.match(str(k)) and v is not None and float(v) > 0
    }
    gap_dates: List[str] = []

    last_known_price: Optional[float] = None
    for d_str in sorted(filled.keys()):
        d = datetime.strptime(d_str, "%Y-%m-%d").date()
        if d <= start:
            last_known_price = filled[d_str]

    if last_known_price is None:
        future_prices = [
            (datetime.strptime(d_str, "%Y-%m-%d").date(), val)
            for d_str, val in filled.items()
            if datetime.strptime(d_str, "%Y-%m-%d").date() > start
        ]
        if future_prices:
            _, next_price = min(future_prices, key=lambda x: x[0])
            first_day_str = start.strftime("%Y-%m-%d")
            filled[first_day_str] = next_price
            gap_dates.append(first_day_str)
            last_known_price = next_price

    current = start
    while current <= end:
        d_str = current.strftime("%Y-%m-%d")
        if d_str in filled and filled[d_str] > 0:
            last_known_price = filled[d_str]
        elif last_known_price is not None:
            filled[d_str] = last_known_price
            gap_dates.append(d_str)
        current += timedelta(days=1)

    return filled, gap_dates


def _validate_and_normalize_requests(
    raw_requests: object,
    today_str: str,
) -> Tuple[Optional[List[dict]], Optional[str]]:
    """Validate incoming price retrieval requests."""
    if not isinstance(raw_requests, list) or not raw_requests:
        return None, "Field 'requests' must be a non-empty list."
    if len(raw_requests) > MAX_REQUEST_ITEMS:
        return None, f"At most {MAX_REQUEST_ITEMS} products may be requested per call."

    today_date = datetime.strptime(today_str, "%Y-%m-%d").date()
    normalized: List[dict] = []

    for idx, item in enumerate(raw_requests):
        if not isinstance(item, dict):
            return None, f"Request item {idx} must be an object."
        cat_id = str(item.get("categoryId") or "").strip()
        group_id = str(item.get("group_id") or "").strip()
        product_id = str(item.get("product_id") or "").strip()
        start_date_str = str(item.get("start_date") or "").strip()[:10]
        end_date_str = str(item.get("end_date") or today_str).strip()[:10]

        if not (ID_RE.match(cat_id) and ID_RE.match(group_id) and ID_RE.match(product_id)):
            return None, f"Invalid categoryId/group_id/product_id on item {idx}."
        if not (DATE_RE.match(start_date_str) and DATE_RE.match(end_date_str)):
            return None, f"Invalid start_date/end_date format on item {idx}; use YYYY-MM-DD."

        try:
            start_d = datetime.strptime(start_date_str, "%Y-%m-%d").date()
            end_d = datetime.strptime(end_date_str, "%Y-%m-%d").date()
        except ValueError:
            return None, f"Invalid calendar date on item {idx}."

        if start_d > today_date:
            return None, f"start_date ({start_date_str}) cannot be in the future."
        if end_d > today_date:
            end_d = today_date
            end_date_str = today_str
        if end_d < start_d:
            return None, f"end_date ({end_date_str}) precedes start_date ({start_date_str})."
        if (end_d - start_d).days > MAX_DATE_SPAN_DAYS:
            return None, (
                f"Date span exceeds {MAX_DATE_SPAN_DAYS} days for PID {product_id}; "
                "use the Python/GitHub Actions backfill for long historical spans."
            )

        existing_raw = item.get("existing_prices") or {}
        existing: Dict[str, float] = {}
        if isinstance(existing_raw, dict):
            for d_k, p_v in existing_raw.items():
                if DATE_RE.match(str(d_k)):
                    try:
                        val = float(p_v)
                    except (TypeError, ValueError):
                        continue
                    if val > 0:
                        existing[str(d_k)] = val

        normalized.append({
            "key": (cat_id, group_id, product_id),
            "key_str": f"{cat_id}|{group_id}|{product_id}",
            "start_date": start_date_str,
            "end_date": end_date_str,
            "existing": existing,
        })

    return normalized, None


def resolve_price_requests(raw_requests: object, today_str: Optional[str] = None) -> Tuple[int, dict]:
    """Fetch missing tcgcsv prices across all requested products/dates and verify 100% coverage."""
    eff_today = today_str or today_pst_str()
    reqs, err = _validate_and_normalize_requests(raw_requests, eff_today)
    if err or reqs is None:
        return 400, {"success": False, "error": err or "Invalid request."}

    # Combine ranges per product key and identify missing dates.
    existing_by_key: Dict[Tuple[str, str, str], Dict[str, float]] = {}
    ranges_by_key: Dict[Tuple[str, str, str], List[Tuple[str, str]]] = {}
    needed_by_date: Dict[str, Dict[Tuple[str, str], Set[str]]] = {}

    for req in reqs:
        key = req["key"]
        existing_by_key.setdefault(key, {}).update(req["existing"])
        ranges_by_key.setdefault(key, []).append((req["start_date"], req["end_date"]))

    for key, rlist in ranges_by_key.items():
        cat_id, group_id, product_id = key
        existing = existing_by_key[key]
        for start_str, end_str in rlist:
            cur = datetime.strptime(start_str, "%Y-%m-%d").date()
            end = datetime.strptime(end_str, "%Y-%m-%d").date()
            while cur <= end:
                d_str = cur.strftime("%Y-%m-%d")
                if d_str not in existing or existing[d_str] <= 0:
                    needed_by_date.setdefault(d_str, {}).setdefault(
                        (cat_id, group_id), set()
                    ).add(product_id)
                cur += timedelta(days=1)

    if needed_by_date:
        dates = sorted(needed_by_date.keys())
        max_workers = min(4, len(dates))
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futures = {
                pool.submit(
                    fetch_prices_for_single_date,
                    d_str,
                    eff_today,
                    needed_by_date[d_str],
                ): d_str
                for d_str in dates
            }
            for fut in as_completed(futures):
                d_str = futures[fut]
                found_map = fut.result()
                for key, price in found_map.items():
                    existing_by_key.setdefault(key, {})[d_str] = price

    # Gap-fill and strictly verify every date in every requested range has a positive price.
    final_prices: Dict[str, Dict[str, float]] = {}
    gaps_filled: Dict[str, List[str]] = {}
    missing_items: List[dict] = []

    for key, rlist in ranges_by_key.items():
        cat_id, group_id, product_id = key
        key_str = f"{cat_id}|{group_id}|{product_id}"
        prices = dict(existing_by_key.get(key, {}))
        sorted_ranges = sorted(rlist, key=lambda r: r[0])

        for start_str, end_str in sorted_ranges:
            prices, gap_dates = fill_price_gaps(prices, start_str, end_str)
            if gap_dates:
                gaps_filled.setdefault(key_str, []).extend(gap_dates)

            cur = datetime.strptime(start_str, "%Y-%m-%d").date()
            end = datetime.strptime(end_str, "%Y-%m-%d").date()
            missing_dates: List[str] = []
            while cur <= end:
                d_str = cur.strftime("%Y-%m-%d")
                if d_str not in prices or prices[d_str] <= 0:
                    missing_dates.append(d_str)
                cur += timedelta(days=1)
            if missing_dates:
                missing_items.append({
                    "categoryId": cat_id,
                    "group_id": group_id,
                    "product_id": product_id,
                    "missing_dates": missing_dates,
                })

        final_prices[key_str] = dict(sorted(prices.items()))

    if missing_items:
        first = missing_items[0]
        return 422, {
            "success": False,
            "error": (
                f"Price retrieval failed without fail-safe fallback for PID "
                f"{first['product_id']} ({first['missing_dates'][0]})."
            ),
            "missing": missing_items,
        }

    return 200, {
        "success": True,
        "today_pst": eff_today,
        "prices": final_prices,
        "gaps_filled": gaps_filled,
    }


class handler(BaseHTTPRequestHandler):
    """Vercel Python HTTP handler."""

    def _send_cors_headers(self) -> None:
        origin = self.headers.get("Origin")
        if is_allowed_origin(origin):
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
            self.send_header("Access-Control-Max-Age", "86400")

    def _send_json(self, status_code: int, payload: dict) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status_code)
        self._send_cors_headers()
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self) -> None:  # noqa: N802
        self.send_response(204)
        self._send_cors_headers()
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802
        self._send_json(200, {
            "ok": True,
            "service": "tcg-tracker-price-api",
            "today_pst": today_pst_str(),
        })

    def do_POST(self) -> None:  # noqa: N802
        ok, status, detail = verify_owner_bearer_token(self.headers.get("Authorization"))
        if not ok:
            self._send_json(status, {"success": False, "error": detail})
            return

        try:
            content_length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            self._send_json(400, {"success": False, "error": "Invalid Content-Length."})
            return

        if content_length <= 0 or content_length > 1024 * 1024:
            self._send_json(400, {"success": False, "error": "Invalid request body size."})
            return

        try:
            raw_body = self.rfile.read(content_length).decode("utf-8")
            payload = json.loads(raw_body)
        except Exception:
            self._send_json(400, {"success": False, "error": "Invalid JSON body."})
            return

        if not isinstance(payload, dict):
            self._send_json(400, {"success": False, "error": "JSON body must be an object."})
            return

        resp_status, resp_payload = resolve_price_requests(payload.get("requests"))
        self._send_json(resp_status, resp_payload)
