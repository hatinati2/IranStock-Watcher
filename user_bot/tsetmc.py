"""TSETMC instrument search isolated for the user bot."""
from __future__ import annotations

import threading
import time
import urllib.parse

import requests

API_ROOT = "https://cdn.tsetmc.com/api"
SEARCH_CONNECT_TIMEOUT_SECONDS = 3
SEARCH_READ_TIMEOUT_SECONDS = 5
SEARCH_CACHE_TTL_SECONDS = 90
SEARCH_CACHE_MAX_ENTRIES = 256

_SEARCH_CACHE: dict[tuple[str, int], tuple[float, list[dict]]] = {}
_SEARCH_CACHE_LOCK = threading.Lock()

_REQUEST_HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/126 Safari/537.36",
    "Accept": "application/json,text/plain,*/*",
    "Referer": "https://tsetmc.ir/",
    "Origin": "https://tsetmc.ir",
}


def _copy_results(results: list[dict]) -> list[dict]:
    return [dict(item) for item in results]


def _cached_results(key: tuple[str, int]) -> list[dict] | None:
    now = time.monotonic()
    with _SEARCH_CACHE_LOCK:
        cached = _SEARCH_CACHE.get(key)
        if cached is None:
            return None
        expires_at, results = cached
        if expires_at <= now:
            _SEARCH_CACHE.pop(key, None)
            return None
        return _copy_results(results)


def _store_results(key: tuple[str, int], results: list[dict]) -> None:
    now = time.monotonic()
    with _SEARCH_CACHE_LOCK:
        expired = [
            cache_key
            for cache_key, (expires_at, _items) in _SEARCH_CACHE.items()
            if expires_at <= now
        ]
        for cache_key in expired:
            _SEARCH_CACHE.pop(cache_key, None)
        if len(_SEARCH_CACHE) >= SEARCH_CACHE_MAX_ENTRIES:
            oldest_key = min(
                _SEARCH_CACHE,
                key=lambda cache_key: _SEARCH_CACHE[cache_key][0],
            )
            _SEARCH_CACHE.pop(oldest_key, None)
        _SEARCH_CACHE[key] = (
            now + SEARCH_CACHE_TTL_SECONDS,
            _copy_results(results),
        )


def _is_old_deleted_search_row(row: dict) -> bool:
    """TSETMC search marks deleted instruments with lastDate=0.

    cComVal is not a reliable deletion flag: it describes the market/board
    classification and can be 5 or 7 for instruments whose website page
    shows the deleted-instrument label.
    """
    if "lastDate" not in row:
        # Fail open only when the API schema omits the field altogether.
        return False

    raw_last_date = row.get("lastDate")
    text = str(raw_last_date or "").strip()
    if not text:
        # TSETMC's search data parser treats an empty lastDate as zero too.
        return True

    try:
        return int(text) == 0
    except (TypeError, ValueError):
        return False


def search_symbols(query: str, *, session=None, limit: int = 10) -> list[dict]:
    query = " ".join(str(query or "").split()).strip()
    if not 2 <= len(query) <= 40:
        raise ValueError("عبارت جست‌وجو باید بین ۲ تا ۴۰ نویسه باشد.")
    safe_limit = max(1, min(int(limit), 10))

    # Cache only real network calls. Tests and callers injecting a session
    # retain deterministic, isolated behaviour.
    cache_key = (query.casefold(), safe_limit)
    if session is None:
        cached = _cached_results(cache_key)
        if cached is not None:
            return cached

    client = session if session is not None else requests
    encoded = urllib.parse.quote(query, safe="")
    response = client.get(
        f"{API_ROOT}/Instrument/GetInstrumentSearch/{encoded}",
        timeout=(SEARCH_CONNECT_TIMEOUT_SECONDS, SEARCH_READ_TIMEOUT_SECONDS),
        headers=_REQUEST_HEADERS,
    )
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict):
        raise RuntimeError("پاسخ جست‌وجوی نماد از TSETMC معتبر نیست.")

    rows = payload.get("instrumentSearch", [])
    results = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        if _is_old_deleted_search_row(row):
            continue

        ins_code = str(row.get("insCode") or "").strip()
        symbol = str(row.get("lVal18AFC") or "").strip()
        if not ins_code or not symbol or len(ins_code) > 48:
            continue

        results.append({
            "ins_code": ins_code,
            "symbol": symbol[:64],
            "name": str(row.get("lVal30") or "")[:256],
            "flow": str(row.get("flowTitle") or "")[:128],
        })
        if len(results) >= safe_limit:
            break

    if session is None:
        _store_results(cache_key, results)
    return results
