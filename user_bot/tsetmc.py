"""TSETMC instrument search isolated for the user bot."""
from __future__ import annotations

import urllib.parse

import requests

API_ROOT = "https://cdn.tsetmc.com/api"


def search_symbols(query: str, *, session=None, limit: int = 10) -> list[dict]:
    query = " ".join(str(query or "").split()).strip()
    if not 2 <= len(query) <= 40:
        raise ValueError("عبارت جست‌وجو باید بین ۲ تا ۴۰ نویسه باشد.")
    client = session or requests
    encoded = urllib.parse.quote(query, safe="")
    response = client.get(
        f"{API_ROOT}/Instrument/GetInstrumentSearch/{encoded}",
        timeout=20,
        headers={
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/126 Safari/537.36",
            "Accept": "application/json,text/plain,*/*",
            "Referer": "https://tsetmc.ir/",
            "Origin": "https://tsetmc.ir",
        },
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
        if len(results) >= max(1, min(int(limit), 10)):
            break
    return results
