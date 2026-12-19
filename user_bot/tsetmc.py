"""TSETMC instrument search isolated for the user bot."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import threading
import time
import urllib.parse

import requests

API_ROOT = "https://cdn.tsetmc.com/api"
SEARCH_CONNECT_TIMEOUT_SECONDS = 3
SEARCH_READ_TIMEOUT_SECONDS = 5
STATUS_CONNECT_TIMEOUT_SECONDS = 2
STATUS_READ_TIMEOUT_SECONDS = 3
SEARCH_CACHE_TTL_SECONDS = 90
SEARCH_CACHE_MAX_ENTRIES = 256
IDENTITY_CACHE_TTL_SECONDS = 6 * 60 * 60
IDENTITY_CACHE_MAX_ENTRIES = 4096
OLD_DELETED_COMPANY_CODE = "4"
# Explicitly verified on TSETMC pages as "نماد قدیمی حذف شده".
# Keep this exact-code fallback because TSETMC metadata endpoints can be empty for retired instruments.
KNOWN_OLD_DELETED_INSCODES = frozenset({
    "22276798221643766",  # تفارس - تامین سرمایه خلیج فارس (old listing)
    "50022794283500020",  # تفارس-پذیره (old listing)
})

_SEARCH_CACHE: dict[tuple[str, int], tuple[float, list[dict]]] = {}
_SEARCH_CACHE_LOCK = threading.Lock()
# Maps TSETMC insCode to whether cComVal is the old/deleted category.
_IDENTITY_CACHE: dict[str, tuple[float, bool]] = {}
_IDENTITY_CACHE_LOCK = threading.Lock()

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


def _cached_old_deleted_state(ins_code: str) -> bool | None:
    now = time.monotonic()
    with _IDENTITY_CACHE_LOCK:
        cached = _IDENTITY_CACHE.get(ins_code)
        if cached is None:
            return None
        expires_at, is_old_deleted = cached
        if expires_at <= now:
            _IDENTITY_CACHE.pop(ins_code, None)
            return None
        return is_old_deleted


def _store_old_deleted_state(ins_code: str, is_old_deleted: bool) -> None:
    now = time.monotonic()
    with _IDENTITY_CACHE_LOCK:
        expired = [
            code
            for code, (expires_at, _state) in _IDENTITY_CACHE.items()
            if expires_at <= now
        ]
        for code in expired:
            _IDENTITY_CACHE.pop(code, None)
        if len(_IDENTITY_CACHE) >= IDENTITY_CACHE_MAX_ENTRIES:
            oldest_code = min(
                _IDENTITY_CACHE,
                key=lambda code: _IDENTITY_CACHE[code][0],
            )
            _IDENTITY_CACHE.pop(oldest_code, None)
        _IDENTITY_CACHE[ins_code] = (
            now + IDENTITY_CACHE_TTL_SECONDS,
            is_old_deleted,
        )


def _extract_company_code(payload: object) -> str | None:
    """Read cComVal from the documented TSETMC response envelopes."""
    if not isinstance(payload, dict):
        return None

    for envelope in ("instrumentInfo", "instrumentIdentity"):
        value = payload.get(envelope)
        if not isinstance(value, dict):
            continue
        nodes = [value]
        nested_instrument = value.get("instrument")
        if isinstance(nested_instrument, dict):
            nodes.append(nested_instrument)
        for node in nodes:
            company_code = node.get("cComVal")
            if company_code is not None and str(company_code).strip():
                return str(company_code).strip()
    return None


def _is_old_deleted_instrument(
    ins_code: str,
    *,
    client,
    search_company_code: object = None,
) -> bool | None:
    """Return True only for TSETMC old/deleted listings; None means status unknown."""
    if ins_code in KNOWN_OLD_DELETED_INSCODES:
        return True

    if search_company_code is not None and str(search_company_code).strip():
        is_old_deleted = str(search_company_code).strip() == OLD_DELETED_COMPANY_CODE
        _store_old_deleted_state(ins_code, is_old_deleted)
        return is_old_deleted

    cached = _cached_old_deleted_state(ins_code)
    if cached is not None:
        return cached

    # GetInstrumentInfo is the full instrument record and is the preferred
    # source for cComVal. GetInstrumentIdentity is a fallback: TSETMC may
    # return an incomplete/empty identity object for legacy instruments.
    endpoints = (
        "GetInstrumentInfo",
        "GetInstrumentIdentity",
    )
    for endpoint in endpoints:
        try:
            response = client.get(
                f"{API_ROOT}/Instrument/{endpoint}/{ins_code}",
                timeout=(STATUS_CONNECT_TIMEOUT_SECONDS, STATUS_READ_TIMEOUT_SECONDS),
                headers=_REQUEST_HEADERS,
            )
            response.raise_for_status()
            company_code = _extract_company_code(response.json())
            if company_code is None:
                continue

            is_old_deleted = company_code == OLD_DELETED_COMPANY_CODE
            _store_old_deleted_state(ins_code, is_old_deleted)
            return is_old_deleted
        except Exception:
            # Try the other documented source before falling back to unknown.
            continue

    # Do not hide a symbol on a transport/API error. Only cComVal=4 is enough
    # evidence to exclude it from search results.
    return None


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

    client = session or requests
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
    candidates = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        ins_code = str(row.get("insCode") or "").strip()
        symbol = str(row.get("lVal18AFC") or "").strip()
        if not ins_code or not symbol or len(ins_code) > 48:
            continue
        candidates.append({
            "ins_code": ins_code,
            "symbol": symbol[:64],
            "name": str(row.get("lVal30") or "")[:256],
            "flow": str(row.get("flowTitle") or "")[:128],
            "_search_company_code": row.get("cComVal"),
        })
        if len(candidates) >= safe_limit:
            break

    if session is None and len(candidates) > 1:
        # Parallel bounded lookups keep added latency controlled. Status is
        # cached by insCode, so the same instrument is not re-queried for 6h.
        with ThreadPoolExecutor(max_workers=min(5, len(candidates))) as executor:
            states = list(executor.map(
                lambda item: _is_old_deleted_instrument(
                    item["ins_code"],
                    client=client,
                    search_company_code=item["_search_company_code"],
                ),
                candidates,
            ))
    else:
        states = [
            _is_old_deleted_instrument(
                item["ins_code"],
                client=client,
                search_company_code=item["_search_company_code"],
            )
            for item in candidates
        ]

    results = []
    for item, is_old_deleted in zip(candidates, states):
        if is_old_deleted is True:
            continue
        # Keep the private lookup field out of the Telegram/database payload.
        results.append({key: value for key, value in item.items() if not key.startswith("_")})

    if session is None:
        _store_results(cache_key, results)
    return results
