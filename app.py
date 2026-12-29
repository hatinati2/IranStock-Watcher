#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""IranStock Watcher - Persian web panel for Ubuntu Server."""

from __future__ import annotations

import asyncio
import atexit
import hashlib
import hmac
import io
import json
import os
import re
import shutil
import socket
import shlex
import sqlite3
import subprocess
import tempfile
import threading
import time
import urllib.parse
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import date, datetime
from functools import wraps
from pathlib import Path

import jdatetime
import requests
from flask import Flask, Blueprint, abort, flash, jsonify, redirect, render_template, request, send_file, session, url_for
from user_bot.backup import (
    UserBotBackupError,
    export_user_bot_backup,
    restore_user_bot_backup,
)
from user_bot.database import (
    UserBotDatabase,
    tsetmc_message_fingerprint,
    _normalized_tsetmc_content,
    _tsetmc_symbol_values,
    _tsetmc_symbols_compatible,
)
from user_bot.configuration import (
    UserBotConfigurationError,
    public_user_bot_configuration,
    read_user_bot_configuration,
    save_user_bot_configuration,
)
from user_bot.telegram_api import TelegramAPIError, TelegramBotAPI
from user_bot.proxy import (
    TelegramProxyError, TelegramProxyManager, TelegramProxyPoolManager,
    parse_telegram_proxy, parse_telegram_proxy_pool, telegram_proxy_pool_summary,
)
from user_bot.api_providers import (
    BRsAPI_CODAL_URL,
    BRsAPI_OBSERVER_URL,
    BRsAPI_MIN_REQUEST_GAP_SECONDS,
    BRsAPI_REQUEST_GATE_PATH,
    brsapi_request_slot,
    fetch_brsapi_observer_messages,
    ApiProviderConfigurationError,
    read_api_provider_settings,
    save_api_provider_settings,
    public_api_provider_settings,
)
from user_bot.market_data import codal_published_epoch, tsetmc_published_epoch
from full_backup import (
    MAX_BACKUP_BYTES,
    FullBackupError,
    create_full_backup,
    restore_full_backup,
)
from werkzeug.security import check_password_hash

ROOT = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("DATA_DIR", "/opt/iranstock-watcher/data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = Path(os.environ.get("DB_PATH", str(DATA_DIR / "iranstock.db")))
USER_BOT_DB_PATH = Path(os.environ.get("USER_BOT_DB_PATH", str(DATA_DIR / "user-bot.sqlite3")))
USER_BOT_CONFIG_PATH = DATA_DIR / "user-bot.env"
FULL_BACKUP_RESTORE_DIR = DATA_DIR / "full-backup-restore"
FULL_BACKUP_TELEGRAM_CONFIG_PATH = DATA_DIR / "full-backup-telegram.json"
ALERT_TELEGRAM_CONFIG_PATH = DATA_DIR / "alerts-telegram.json"
ALERT_TELEGRAM_COOLDOWN_SECONDS = 900
ALERT_TELEGRAM_MAX_RETRY_SECONDS = 1800
FULL_BACKUP_TELEGRAM_MAX_BYTES = 50 * 1024 * 1024
FULL_BACKUP_TELEGRAM_MIN_INTERVAL_MINUTES = 15
FULL_BACKUP_TELEGRAM_MAX_INTERVAL_MINUTES = 10080
USER_BOT_SERVICE_NAME = "iranstock-userbot.service"
USER_BOT_ENABLE_HELPER_SERVICE_NAME = "iranstock-userbot-enable.service"
USER_BOT_DISABLE_HELPER_SERVICE_NAME = "iranstock-userbot-disable.service"
SYSTEMCTL_BIN = shutil.which("systemctl") or "/usr/bin/systemctl"
PANEL_PATH = "/" + re.sub(r"[^A-Za-z0-9_-]", "", os.environ.get("PANEL_PATH", "iran-stock"))
PORT = int(os.environ.get("APP_PORT", "8085"))
SESSION_SECRET = os.environ.get("SESSION_SECRET", "change-this-secret-before-use")
ADMIN_USER = os.environ.get("ADMIN_USER", "admin")
ADMIN_PASSWORD_HASH = os.environ.get("ADMIN_PASSWORD_HASH", "")
API_ROOT = "https://cdn.tsetmc.com/api"
CODAL_URL = "https://search.codal.ir/api/search/v2/q"
PERSIAN_DIGITS = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")
ARABIC_FIX = str.maketrans({"ي": "ی", "ى": "ی", "ك": "ک", "‌": "", "‍": ""})

JALALI_MONTHS = (
    "فروردین", "اردیبهشت", "خرداد", "تیر", "مرداد", "شهریور",
    "مهر", "آبان", "آذر", "دی", "بهمن", "اسفند",
)
JALALI_WEEKDAYS = ("شنبه", "یکشنبه", "دوشنبه", "سه‌شنبه", "چهارشنبه", "پنجشنبه", "جمعه")

DEFAULTS = {
    "start_date": jdatetime.date.today().strftime("%Y/%m/%d"),
    "poll_interval": "45",
    "codal_interval": "120",
    "codal_enabled": "1",
    "send_history": "1",
    "include_keywords": "",
    "exclude_keywords": "",
    "telegram_token": "",
    "telegram_chat_id": "",
    "telegram_channel_id": "",  # Legacy shared channel setting; kept for migration.
    "telegram_tsetmc_channel_id": "",
    "telegram_codal_channel_id": "",
    "telegram_proxy": "",
    "telegram_proxy_pool": "",
    "telegram_api_id": "",
    "telegram_api_hash": "",
}

app = Flask(__name__, template_folder=str(ROOT / "templates"), static_folder=str(ROOT / "static"), static_url_path=PANEL_PATH + "/static")
app.secret_key = SESSION_SECRET
app.config.update(
    MAX_CONTENT_LENGTH=MAX_BACKUP_BYTES + 64 * 1024,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Strict",
    SESSION_COOKIE_SECURE=False,
    PERMANENT_SESSION_LIFETIME=60 * 60 * 12,
)
bp = Blueprint("panel", __name__)
worker_lock = threading.Lock()
codal_request_lock = threading.Lock()
codal_last_request = 0.0
codal_cooldown_until = 0.0
dispatch_lock = threading.Lock()
singbox_lock = threading.RLock()
singbox_process = None
singbox_port = None
singbox_fingerprint = ""
xray_lock = threading.RLock()
xray_process = None
xray_port = None
xray_fingerprint = ""
telegram_proxy_pool_lock = threading.RLock()
panel_telegram_proxy_pool = None
panel_telegram_proxy_pool_raw = None
worker_instance = None


@contextmanager
def db_connect():
    """Open one SQLite connection and always close it after the operation.

    sqlite3.Connection's built-in context manager commits/rolls back but does
    not close the file descriptor. This wrapper provides both transaction
    handling and deterministic connection cleanup.
    """
    con = sqlite3.connect(DB_PATH, timeout=30)
    try:
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA foreign_keys=ON")
        con.execute("PRAGMA journal_mode=WAL")
        yield con
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def init_db():
    with db_connect() as con:
        con.executescript("""
        CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS watchlist (
            ins_code TEXT PRIMARY KEY, symbol TEXT NOT NULL, name TEXT DEFAULT '', flow TEXT DEFAULT '',
            added_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT NOT NULL, external_id TEXT NOT NULL,
            symbol TEXT NOT NULL, title TEXT NOT NULL, body TEXT DEFAULT '', published_at TEXT DEFAULT '',
            url TEXT DEFAULT '', created_at TEXT NOT NULL, UNIQUE(source, external_id)
        );
        CREATE TABLE IF NOT EXISTS deliveries (
            id INTEGER PRIMARY KEY AUTOINCREMENT, message_id INTEGER NOT NULL,
            destination TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
            attempts INTEGER NOT NULL DEFAULT 0, next_attempt REAL NOT NULL DEFAULT 0,
            last_error TEXT DEFAULT '', sent_at TEXT DEFAULT '',
            UNIQUE(message_id, destination),
            FOREIGN KEY(message_id) REFERENCES messages(id) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS idx_messages_created ON messages(id DESC);
        CREATE INDEX IF NOT EXISTS idx_messages_tsetmc_published
            ON messages(source, published_at);
        CREATE INDEX IF NOT EXISTS idx_deliveries_pending ON deliveries(status, next_attempt);
        CREATE TABLE IF NOT EXISTS alert_outbox (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL,
            event_key TEXT NOT NULL,
            severity TEXT NOT NULL,
            title TEXT NOT NULL,
            detail TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'pending',
            attempts INTEGER NOT NULL DEFAULT 0,
            next_attempt REAL NOT NULL DEFAULT 0,
            sent_at TEXT DEFAULT '',
            last_error TEXT DEFAULT ''
        );
        CREATE INDEX IF NOT EXISTS idx_alert_outbox_pending
            ON alert_outbox(status, next_attempt, id);
        """)
        for key, value in DEFAULTS.items():
            con.execute("INSERT OR IGNORE INTO settings(key,value) VALUES(?,?)", (key, value))


def get_settings():
    result = dict(DEFAULTS)
    with db_connect() as con:
        result.update({r["key"]: r["value"] for r in con.execute("SELECT key,value FROM settings")})
    return result


def save_settings(values: dict):
    with db_connect() as con:
        for key, value in values.items():
            if key in DEFAULTS:
                con.execute(
                    "INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (key, str(value)),
                )


def state_get(key: str, default=None):
    with db_connect() as con:
        row = con.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
    if not row:
        return default
    try:
        return json.loads(row["value"])
    except Exception:
        return row["value"]


def state_set(key: str, value):
    with db_connect() as con:
        con.execute(
            "INSERT INTO state(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, json.dumps(value, ensure_ascii=False)),
        )


def get_watchlist():
    with db_connect() as con:
        return [dict(r) for r in con.execute("SELECT * FROM watchlist ORDER BY symbol COLLATE NOCASE")]


def clean(value):
    return str(value or "").replace("\u200c", "‌").strip()


def normalize_symbol(value):
    return re.sub(r"\s+", "", clean(value).translate(ARABIC_FIX)).lower()


def parse_jalali(value: str) -> date:
    digits = str(value or "").translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "0123456789" * 2))
    match = re.fullmatch(r"\s*(\d{4})/(\d{1,2})/(\d{1,2})\s*", digits)
    if not match:
        raise ValueError("تاریخ باید شمسی و به شکل ۱۴۰۵/۰۹/۲۵ انتخاب شود.")
    jy, jm, jd = (int(match.group(i)) for i in (1, 2, 3))
    return jdatetime.date(jy, jm, jd).togregorian()


def jalali_calendar_data(year: int, month: int) -> dict:
    """Return a Saturday-first calendar grid for one Jalali month."""
    if not 1200 <= year <= 1600 or not 1 <= month <= 12:
        raise ValueError("سال یا ماه شمسی نامعتبر است.")
    first_day = jdatetime.date(year, month, 1)
    if month == 12:
        next_month = jdatetime.date(year + 1, 1, 1)
    else:
        next_month = jdatetime.date(year, month + 1, 1)
    days_in_month = (next_month.togregorian() - first_day.togregorian()).days
    # Python weekday: Monday=0; Jalali week begins on Saturday=0.
    leading_empty = (first_day.togregorian().weekday() + 2) % 7
    cells = [None] * leading_empty + list(range(1, days_in_month + 1))
    while len(cells) % 7:
        cells.append(None)
    today = jdatetime.date.today()
    return {
        "year": year,
        "month": month,
        "month_title": f"{JALALI_MONTHS[month - 1]} {str(year).translate(PERSIAN_DIGITS)}",
        "month_name": JALALI_MONTHS[month - 1],
        "days_in_month": days_in_month,
        "cells": cells,
        "today_day": today.day if today.year == year and today.month == month else 0,
    }


def jalali_text(gregorian: date) -> str:
    return jdatetime.date.fromgregorian(date=gregorian).strftime("%Y/%m/%d").translate(PERSIAN_DIGITS)


def jalali_today_ascii() -> str:
    return jdatetime.date.today().strftime("%Y/%m/%d")


def digits_ascii(value):
    return str(value or "").translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "0123456789" * 2))


def parse_tsetmc_date(message):
    raw = message.get("dEven") or message.get("date") or ""
    text = re.sub(r"\D", "", digits_ascii(raw))
    if len(text) < 8:
        return None
    year, month, day = int(text[:4]), int(text[4:6]), int(text[6:8])
    try:
        if 1200 <= year <= 1600:
            return jdatetime.date(year, month, day).togregorian()
        if 1700 <= year <= 2500:
            return date(year, month, day)
    except ValueError:
        return None
    return None


def format_tsetmc_time(message):
    day = parse_tsetmc_date(message)
    day_text = jalali_text(day) if day else "نامشخص"
    clock = re.sub(r"\D", "", str(message.get("hEven") or message.get("time") or ""))[-6:].zfill(6)
    if clock.strip("0"):
        clock = f"{clock[:2]}:{clock[2:4]}:{clock[4:6]}"
        return f"{day_text} {clock.translate(PERSIAN_DIGITS)}"
    return day_text


def codal_field(obj, *names, default=""):
    if not isinstance(obj, dict):
        return default
    for name in names:
        if name in obj and obj[name] not in (None, ""):
            return obj[name]
    wanted = {n.casefold() for n in names}
    for key, value in obj.items():
        if str(key).casefold() in wanted and value not in (None, ""):
            return value
    return default


def codal_date(report):
    raw = digits_ascii(codal_field(report, "PublishDateTime", "SentDateTime", "publishDateTime_Gregorian", "sentDateTime_Gregorian", "published", "sent"))
    m = re.search(r"(\d{4})[/.-](\d{1,2})[/.-](\d{1,2})", raw)
    if not m:
        compact = re.sub(r"\D", "", raw)
        m = re.match(r"(\d{4})(\d{2})(\d{2})", compact) if len(compact) >= 8 else None
    if not m:
        return None
    y, mo, d = map(int, m.groups())
    try:
        if 1200 <= y <= 1600:
            return jdatetime.date(y, mo, d).togregorian()
        if 1700 <= y <= 2500:
            return date(y, mo, d)
    except ValueError:
        return None
    return None


def codal_datetime_text(report):
    raw = digits_ascii(codal_field(report, "PublishDateTime", "SentDateTime", "publishDateTime_Gregorian", "sentDateTime_Gregorian", "published", "sent"))
    m = re.search(r"(\d{4})[/.-](\d{1,2})[/.-](\d{1,2})(?:[ T]+(\d{1,2}):(\d{1,2})(?::(\d{1,2}))?)?", raw)
    if not m:
        d = codal_date(report)
        return jalali_text(d) if d else clean(raw).translate(PERSIAN_DIGITS)
    y, mo, day = map(int, m.group(1, 2, 3))
    try:
        if 1200 <= y <= 1600:
            jdate = jdatetime.date(y, mo, day)
        else:
            jdate = jdatetime.date.fromgregorian(date=date(y, mo, day))
        result = jdate.strftime("%Y/%m/%d")
    except ValueError:
        return clean(raw).translate(PERSIAN_DIGITS)
    if m.group(4) and m.group(5):
        result += f" {int(m.group(4)):02d}:{int(m.group(5)):02d}:{int(m.group(6) or 0):02d}"
    return result.translate(PERSIAN_DIGITS)


def codal_xml(raw: bytes):
    root = ET.fromstring(raw)
    out = {"Letters": [], "Total": "0"}
    for node in root.iter():
        tag = node.tag.rsplit("}", 1)[-1]
        if tag == "Total":
            out["Total"] = node.text or "0"
        if tag == "CodalLetterHeaderDto":
            item = {}
            for child in list(node):
                name = child.tag.rsplit("}", 1)[-1]
                if not list(child):
                    item[name] = child.text or ""
            if item:
                out["Letters"].append(item)
    return out


def codal_search(symbol: str, page: int, from_date: str, to_date: str):
    global codal_last_request, codal_cooldown_until
    params = {
        "Audited": "true", "AuditorRef": -1, "Category": -1, "Childs": "false",
        "CompanyState": -1, "CompanyType": -1, "Consolidatable": "true",
        "IsNotAudited": "false", "Length": -1, "LetterType": -1, "Mains": "true",
        "NotAudited": "true", "NotConsolidatable": "true", "PageNumber": max(1, page),
        "Publisher": "false", "ReportingType": -1, "TracingNo": -1, "search": "true",
        "Symbol": symbol, "FromDate": from_date, "ToDate": to_date,
    }
    with codal_request_lock:
        now = time.monotonic()
        if codal_cooldown_until > now:
            raise RuntimeError(f"کدال به‌طور موقت محدودیت داده است؛ {int(codal_cooldown_until-now)} ثانیه مکث.")
        delay = 2.5 - (now - codal_last_request)
        if delay > 0:
            time.sleep(delay)
        codal_last_request = time.monotonic()
        response = requests.get(
            CODAL_URL, params=params, timeout=25,
            headers={
                "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/126 Safari/537.36",
                "Accept": "application/json, text/plain, */*",
                "Accept-Language": "fa-IR,fa;q=0.9,en;q=0.8",
                "Referer": "https://www.codal.ir/", "Origin": "https://www.codal.ir",
            },
        )
        if response.status_code == 429:
            retry = int(response.headers.get("Retry-After", "1800") or 1800)
            codal_cooldown_until = time.monotonic() + max(60, retry)
            raise RuntimeError(f"کدال HTTP 429؛ تا {max(60,retry)} ثانیه درخواست تازه متوقف شد.")
        response.raise_for_status()
        raw = response.content
    try:
        result = response.json()
    except Exception:
        result = codal_xml(raw)
    if not isinstance(result, dict) or not isinstance(result.get("Letters"), list):
        result = codal_xml(raw)
    return result


def codal_pages(result):
    try:
        total = int(digits_ascii(result.get("Total", 0)).replace(",", ""))
        return (total + 19) // 20 if total else 0
    except Exception:
        return None


def api_json(url):
    response = requests.get(url, timeout=20, headers={
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/126 Safari/537.36",
        "Accept": "application/json,text/plain,*/*", "Referer": "https://tsetmc.ir/",
        "Origin": "https://tsetmc.ir",
    })
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict):
        raise RuntimeError("پاسخ TSETMC قابل شناسایی نیست.")
    return payload


def search_symbols(query):
    encoded = urllib.parse.quote(query, safe="")
    payload = api_json(f"{API_ROOT}/Instrument/GetInstrumentSearch/{encoded}")
    rows = payload.get("instrumentSearch", [])
    results = []
    for row in rows if isinstance(rows, list) else []:
        code = str(row.get("insCode") or "")
        symbol = clean(row.get("lVal18AFC"))
        if code and symbol:
            results.append({
                "ins_code": code, "symbol": symbol, "name": clean(row.get("lVal30")),
                "flow": clean(row.get("flowTitle")),
            })
    return results[:30]


def destinations(settings, source=None):
    """Return Telegram targets, optionally restricted to one message source.

    Personal chat receives both sources. Dedicated channels receive only their
    own source. The old shared channel remains a fallback until either dedicated
    channel has been configured, preserving existing installations.
    """
    output = []
    personal = str(settings.get("telegram_chat_id", "") or "").strip()
    if personal:
        output.append(personal)

    tsetmc_channel = str(settings.get("telegram_tsetmc_channel_id", "") or "").strip()
    codal_channel = str(settings.get("telegram_codal_channel_id", "") or "").strip()
    has_dedicated_channels = bool(tsetmc_channel or codal_channel)
    legacy_channel = str(settings.get("telegram_channel_id", "") or "").strip()

    if source == "tsetmc":
        channels = [tsetmc_channel or (legacy_channel if not has_dedicated_channels else "")]
    elif source == "codal":
        channels = [codal_channel or (legacy_channel if not has_dedicated_channels else "")]
    else:
        channels = [tsetmc_channel, codal_channel] if has_dedicated_channels else [legacy_channel]

    for channel in channels:
        if channel and channel not in output:
            output.append(channel)
    return output


def record_message(source, external_id, symbol, title, body, published, link, settings):
    now = datetime.now().isoformat(timespec="seconds")
    targets = destinations(settings, source) if settings.get("telegram_token", "").strip() else []
    with db_connect() as con:
        row = con.execute(
            "SELECT id,symbol FROM messages WHERE source=? AND external_id=?",
            (source, str(external_id)),
        ).fetchone()

        if source == "tsetmc" and row is None and published:
            # Reuse pre-fingerprint panel rows. Match the exact displayed
            # publication second, normalized content, and compatible tickers.
            # The subset rule covers old per-symbol rows rediscovered globally.
            candidates = con.execute(
                """SELECT id,symbol,title,body FROM messages
                   WHERE source='tsetmc' AND published_at=? ORDER BY id DESC""",
                (str(published),),
            ).fetchall()
            normalized_title = _normalized_tsetmc_content(title)
            normalized_body = _normalized_tsetmc_content(body)
            for candidate in candidates:
                if (
                    _normalized_tsetmc_content(candidate["title"]) == normalized_title
                    and _normalized_tsetmc_content(candidate["body"]) == normalized_body
                    and _tsetmc_symbols_compatible(candidate["symbol"], symbol)
                ):
                    row = candidate
                    merged_symbols = _tsetmc_symbol_values(candidate["symbol"]) + _tsetmc_symbol_values(symbol)
                    merged_text = "، ".join(_tsetmc_symbol_values(merged_symbols))
                    con.execute(
                        "UPDATE messages SET symbol=? WHERE id=?",
                        (merged_text, int(candidate["id"])),
                    )
                    break

        if row is None:
            con.execute(
                """INSERT OR IGNORE INTO messages(source,external_id,symbol,title,body,published_at,url,created_at)
                   VALUES(?,?,?,?,?,?,?,?)""",
                (source, str(external_id), symbol, title, body, published, link, now),
            )
            row = con.execute(
                "SELECT id FROM messages WHERE source=? AND external_id=?",
                (source, str(external_id)),
            ).fetchone()
        message_id = row["id"]
        for target in targets:
            con.execute(
                "INSERT OR IGNORE INTO deliveries(message_id,destination,status) VALUES(?,?,'pending')",
                (message_id, target),
            )
    return message_id


def get_message_rows(limit=250):
    with db_connect() as con:
        rows = con.execute("""
            SELECT m.*,
            (SELECT COUNT(*) FROM deliveries d WHERE d.message_id=m.id) AS delivery_count,
            (SELECT COUNT(*) FROM deliveries d WHERE d.message_id=m.id AND d.status='sent') AS sent_count,
            (SELECT COUNT(*) FROM deliveries d WHERE d.message_id=m.id AND d.status='pending') AS pending_count,
            (SELECT COUNT(*) FROM deliveries d WHERE d.message_id=m.id AND d.status='failed') AS failed_count
            FROM messages m ORDER BY m.id DESC LIMIT ?
        """, (limit,)).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        if not item["delivery_count"]:
            item["delivery_status"] = "ذخیره شد"
        elif item["sent_count"] == item["delivery_count"]:
            item["delivery_status"] = "ارسال شد"
        elif item["failed_count"]:
            item["delivery_status"] = "نیازمند تلاش مجدد"
        else:
            item["delivery_status"] = "در صف ارسال"
        result.append(item)
    return result


def add_delivery_log(message, delivery, status, error=""):
    with db_connect() as con:
        con.execute(
            "UPDATE deliveries SET status=?, attempts=attempts+1, next_attempt=?, last_error=?, sent_at=? WHERE id=?",
            (status, time.time() + (delivery or 0), error[:1000], datetime.now().isoformat(timespec="seconds") if status == "sent" else "", message),
        )


def telegram_proxy_pool_text(settings):
    """Return a normalized pool, falling back to the legacy single URI."""
    raw = settings.get("telegram_proxy_pool")
    if raw is None or not str(raw).strip():
        raw = settings.get("telegram_proxy", "")
    value = str(raw or "").strip()
    try:
        return "\n".join(parse_telegram_proxy_pool(value))
    except Exception:
        # Keep invalid input visible to the admin so the save/test action can
        # report the precise validation error instead of silently discarding it.
        return value


def telegram_proxy(settings):
    """Backward-compatible view of the first configured Telegram route."""
    entries = parse_telegram_proxy_pool(telegram_proxy_pool_text(settings))
    return parse_telegram_proxy(entries[0])


def get_panel_telegram_proxy_pool(raw: str | None = None):
    """Return the panel process's shared pool, replacing it only on config change."""
    global panel_telegram_proxy_pool, panel_telegram_proxy_pool_raw
    if raw is None:
        raw = telegram_proxy_pool_text(get_settings())
    raw = str(raw or "").strip()
    with telegram_proxy_pool_lock:
        if panel_telegram_proxy_pool is not None and panel_telegram_proxy_pool_raw == raw:
            return panel_telegram_proxy_pool
        if panel_telegram_proxy_pool is not None:
            panel_telegram_proxy_pool.close()
            panel_telegram_proxy_pool = None
        pool = TelegramProxyPoolManager(raw, data_dir=DATA_DIR)
        pool.start()
        panel_telegram_proxy_pool = pool
        panel_telegram_proxy_pool_raw = raw
        return pool


def close_panel_telegram_proxy_pool():
    global panel_telegram_proxy_pool, panel_telegram_proxy_pool_raw
    with telegram_proxy_pool_lock:
        if panel_telegram_proxy_pool is not None:
            panel_telegram_proxy_pool.close()
        panel_telegram_proxy_pool = None
        panel_telegram_proxy_pool_raw = None


atexit.register(close_panel_telegram_proxy_pool)


def start_singbox(outbound):
    global singbox_process, singbox_port, singbox_fingerprint
    exe = os.environ.get("SING_BOX_PATH") or shutil.which("sing-box")
    if not exe:
        raise RuntimeError("sing-box نصب نیست؛ install_singbox.sh را اجرا کن.")
    config_probe = {"outbounds": [outbound]}
    fingerprint = hashlib.sha256(json.dumps(config_probe, sort_keys=True).encode()).hexdigest()
    with singbox_lock:
        if singbox_process and singbox_process.poll() is None and singbox_fingerprint == fingerprint and singbox_port:
            return f"socks5h://127.0.0.1:{singbox_port}"
        if singbox_process and singbox_process.poll() is None:
            singbox_process.terminate()
            try:
                singbox_process.wait(timeout=3)
            except Exception:
                singbox_process.kill()
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            local_port = sock.getsockname()[1]
        config = {
            "log": {"level": "warn", "timestamp": True},
            "inbounds": [{"type": "socks", "tag": "local-in", "listen": "127.0.0.1", "listen_port": local_port}],
            "outbounds": [outbound, {"type": "direct", "tag": "direct"}],
            "route": {"final": "proxy-out"},
        }
        cfg_path = DATA_DIR / "singbox-runtime.json"
        log_path = DATA_DIR / "singbox.log"
        cfg_path.write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8")
        os.chmod(cfg_path, 0o600)
        check = subprocess.run([exe, "check", "-c", str(cfg_path)], capture_output=True, text=True, timeout=20)
        if check.returncode:
            raise RuntimeError("sing-box کانفیگ را نپذیرفت: " + (check.stderr or check.stdout)[-1200:])
        with open(log_path, "a", encoding="utf-8") as log:
            singbox_process = subprocess.Popen(
                [exe, "run", "-c", str(cfg_path)],
                stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
            )
        singbox_port = local_port
        singbox_fingerprint = fingerprint
        deadline = time.time() + 10
        while time.time() < deadline:
            if singbox_process.poll() is not None:
                raise RuntimeError("sing-box اجرا نشد؛ فایل singbox.log را بررسی کن.")
            try:
                with socket.create_connection(("127.0.0.1", local_port), timeout=.2):
                    return f"socks5h://127.0.0.1:{local_port}"
            except OSError:
                time.sleep(.2)
        raise RuntimeError("پراکسی محلی sing-box در زمان مجاز آماده نشد.")


def start_xray(outbound):
    """Run Xray-core locally as a SOCKS5 bridge for transports sing-box cannot handle."""
    global xray_process, xray_port, xray_fingerprint
    exe = os.environ.get("XRAY_PATH") or shutil.which("xray")
    if not exe:
        raise RuntimeError("برای VLESS XHTTP باید Xray-core نصب باشد؛ دستور نصب: bash /opt/iranstock-watcher/app/install_xray.sh")

    fingerprint = hashlib.sha256(json.dumps(outbound, sort_keys=True).encode()).hexdigest()
    with xray_lock:
        if xray_process and xray_process.poll() is None and xray_fingerprint == fingerprint and xray_port:
            return f"socks5h://127.0.0.1:{xray_port}"
        if xray_process and xray_process.poll() is None:
            xray_process.terminate()
            try:
                xray_process.wait(timeout=3)
            except Exception:
                xray_process.kill()
                xray_process.wait(timeout=2)

        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            local_port = sock.getsockname()[1]

        config = {
            "log": {"loglevel": "warning"},
            "inbounds": [{
                "listen": "127.0.0.1",
                "port": local_port,
                "protocol": "socks",
                "settings": {"auth": "noauth", "udp": False, "ip": "127.0.0.1"},
            }],
            "outbounds": [outbound, {"tag": "direct", "protocol": "freedom"}],
        }
        cfg_path = DATA_DIR / "xray-runtime.json"
        log_path = DATA_DIR / "xray-runtime.log"
        cfg_path.write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8")
        os.chmod(cfg_path, 0o600)

        check = subprocess.run(
            [exe, "run", "-test", "-config", str(cfg_path)],
            capture_output=True, text=True, timeout=30,
        )
        if check.returncode:
            detail = (check.stderr or check.stdout or "خطای نامشخص")[-1600:]
            raise RuntimeError("Xray کانفیگ VLESS XHTTP را نپذیرفت: " + detail)

        with open(log_path, "a", encoding="utf-8") as log:
            xray_process = subprocess.Popen(
                [exe, "run", "-config", str(cfg_path)],
                stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
            )
        xray_port = local_port
        xray_fingerprint = fingerprint

        deadline = time.time() + 10
        while time.time() < deadline:
            if xray_process.poll() is not None:
                raise RuntimeError("Xray اجرا نشد؛ فایل xray-runtime.log را بررسی کن.")
            try:
                with socket.create_connection(("127.0.0.1", local_port), timeout=.2):
                    return f"socks5h://127.0.0.1:{local_port}"
            except OSError:
                time.sleep(.2)
        raise RuntimeError("پراکسی محلی Xray در زمان مجاز آماده نشد؛ xray-runtime.log را بررسی کن.")


def send_telegram_batch(settings, destination, messages):
    token = settings.get("telegram_token", "").strip()
    if not token:
        raise RuntimeError("توکن ربات وارد نشده است.")
    proxy_entries = parse_telegram_proxy_pool(telegram_proxy_pool_text(settings))
    proxy = parse_telegram_proxy(proxy_entries[0])
    if len(proxy_entries) == 1 and proxy["kind"] == "mtproto":
        api_id = settings.get("telegram_api_id", "").strip()
        api_hash = settings.get("telegram_api_hash", "").strip()
        if not api_id or not api_hash:
            raise RuntimeError("برای MTProxy مستقیم، API ID و API Hash لازم است؛ برای SOCKS/HTTP/VLESS/Hysteria2 لازم نیست.")
        from telethon import TelegramClient, connection
        from telethon.sessions import StringSession
        if proxy["secret"].startswith("ee"):
            try:
                import TelethonFakeTLS
                conn = TelethonFakeTLS.ConnectionTcpMTProxyFakeTLS
                secret = proxy["secret"][2:]
            except Exception as exc:
                raise RuntimeError("پشتیبانی FakeTLS نصب نیست: " + str(exc))
        else:
            conn = connection.ConnectionTcpMTProxyRandomizedIntermediate
            secret = proxy["secret"]
        client = TelegramClient(StringSession(), int(api_id), api_hash,
                                connection=conn, proxy=(proxy["server"], proxy["port"], secret),
                                timeout=25, request_retries=1, connection_retries=1)
        async def run_mtproto():
            await client.start(bot_token=token)
            try:
                target = int(destination) if destination.lstrip("-").isdigit() else destination
                for text in messages:
                    await client.send_message(target, text)
                    await asyncio.sleep(1.1)
            finally:
                await client.disconnect()
        asyncio.run(run_mtproto())
        return

    proxy_pool = get_panel_telegram_proxy_pool(telegram_proxy_pool_text(settings))
    with requests.Session() as client:
        client.trust_env = False
        for text in messages:
            response = proxy_pool.request(
                client,
                f"https://api.telegram.org/bot{token}/sendMessage",
                retry_safe=False,
                data={"chat_id": destination, "text": text},
                timeout=(12, 35),
            )
            try:
                payload = response.json()
            except ValueError as exc:
                raise RuntimeError(f"پاسخ تلگرام JSON معتبر نیست (HTTP {response.status_code}).") from exc
            if not isinstance(payload, dict):
                raise RuntimeError(f"پاسخ تلگرام ساختار مورد انتظار را ندارد (HTTP {response.status_code}).")
            if response.status_code == 429 or payload.get("error_code") == 429:
                retry = (payload.get("parameters") or {}).get("retry_after", 5)
                raise RuntimeError(f"محدودیت تلگرام؛ {retry} ثانیه دیگر تلاش می‌شود.")
            if not response.ok or not payload.get("ok"):
                raise RuntimeError(str(payload.get("description") or f"Telegram HTTP {response.status_code}"))
            time.sleep(1.1)


def enqueue_message(source, external_id, symbol, title, body, published, link, settings):
    return record_message(source, external_id, symbol, title, body, published, link, settings)


def notification_text(row):
    if row["source"] == "codal":
        return (
            "📊 اطلاعیه جدید کدال\n"
            f"نماد: {row['symbol']}\n"
            f"زمان: {row['published_at']}\n"
            f"عنوان: {row['title']}\n"
            f"لینک: {row['url']}"
        )
    return (
        "🔔 پیام جدید ناظر\n"
        f"نماد: {row['symbol']}\n"
        f"زمان: {row['published_at']}\n"
        f"عنوان: {row['title']}\n\n"
        f"{row['body']}"
    )[:3900]


def dispatch_outbox():
    if not dispatch_lock.acquire(blocking=False):
        return
    try:
        settings = get_settings()
        if not settings.get("telegram_token"):
            return
        with db_connect() as con:
            targets = [r["destination"] for r in con.execute(
                "SELECT DISTINCT destination FROM deliveries WHERE status='pending' AND next_attempt<=?", (time.time(),)
            )]
        if not targets:
            return

        def deliver_target(target):
            with db_connect() as con:
                rows = con.execute("""
                    SELECT d.id AS delivery_id, d.attempts, m.*
                    FROM deliveries d JOIN messages m ON m.id=d.message_id
                    WHERE d.destination=? AND d.status='pending' AND d.next_attempt<=?
                    ORDER BY d.id LIMIT 30
                """, (target, time.time())).fetchall()
            delivery_alert_key = "panel.telegram.delivery." + hashlib.sha256(
                str(target).encode("utf-8")
            ).hexdigest()[:12]
            for row in rows:
                text = notification_text(dict(row))
                try:
                    send_telegram_batch(settings, target, [text])
                    with db_connect() as con:
                        con.execute(
                            "UPDATE deliveries SET status='sent', attempts=attempts+1, last_error='', sent_at=? WHERE id=?",
                            (datetime.now().isoformat(timespec="seconds"), row["delivery_id"]),
                        )
                    resolve_alert(delivery_alert_key, "ارسال اعلان‌های تلگرام پنل دوباره موفق شد.")
                except Exception as exc:
                    report_alert(
                        delivery_alert_key,
                        "ارسال اعلان تلگرام پنل ناموفق است.",
                        f"نوع خطا: {type(exc).__name__}\nجزئیات: {sanitize_alert_detail(exc)}",
                    )
                    attempts = int(row["attempts"]) + 1
                    delay = min(900, max(10, 2 ** min(attempts, 9)))
                    retry_match = re.search(r"محدودیت تلگرام؛\s*(\d+)\s*ثانیه", str(exc))
                    if retry_match:
                        delay = max(delay, min(3600, int(retry_match.group(1)) + 2))
                    with db_connect() as con:
                        con.execute(
                            "UPDATE deliveries SET status='pending', attempts=?, next_attempt=?, last_error=? WHERE id=?",
                            (attempts, time.time() + delay, str(exc)[:1000], row["delivery_id"]),
                        )
                    break

        with ThreadPoolExecutor(max_workers=max(1, len(targets))) as pool:
            list(pool.map(deliver_target, targets))
    finally:
        dispatch_lock.release()


def store_tsetmc(item, message, settings):
    published = parse_tsetmc_date(message)
    if not published:
        return
    title = clean(message.get("tseTitle") or message.get("title")) or "پیام جدید ناظر"
    body = clean(
        message.get("tseDesc") or message.get("content") or message.get("desc")
        or message.get("message")
    )
    published_epoch = tsetmc_published_epoch(message)
    external = tsetmc_message_fingerprint(
        published_epoch, [item.get("symbol", "")], title, body
    )
    if not external:
        external = next((str(message[k]) for k in ("tseMsgIdn", "msgId", "id", "idn") if message.get(k) not in (None, "")), "")
    if not external:
        external = hashlib.sha1(json.dumps(message, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    clock = re.sub(r"\D", "", str(message.get("hEven") or message.get("time") or ""))[-6:].zfill(6)
    publish_text = jalali_text(published) + (f" {clock[:2]}:{clock[2:4]}:{clock[4:]}" if clock.strip("0") else "")
    return enqueue_message("tsetmc", external, item["symbol"], title, body, publish_text.translate(PERSIAN_DIGITS), "", settings)


def poll_brsapi_observer(settings, watchlist, api_key):
    """Collect the latest BrsApi observer feed and route each notice by ticker."""
    messages = fetch_brsapi_observer_messages(api_key)
    start = parse_jalali(settings["start_date"])
    include = [x.strip() for x in settings.get("include_keywords", "").split(",") if x.strip()]
    exclude = [x.strip() for x in settings.get("exclude_keywords", "").split(",") if x.strip()]

    symbols_by_key = {}
    symbol_states = {}
    history_enabled = settings.get("send_history") == "1"
    for instrument in watchlist:
        code = str(instrument.get("ins_code") or "").strip()
        symbol = clean(instrument.get("symbol"))
        symbol_key = normalize_symbol(symbol)
        if not code or not symbol_key:
            continue
        symbols_by_key.setdefault(symbol_key, []).append(instrument)
        seen_key = "tsetmc_seen_" + code
        history_key = "tsetmc_history_done_" + code + "_" + start.isoformat()
        stored_seen = list(state_get(seen_key, []) or [])
        symbol_states[code] = {
            "instrument": instrument,
            "seen_key": seen_key,
            "seen": set(str(value) for value in stored_seen),
            "stored_seen": [str(value) for value in stored_seen],
            "first_baseline": state_get(seen_key, None) is None,
            "history_key": history_key,
            "history_done": bool(state_get(history_key, False)),
            "new_seen": [],
        }

    summary = {
        "provider": "brsapi_observer",
        "messages_seen": len(messages),
        "messages_matched": 0,
        "new_messages": 0,
        "symbols": len(symbol_states),
    }
    candidates = []
    observed_ids = set()

    for index, message in enumerate(messages):
        external_id = next(
            (
                str(message[key]).strip()
                for key in ("id", "tseMsgIdn", "msgId", "idn")
                if message.get(key) not in (None, "")
            ),
            "",
        )
        if not external_id:
            external_id = hashlib.sha1(
                json.dumps(message, sort_keys=True, ensure_ascii=False).encode("utf-8")
            ).hexdigest()
        if external_id in observed_ids:
            continue
        observed_ids.add(external_id)

        published = parse_tsetmc_date(message)
        if not published or published < start:
            continue
        title = clean(message.get("title") or message.get("tseTitle")) or "پیام جدید ناظر"
        body = clean(
            message.get("message") or message.get("tseDesc")
            or message.get("content") or message.get("desc")
        )
        combined = title + " " + body
        if include and not any(word in combined for word in include):
            continue
        if exclude and any(word in combined for word in exclude):
            continue

        searchable = normalize_symbol(combined)
        matched_instruments = []
        matched_codes = set()
        for ticker_match in re.finditer(r"\(([^()]*)\)", searchable):
            ticker_key = normalize_symbol(ticker_match.group(1))
            candidate_keys = [ticker_key]
            if ticker_key.endswith("1"):
                candidate_keys.append(ticker_key[:-1])
            for candidate_key in candidate_keys:
                for instrument in symbols_by_key.get(candidate_key, []):
                    code = str(instrument.get("ins_code") or "").strip()
                    if code and code not in matched_codes:
                        matched_codes.add(code)
                        matched_instruments.append(instrument)
        if not matched_instruments:
            continue

        matched_symbols = list(dict.fromkeys(
            clean(item.get("symbol")) for item in matched_instruments
            if clean(item.get("symbol"))
        ))
        should_store = False
        for instrument in matched_instruments:
            code = str(instrument.get("ins_code") or "").strip()
            state = symbol_states.get(code)
            if state is None:
                continue
            state["new_seen"].append(external_id)
            if (
                (history_enabled and not state["history_done"])
                or (not state["first_baseline"] and external_id not in state["seen"])
            ):
                should_store = True

        if should_store:
            raw_clock = re.sub(
                r"\D", "", digits_ascii(message.get("time") or message.get("hEven") or "")
            )[-6:].zfill(6)
            candidates.append((
                (published.toordinal(), raw_clock, index),
                external_id,
                matched_symbols,
                message,
            ))

    # Persist every candidate before advancing per-symbol cursors. If a database
    # write fails, the old cursor remains intact and the next cycle retries the
    # same API window instead of silently losing an observer notice.
    candidates.sort(key=lambda item: item[0])
    for _sort_key, _external_id, matched_symbols, message in candidates:
        store_tsetmc({"symbol": "، ".join(matched_symbols)}, message, settings)
        summary["messages_matched"] += 1
        summary["new_messages"] += 1

    for code, state in symbol_states.items():
        state_set(
            state["seen_key"],
            list(dict.fromkeys(state["new_seen"] + state["stored_seen"]))[:5000],
        )
        if history_enabled:
            state_set(state["history_key"], True)

    summary["feed_at_limit"] = len(messages) >= 200
    return summary


def poll_tsetmc(settings, watchlist):
    try:
        provider_settings = read_api_provider_settings()
        observer_api_key = str(
            provider_settings.get("brsapi_observer_api_key", "") or ""
        ).strip()
    except Exception as exc:
        app.logger.warning(
            "BrsApi observer settings unavailable; keeping direct TSETMC source (%s)",
            type(exc).__name__,
        )
        observer_api_key = ""
    if observer_api_key:
        return poll_brsapi_observer(settings, watchlist, observer_api_key)

    start = parse_jalali(settings["start_date"])
    include = [x.strip() for x in settings.get("include_keywords", "").split(",") if x.strip()]
    exclude = [x.strip() for x in settings.get("exclude_keywords", "").split(",") if x.strip()]
    for item in watchlist:
        code = item["ins_code"]
        payload = api_json(f"{API_ROOT}/Msg/GetMsgByInsCode/{urllib.parse.quote(code, safe='')}")
        messages = payload.get("msg", [])
        if not isinstance(messages, list):
            continue
        seen_key = "tsetmc_seen_" + code
        seen = set(state_get(seen_key, []) or [])
        history_key = "tsetmc_history_done_" + code + "_" + start.isoformat()
        history_done = bool(state_get(history_key, False))
        new_seen = []
        history_enabled = settings.get("send_history") == "1"
        first_baseline = state_get(seen_key, None) is None
        for message in sorted(messages, key=lambda x: (parse_tsetmc_date(x) or date.max, str(x.get("hEven", "")))):
            published = parse_tsetmc_date(message)
            if not published or published < start:
                continue
            title = clean(message.get("tseTitle") or message.get("title"))
            body = clean(message.get("tseDesc") or message.get("content") or message.get("desc"))
            combined = title + " " + body
            if include and not any(word in combined for word in include):
                continue
            if exclude and any(word in combined for word in exclude):
                continue
            ext = next((str(message[k]) for k in ("tseMsgIdn", "msgId", "id", "idn") if message.get(k) not in (None, "")), "")
            if not ext:
                ext = hashlib.sha1(json.dumps(message, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
            new_seen.append(ext)
            if (history_enabled and not history_done) or (not first_baseline and ext not in seen):
                store_tsetmc(item, message, settings)
        state_set(seen_key, list(dict.fromkeys(new_seen + list(seen)))[:5000])
        if history_enabled:
            state_set(history_key, True)
        time.sleep(0.35)


def store_codal(symbol, report, settings):
    report_symbol = clean(codal_field(report, "Symbol", "symbol"))
    if normalize_symbol(report_symbol) != normalize_symbol(symbol):
        return
    published = codal_date(report)
    if not published or published < parse_jalali(settings["start_date"]):
        return
    tracing = codal_field(report, "TracingNo", "tracing_no")
    if not tracing:
        material = "|".join([
            report_symbol, str(codal_field(report, "Title", "title")),
            str(codal_field(report, "PublishDateTime", "SentDateTime")),
            str(codal_field(report, "Url", "url")),
        ])
        tracing = hashlib.sha1(material.encode()).hexdigest()
    title = clean(codal_field(report, "Title", "title")) or "اطلاعیه جدید کدال"
    company = clean(codal_field(report, "CompanyName", "company", "name", "l30"))
    body = company
    link = clean(codal_field(report, "Url", "url"))
    if link and not link.startswith("http"):
        link = "https://www.codal.ir/" + link.lstrip("/")
    if not link:
        link = "https://www.codal.ir/"
    enqueue_message("codal", str(tracing), report_symbol, title, body, codal_datetime_text(report), link, settings)


def poll_codal_direct(settings, watchlist):
    if settings.get("codal_enabled") != "1":
        return
    symbols = list(dict.fromkeys(item["symbol"] for item in watchlist))
    if not symbols:
        return
    cutoff = settings["start_date"]
    today = jalali_today_ascii()
    cutoff_date = parse_jalali(cutoff)
    archive_jobs = []

    # Always check page 1 for every selected symbol before spending the
    # separate archive-pagination budget. This prevents early symbols from
    # consuming the budget and starving later symbols.
    for symbol in symbols:
        first = codal_search(symbol, 1, cutoff, today)
        letters = first.get("Letters", [])
        for report in letters:
            store_codal(symbol, report, settings)
        total_pages = codal_pages(first) or 1
        cursor_key = "codal_backfill_" + normalize_symbol(symbol)
        page = int(state_get(cursor_key, 2) or 2)
        if page <= total_pages:
            archive_jobs.append((symbol, total_pages, page, cursor_key))

    # Process older pages gradually, after all selected symbols have had
    # their newest page checked. A global budget limits Codal request volume.
    budget = 8
    for symbol, total_pages, page, cursor_key in archive_jobs:
        while page <= total_pages and budget > 0:
            result = codal_search(symbol, page, cutoff, today)
            page_letters = result.get("Letters", [])
            dates = [codal_date(x) for x in page_letters if codal_date(x)]
            for report in page_letters:
                store_codal(symbol, report, settings)
            budget -= 1
            page += 1
            if dates and min(dates) < cutoff_date:
                page = total_pages + 1
                break
        state_set(cursor_key, page)
        if budget <= 0:
            break



def _manager_brsapi_get_page(api_key, page, date_start, date_end):
    """Fetch one BrsApi global Codal page without exposing the API key."""
    with brsapi_request_slot(
        BRsAPI_REQUEST_GATE_PATH,
        minimum_gap_seconds=BRsAPI_MIN_REQUEST_GAP_SECONDS,
    ):
        try:
            response = requests.get(
                BRsAPI_CODAL_URL,
                params={
                    "key": api_key,
                    "date_field": "date_publish",
                    "date_start": date_start,
                    "date_end": date_end,
                    "page": int(page),
                },
                timeout=20,
                headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"},
            )
        except requests.RequestException as exc:
            raise RuntimeError(
                "ارتباط BrsApi برقرار نشد (" + type(exc).__name__ + ")."
            ) from None
    if response.status_code != 200:
        if response.status_code == 429:
            raise RuntimeError("محدودیت درخواست BrsApi (HTTP 429).")
        if response.status_code == 402:
            raise RuntimeError("سهمیه یا اشتراک BrsApi کافی نیست (HTTP 402).")
        raise RuntimeError(f"BrsApi پاسخ HTTP {int(response.status_code)} برگرداند.")
    try:
        payload = response.json()
    except ValueError:
        raise RuntimeError("پاسخ BrsApi از نوع JSON معتبر نیست.") from None
    if not isinstance(payload, dict) or payload.get("successful") is not True:
        status = payload.get("status", "unknown") if isinstance(payload, dict) else "invalid"
        messages = {
            "unauthorized": "کلید یا دسترسی BrsApi معتبر نیست.",
            "payment_required": "سهمیه یا اشتراک BrsApi کافی نیست.",
            "rate_limit": "محدودیت درخواست BrsApi فعال شده است.",
        }
        raise RuntimeError(messages.get(str(status), f"BrsApi موفق نبود (وضعیت {status})."))
    if str(payload.get("status", "")) not in {"success", "no_data"}:
        raise RuntimeError("BrsApi وضعیت پاسخ پشتیبانی‌نشده برگرداند.")
    data = payload.get("data", [])
    if not isinstance(data, list):
        raise RuntimeError("فهرست اطلاعیه‌های BrsApi معتبر نیست.")
    payload["data"] = data
    return payload


def _manager_brsapi_quota_allows_request(payload, reserve=20):
    account = payload.get("account")
    if not isinstance(account, dict):
        return True
    for used_key, limit_key in (
        ("usage_today", "usage_today_limit"),
        ("usage_5min", "usage_5min_limit"),
    ):
        try:
            used = int(account.get(used_key))
            limit = int(account.get(limit_key))
            if limit > 0 and used >= limit - reserve:
                return False
        except (TypeError, ValueError):
            continue
    return True


def manager_codal_provider_baseline_epoch():
    key = "manager_codal_provider_baseline_epoch"
    stored = state_get(key, None)
    if stored is not None:
        try:
            return float(stored)
        except (TypeError, ValueError):
            pass
    baseline = 0.0
    last_ok = state_get("codal_last_ok", "")
    if last_ok:
        try:
            baseline = datetime.fromisoformat(str(last_ok)).timestamp()
        except (TypeError, ValueError, OverflowError):
            baseline = 0.0
    if baseline <= 0:
        baseline = time.time()
    state_set(key, baseline)
    return baseline


def store_manager_prepared_codal(symbol, report, settings):
    baseline = manager_codal_provider_baseline_epoch()
    published_epoch = codal_published_epoch(report)
    if published_epoch is None or published_epoch <= baseline:
        return False
    store_codal(symbol, report, settings)
    return True


def poll_manager_brsapi_codal(settings, watchlist, provider_settings):
    """Collect manager-watchlist Codal notices from BrsApi with a bounded cursor."""
    api_key = provider_settings.get("brsapi_api_key", "")
    if not api_key:
        raise RuntimeError("کلید BrsApi در پنل مدیریت APIها ثبت نشده است.")
    unique_by_symbol = {}
    for item in watchlist:
        unique_by_symbol.setdefault(normalize_symbol(item["symbol"]), item)
    if not unique_by_symbol:
        return {"provider": "brsapi_codal", "pages_read": 0, "new_reports": 0}

    start_gregorian = parse_jalali(settings["start_date"])
    date_start = jdatetime.date.fromgregorian(date=start_gregorian).strftime("%Y-%m-%d")
    date_end = jalali_today_ascii().replace("/", "-")
    page_budget = max(2, min(100, int(provider_settings.get("brsapi_pages_per_cycle", 10) or 10)))
    head_page_budget = (page_budget + 1) // 2
    backfill_page_budget = page_budget - head_page_budget

    baseline_epoch = manager_codal_provider_baseline_epoch()

    raw_seen = state_get("manager_brsapi_codal_seen_ids", []) or []
    seen_ids = set(str(value) for value in raw_seen) if isinstance(raw_seen, list) else set()
    backfill_done = bool(state_get("manager_brsapi_codal_backfill_done", False))
    pending_page = state_get("manager_brsapi_codal_backfill_page", None)
    try:
        pending_page = max(1, int(pending_page)) if pending_page else None
    except (TypeError, ValueError):
        pending_page = None

    summary = {
        "provider": "brsapi_codal",
        "symbols": len(unique_by_symbol),
        "pages_read": 0,
        "page_budget": page_budget,
        "new_reports": 0,
        "pagination_truncated": False,
        "backfill_pending": not backfill_done,
        "quota_limited": False,
    }
    first_payload = _manager_brsapi_get_page(api_key, 1, date_start, date_end)
    latest_payload = first_payload
    summary["pages_read"] = 1
    try:
        total_pages = max(0, int(first_payload.get("count_page", 0) or 0))
    except (TypeError, ValueError):
        total_pages = 0

    with db_connect() as con:
        manager_known_ids = {
            str(row["external_id"])
            for row in con.execute(
                "SELECT external_id FROM messages WHERE source='codal'"
            ).fetchall()
        }

    def process_page(payload):
        nonlocal seen_ids, manager_known_ids
        page_data = payload.get("data", [])
        page_known_flags = []
        newly_seen = 0
        for item in page_data:
            if not isinstance(item, dict):
                continue
            external_id = str(item.get("tracing_no") or "").strip()
            if not external_id:
                continue
            exists = external_id in seen_ids or external_id in manager_known_ids
            page_known_flags.append(exists)
            if exists:
                seen_ids.add(external_id)
                continue
            seen_ids.add(external_id)
            newly_seen += 1
            symbol = str(item.get("l18") or "").strip()
            instrument = unique_by_symbol.get(normalize_symbol(symbol))
            if instrument is None:
                continue
            published = (
                str(item.get("date_publish") or "").strip()
                + (" " + str(item.get("time_publish") or "").strip()
                   if item.get("time_publish") else "")
            ).strip()
            report = {
                "tracing_no": external_id,
                "Symbol": symbol,
                "CompanyName": item.get("l30") or "",
                "Title": item.get("title") or "اطلاعیه جدید کدال",
                "PublishDateTime": published,
                "Url": item.get("link") or "",
            }
            published_epoch = codal_published_epoch(report)
            if published_epoch is None or published_epoch <= baseline_epoch:
                continue
            store_codal(instrument["symbol"], report, settings)
            manager_known_ids.add(external_id)
            summary["new_reports"] += 1
        state_set(
            "manager_brsapi_codal_seen_ids",
            list(dict.fromkeys(list(seen_ids)))[-10000:],
        )
        return {
            "newly_seen": newly_seen,
            "all_known": bool(page_known_flags) and all(page_known_flags),
            "length": len(page_data),
        }

    head_result = process_page(first_payload)
    head_new_ids = head_result["newly_seen"]
    head_next_page = None
    if (
        first_payload.get("status") != "no_data"
        and len(first_payload.get("data", [])) == 20
        and total_pages > 1
    ):
        head_next_page = 2
        last_head_page = min(total_pages, head_page_budget)
        for page_number in range(2, last_head_page + 1):
            if not _manager_brsapi_quota_allows_request(latest_payload):
                summary["quota_limited"] = True
                head_next_page = page_number
                break
            page_payload = _manager_brsapi_get_page(
                api_key, page_number, date_start, date_end
            )
            latest_payload = page_payload
            summary["pages_read"] += 1
            result = process_page(page_payload)
            head_new_ids += result["newly_seen"]
            if result["length"] < 20 or result["all_known"]:
                head_next_page = None
                break
            head_next_page = page_number + 1
        if head_next_page is not None and head_next_page > total_pages:
            head_next_page = None

    shifted_pending = None
    if pending_page is not None and not backfill_done:
        offset = (pending_page - 1) * 20 + head_new_ids
        shifted_pending = offset // 20 + 1
    if not backfill_done and shifted_pending is None:
        shifted_pending = head_next_page
    next_pending = shifted_pending

    if (
        not backfill_done
        and next_pending is not None
        and next_pending <= total_pages
        and backfill_page_budget > 0
    ):
        page_number = next_pending
        backfill_pages = 0
        while (
            page_number <= total_pages
            and backfill_pages < backfill_page_budget
            and summary["pages_read"] < page_budget
        ):
            if not _manager_brsapi_quota_allows_request(latest_payload, reserve=50):
                summary["quota_limited"] = True
                break
            page_payload = _manager_brsapi_get_page(
                api_key, page_number, date_start, date_end
            )
            latest_payload = page_payload
            summary["pages_read"] += 1
            backfill_pages += 1
            result = process_page(page_payload)
            if result["all_known"] or result["length"] < 20:
                next_pending = None
                break
            page_number += 1
            next_pending = page_number
        else:
            if page_number > total_pages:
                next_pending = None
        if next_pending is not None and next_pending <= total_pages:
            summary["pagination_truncated"] = True

    if not backfill_done:
        state_set("manager_brsapi_codal_backfill_page", next_pending)
        backfill_done = next_pending is None
        state_set("manager_brsapi_codal_backfill_done", backfill_done)
    summary["backfill_pending"] = not backfill_done
    summary["next_page"] = next_pending if not backfill_done else None
    return summary


def poll_manager_tsetmc_prepared_symbol(settings, watchlist):
    """Use TSETMC's prepared Codal feed separately for every manager symbol."""
    reports_seen = 0
    for instrument in watchlist:
        code = urllib.parse.quote(str(instrument["ins_code"]), safe="")
        payload = api_json(f"{API_ROOT}/Codal/GetPreparedDataByInsCode/20/{code}")
        reports = payload.get("preparedData")
        if not isinstance(reports, list):
            raise RuntimeError("فهرست آمادهٔ اطلاعیه‌های کدال برای نماد معتبر نیست.")
        for report in reports:
            if isinstance(report, dict):
                if store_manager_prepared_codal(instrument["symbol"], report, settings):
                    reports_seen += 1
        time.sleep(0.35)
    return {"provider": "tsetmc_prepared_symbol", "reports_seen": reports_seen}


def poll_manager_tsetmc_prepared_global(settings, watchlist):
    """Use TSETMC's latest global prepared Codal feed for the manager watchlist."""
    payload = api_json(f"{API_ROOT}/Codal/GetPreparedData/100")
    reports = payload.get("preparedData")
    if not isinstance(reports, list):
        raise RuntimeError("فهرست عمومی آمادهٔ اطلاعیه‌های کدال معتبر نیست.")
    symbols = {normalize_symbol(item["symbol"]): item for item in watchlist}
    reports_seen = 0
    for report in reports:
        if not isinstance(report, dict):
            continue
        symbol = codal_field(report, "symbol", "Symbol")
        instrument = symbols.get(normalize_symbol(symbol))
        if instrument is None:
            continue
        if store_manager_prepared_codal(instrument["symbol"], report, settings):
            reports_seen += 1
    return {"provider": "tsetmc_prepared_global", "reports_seen": reports_seen}


def poll_codal(settings, watchlist):
    """Run the manager's configured Codal provider chain in priority order."""
    provider_settings = read_api_provider_settings()
    enabled = set(provider_settings.get("codal_enabled", []))
    order = [
        provider_id for provider_id in provider_settings.get("codal_order", [])
        if provider_id in enabled
    ]
    if not order:
        raise RuntimeError("هیچ منبع فعالی برای دریافت اطلاعیه‌های کدال تنظیم نشده است.")

    manager_codal_provider_baseline_epoch()
    attempts = []
    for provider_id in order:
        try:
            if provider_id == "brsapi_codal":
                result = poll_manager_brsapi_codal(
                    settings, watchlist, provider_settings
                )
            elif provider_id == "codal_search":
                result = poll_codal_direct(settings, watchlist)
            elif provider_id == "tsetmc_prepared_symbol":
                result = poll_manager_tsetmc_prepared_symbol(settings, watchlist)
            elif provider_id == "tsetmc_prepared_global":
                result = poll_manager_tsetmc_prepared_global(settings, watchlist)
            else:
                continue
            attempts.append({"provider": provider_id, "result": "ok"})
            state_set("manager_codal_last_provider", provider_id)
            state_set("manager_codal_last_attempts", attempts)
            return result
        except Exception as exc:
            attempts.append({
                "provider": provider_id,
                "result": "error",
                "error_type": type(exc).__name__,
            })
            state_set("manager_codal_last_attempts", attempts)
            app.logger.warning(
                "Manager Codal provider %s failed (%s)",
                provider_id, type(exc).__name__,
            )
    summary = ", ".join(
        f"{item['provider']}:{item['error_type']}"
        for item in attempts
    )
    raise RuntimeError("تمام منابع دریافت اطلاعیه‌های کدال ناموفق بودند: " + summary)



def monitor_cycle():
    settings = get_settings()
    watchlist = get_watchlist()
    if not watchlist:
        return
    try:
        poll_tsetmc(settings, watchlist)
        state_set("tsetmc_last_ok", datetime.now().isoformat(timespec="seconds"))
        state_set("tsetmc_last_error", "")
    except Exception as exc:
        state_set("tsetmc_last_error", str(exc)[:500])
        report_alert("panel.collector.tsetmc", "دریافت اطلاعات TSETMC ناموفق است.",
                     f"نوع خطا: {type(exc).__name__}\nجزئیات: {sanitize_alert_detail(exc)}")
    else:
        resolve_alert("panel.collector.tsetmc", "دریافت اطلاعات TSETMC به حالت عادی برگشت.")
    if settings.get("codal_enabled") == "1":
        last_codal = float(state_get("codal_last_poll_epoch", 0) or 0)
        codal_interval = max(60, min(9999, int(settings.get("codal_interval", "120") or 120)))
        if time.time() - last_codal >= codal_interval:
            try:
                poll_codal(settings, watchlist)
                state_set("codal_last_ok", datetime.now().isoformat(timespec="seconds"))
                state_set("codal_last_error", "")
                state_set("codal_last_poll_epoch", time.time())
                resolve_alert("panel.collector.codal", "دریافت اطلاعیه‌های کدال به حالت عادی برگشت.")
            except Exception as exc:
                state_set("codal_last_error", str(exc)[:500])
                report_alert("panel.collector.codal", "دریافت اطلاعیه‌های کدال ناموفق است.",
                             f"نوع خطا: {type(exc).__name__}\nجزئیات: {sanitize_alert_detail(exc)}")
                # Respect the configured polling interval after failures too.
                # This prevents repeated timeouts from retrying every 60 seconds.
                state_set("codal_last_poll_epoch", time.time())
    try:
        dispatch_outbox()
        state_set("telegram_last_error", "")
        resolve_alert("panel.telegram.dispatch", "چرخه ارسال پیام‌های تلگرام پنل دوباره موفق شد.")
    except Exception as exc:
        state_set("telegram_last_error", str(exc)[:500])
        report_alert("panel.telegram.dispatch", "چرخه ارسال پیام‌های تلگرام پنل با خطا روبه‌رو شد.",
                     f"نوع خطا: {type(exc).__name__}\nجزئیات: {sanitize_alert_detail(exc)}")


class MonitorWorker:
    def __init__(self):
        self.stop_event = threading.Event()
        self.thread = None

    @property
    def running(self):
        return bool(self.thread and self.thread.is_alive() and not self.stop_event.is_set())

    def start(self):
        with worker_lock:
            if self.running:
                return False
            self.stop_event.clear()
            self.thread = threading.Thread(target=self.run, name="iranstock-monitor", daemon=True)
            self.thread.start()
            return True

    def stop(self):
        self.stop_event.set()

    def run(self):
        state_set("monitor_started_at", datetime.now().isoformat(timespec="seconds"))
        state_set("monitor_last_error", "")
        while not self.stop_event.is_set():
            started = time.monotonic()
            try:
                monitor_cycle()
                resolve_alert("panel.monitor.crash", "چرخه پایش پنل دوباره اجرا شد.")
            except Exception as exc:
                state_set("monitor_last_error", sanitize_alert_detail(exc))
                report_alert("panel.monitor.crash", "چرخه اصلی پایش پنل با خطای پیش‌بینی‌نشده روبه‌رو شد.",
                             f"نوع خطا: {type(exc).__name__}\nجزئیات: {sanitize_alert_detail(exc)}", "CRITICAL")
            settings = get_settings()
            interval = max(20, min(600, int(settings.get("poll_interval", "45") or 45)))
            elapsed = time.monotonic() - started
            self.stop_event.wait(max(2, interval - elapsed))
        state_set("monitor_stopped_at", datetime.now().isoformat(timespec="seconds"))


def get_worker():
    global worker_instance
    if worker_instance is None:
        worker_instance = MonitorWorker()
    return worker_instance


def csrf_token():
    if "csrf" not in session:
        session["csrf"] = hashlib.sha256(os.urandom(32)).hexdigest()
    return session["csrf"]


@bp.before_request
def protect_posts():
    if request.method == "POST":
        expected = session.get("csrf", "")
        supplied = request.form.get("csrf", "") or request.headers.get("X-CSRF-Token", "")
        if not expected or not supplied or not hmac.compare_digest(expected, supplied):
            abort(400, "درخواست نامعتبر است؛ صفحه را تازه‌سازی کن.")


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not session.get("authenticated"):
            return redirect(url_for("panel.login"))
        return view(*args, **kwargs)
    return wrapped


@bp.route("/login", methods=["GET", "POST"])
def login():
    csrf_token()
    if request.method == "POST":
        username = request.form.get("username", "")
        password = request.form.get("password", "")
        if username == ADMIN_USER and ADMIN_PASSWORD_HASH and check_password_hash(ADMIN_PASSWORD_HASH, password):
            session.clear()
            session["authenticated"] = True
            session["csrf"] = hashlib.sha256(os.urandom(32)).hexdigest()
            session.permanent = True
            return redirect(url_for("panel.dashboard"))
        flash("نام کاربری یا رمز عبور صحیح نیست.", "error")
    return render_template("login.html", csrf=session["csrf"], panel_path=PANEL_PATH)


@bp.route("/logout", methods=["POST"])
@login_required
def logout():
    session.clear()
    return redirect(url_for("panel.login"))


@bp.route("/")
@login_required
def dashboard():
    cfg = get_settings()
    # Existing installations that used one shared channel see it prefilled in
    # both dedicated fields until the administrator chooses separate channels.
    cfg["telegram_tsetmc_channel_id"] = (
        cfg.get("telegram_tsetmc_channel_id") or cfg.get("telegram_channel_id", "")
    )
    cfg["telegram_proxy_pool"] = (
        cfg.get("telegram_proxy_pool") or cfg.get("telegram_proxy", "")
    )
    cfg["telegram_codal_channel_id"] = (
        cfg.get("telegram_codal_channel_id") or cfg.get("telegram_channel_id", "")
    )
    try:
        stored_start_date = parse_jalali(cfg["start_date"])
        jalali_start = jdatetime.date.fromgregorian(date=stored_start_date)
    except (TypeError, ValueError):
        jalali_start = jdatetime.date.today()
    cfg["start_date_ascii"] = jalali_start.strftime("%Y/%m/%d")
    cfg["start_date_display"] = cfg["start_date_ascii"].translate(PERSIAN_DIGITS)
    calendar = jalali_calendar_data(jalali_start.year, jalali_start.month)
    return render_template(
        "dashboard.html", csrf=csrf_token(), settings=cfg, calendar=calendar,
        jalali_weekdays=JALALI_WEEKDAYS,
        watchlist=get_watchlist(), messages=get_message_rows(),
        running=get_worker().running, panel_path=PANEL_PATH,
        pending_count=pending_count(),
        proxy_pool_test_summary=state_get("telegram_proxy_pool_last_test", {}),
    )


def pending_count():
    with db_connect() as con:
        return con.execute("SELECT COUNT(*) FROM deliveries WHERE status='pending'").fetchone()[0]


@bp.route("/settings", methods=["POST"])
@login_required
def update_settings():
    try:
        # The settings panel and Telegram panel are separate forms. Only update
        # the group that was submitted so saving one never clears the other.
        if "telegram_token" in request.form:
            submitted_proxy_pool = request.form.get(
                "telegram_proxy_pool", request.form.get("telegram_proxy", "")
            ).strip()
            parsed_proxy_pool = parse_telegram_proxy_pool(submitted_proxy_pool)
            normalized_proxy_pool = "\n".join(parsed_proxy_pool)
            values = {
                "telegram_token": request.form.get("telegram_token", "").strip(),
                "telegram_chat_id": request.form.get("telegram_chat_id", "").strip(),
                "telegram_tsetmc_channel_id": request.form.get("telegram_tsetmc_channel_id", "").strip(),
                "telegram_codal_channel_id": request.form.get("telegram_codal_channel_id", "").strip(),
                "telegram_proxy_pool": normalized_proxy_pool,
                "telegram_proxy": parsed_proxy_pool[0],
                "telegram_api_id": request.form.get("telegram_api_id", "").strip(),
                "telegram_api_hash": request.form.get("telegram_api_hash", "").strip(),
            }
        else:
            start_date_input = request.form.get("start_date", "").strip()
            parsed_start_date = parse_jalali(start_date_input)
            start_date = jdatetime.date.fromgregorian(date=parsed_start_date).strftime("%Y/%m/%d")
            values = {
                "start_date": start_date,
                "poll_interval": str(max(20, min(600, int(request.form.get("poll_interval", "45"))))),
                "codal_interval": str(max(60, min(9999, int(request.form.get("codal_interval", "120"))))),
                "codal_enabled": "1" if request.form.get("codal_enabled") == "on" else "0",
                "send_history": "1" if request.form.get("send_history") == "on" else "0",
                "include_keywords": request.form.get("include_keywords", "").strip(),
                "exclude_keywords": request.form.get("exclude_keywords", "").strip(),
            }
        if "telegram_token" in values:
            parse_telegram_proxy_pool(values.get("telegram_proxy_pool", ""))
        if "telegram_token" in values and values["telegram_token"]:
            user_bot_token = read_user_bot_configuration(USER_BOT_CONFIG_PATH)["token"]
            if user_bot_token and hmac.compare_digest(
                values["telegram_token"], user_bot_token
            ):
                raise ValueError(
                    "توکن ربات مدیر و ربات کاربران باید مستقل و متفاوت باشند."
                )
        save_settings(values)
        flash("تنظیمات ذخیره شد.", "success")
    except Exception as exc:
        app.logger.exception("Failed to save panel settings")
        flash("ذخیره تنظیمات ناموفق بود: " + str(exc), "error")
    return redirect(url_for("panel.dashboard"))

def user_bot_token_conflicts_with_manager(token: str) -> bool:
    """Prevent reusing the manager bot token for the isolated user bot."""
    candidate = str(token or "")
    manager_token = str(get_settings().get("telegram_token", "") or "")
    return bool(candidate and manager_token and hmac.compare_digest(candidate, manager_token))


def sync_user_bot_proxy_snapshot() -> None:
    """Copy the current shared Telegram proxy into the bot's private env file."""
    values = read_user_bot_configuration(USER_BOT_CONFIG_PATH)
    shared_proxy = telegram_proxy_pool_text(get_settings())
    try:
        parsed_entries = [
            parse_telegram_proxy(item)
            for item in parse_telegram_proxy_pool(shared_proxy)
        ]
    except Exception as exc:
        raise UserBotConfigurationError(
            "فهرست پراکسی مشترک تلگرام در تنظیمات اصلی معتبر نیست."
        ) from exc
    if any(item.get("kind") == "mtproto" for item in parsed_entries):
        raise UserBotConfigurationError(
            "MTProxy مستقیم برای Bot API ربات کاربران قابل استفاده نیست؛ "
            "از HTTP/SOCKS5 یا VLESS استفاده کن."
        )
    save_user_bot_configuration(
        USER_BOT_CONFIG_PATH,
        token=values["token"],
        required_channel=values["required_channel"],
        join_url=values["join_url"],
        tsetmc_interval=values["tsetmc_interval"],
        tsetmc_state_interval=values["tsetmc_state_interval"],
        codal_interval=values["codal_interval"],
        telegram_proxy=shared_proxy,
    )


def user_bot_configuration_summary() -> dict:
    """Return display-safe bot settings; never pass the token to a template."""
    try:
        values = read_user_bot_configuration(USER_BOT_CONFIG_PATH)
        public = public_user_bot_configuration(values)
        conflict = user_bot_token_conflicts_with_manager(values["token"])
        shared_proxy = telegram_proxy_pool_text(get_settings())
        proxy_synced = hmac.compare_digest(values["telegram_proxy"], shared_proxy)
        try:
            proxy_items = telegram_proxy_pool_summary(shared_proxy)
            proxy_kind = ", ".join(item["label"] for item in proxy_items)
            proxy_count = len(proxy_items)
        except Exception:
            proxy_kind = "نامعتبر"
            proxy_count = 0
        return {
            "available": True,
            **public,
            "proxy_configured": bool(shared_proxy),
            "proxy_synced": proxy_synced,
            "proxy_kind": proxy_kind,
            "proxy_count": proxy_count,
            "ready": public["ready"] and not conflict,
            "conflict": conflict,
            "error": (
                "توکن ربات کاربران باید با توکن ربات مدیر متفاوت باشد."
                if conflict else ""
            ),
        }
    except UserBotConfigurationError as exc:
        return {
            "available": False,
            "token_configured": False,
            "token_masked": "",
            "required_channel": "",
            "join_url": "",
            "tsetmc_interval": "45",
            "tsetmc_state_interval": "60",
            "codal_interval": "180",
            "ready": False,
            "conflict": False,
            "proxy_configured": False,
            "proxy_synced": False,
            "proxy_kind": "نامشخص",
            "proxy_count": 0,
            "error": str(exc),
        }


def user_bot_service_status() -> dict:
    """Read the isolated systemd unit's state without elevating privileges."""
    def query_state(argument: str) -> str:
        try:
            result = subprocess.run(
                [SYSTEMCTL_BIN, argument, USER_BOT_SERVICE_NAME],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            value = (result.stdout or "").strip()
            return value.splitlines()[0] if value else "unknown"
        except Exception:
            return "unavailable"

    active_state = query_state("is-active")
    enabled_state = query_state("is-enabled")
    return {
        "available": active_state != "unavailable" and enabled_state != "unavailable",
        "active_state": active_state,
        "enabled_state": enabled_state,
        "active": active_state == "active",
        "enabled": enabled_state == "enabled",
        "installed": enabled_state not in {"not-found", "unavailable"},
    }


def run_user_bot_service_action(action: str) -> None:
    """Manage only the user bot through narrowly scoped systemd/Polkit rules."""
    command_by_action = {
        "start": ("start", USER_BOT_SERVICE_NAME),
        "stop": ("stop", USER_BOT_SERVICE_NAME),
        "restart": ("restart", USER_BOT_SERVICE_NAME),
        # Unit-file changes are performed by immutable root-owned helper units.
        "enable": ("start", USER_BOT_ENABLE_HELPER_SERVICE_NAME),
        "disable": ("start", USER_BOT_DISABLE_HELPER_SERVICE_NAME),
    }
    if action not in command_by_action:
        raise ValueError("عملیات سرویس نامعتبر است.")

    if action in {"start", "restart", "enable"}:
        values = read_user_bot_configuration(USER_BOT_CONFIG_PATH)
        if user_bot_token_conflicts_with_manager(values["token"]):
            raise UserBotConfigurationError(
                "توکن ربات کاربران باید با توکن ربات مدیر متفاوت باشد."
            )
        if not public_user_bot_configuration(values)["ready"]:
            raise UserBotConfigurationError(
                "ابتدا توکن، کانال اجباری و لینک عضویت را کامل و ذخیره کن."
            )
        sync_user_bot_proxy_snapshot()

    systemd_action, target_unit = command_by_action[action]
    try:
        result = subprocess.run(
            [SYSTEMCTL_BIN, "--no-ask-password", systemd_action, target_unit],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(
            "ارتباط با systemd برقرار نشد؛ نصب واحدها و قانون محدود Polkit را بررسی کن."
        ) from exc
    if result.returncode != 0:
        raise RuntimeError(
            "عملیات سرویس انجام نشد؛ قانون محدود Polkit و واحدهای کمکی ربات را بررسی کن."
        )


def user_bot_user_overview(query: str = "") -> dict:
    """Read-only overview of users and their private bot watchlists."""
    if not USER_BOT_DB_PATH.is_file():
        return {"available": False, "users": [], "total_users": 0, "total_symbols": 0}

    try:
        con = sqlite3.connect(str(USER_BOT_DB_PATH), timeout=5)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA query_only=ON")
        try:
            users = con.execute(
                """SELECT u.telegram_user_id,u.username,u.first_name,u.access_state,
                          u.created_at,u.last_seen_at,m.member_status,m.is_member,m.checked_at,
                          COUNT(s.ins_code) AS symbol_count
                   FROM user_bot_users u
                   LEFT JOIN user_bot_memberships m ON m.telegram_user_id=u.telegram_user_id
                   LEFT JOIN user_bot_symbols s ON s.telegram_user_id=u.telegram_user_id
                   GROUP BY u.telegram_user_id
                   ORDER BY u.last_seen_at DESC LIMIT 1000"""
            ).fetchall()
            symbols = con.execute(
                """SELECT telegram_user_id,ins_code,symbol,name,flow
                   FROM user_bot_symbols ORDER BY symbol COLLATE NOCASE"""
            ).fetchall()
        finally:
            con.close()
    except sqlite3.Error:
        app.logger.exception("Unable to read user-bot overview database")
        return {"available": False, "users": [], "total_users": 0, "total_symbols": 0}

    symbols_by_user = {}
    for symbol in symbols:
        symbols_by_user.setdefault(int(symbol["telegram_user_id"]), []).append(dict(symbol))

    query_norm = normalize_symbol(query)
    result = []
    for row in users:
        user = dict(row)
        user_id = int(user["telegram_user_id"])
        user["symbols"] = symbols_by_user.get(user_id, [])
        searchable = " ".join(
            [
                str(user.get("telegram_user_id", "")),
                str(user.get("username", "")),
                str(user.get("first_name", "")),
                " ".join(item["symbol"] + " " + item["name"] for item in user["symbols"]),
            ]
        )
        if query_norm and query_norm not in normalize_symbol(searchable):
            continue
        result.append(user)

    return {
        "available": True,
        "users": result,
        "total_users": len(users),
        "total_symbols": len(symbols),
    }


def full_backup_environment() -> dict[str, str]:
    """Collect only the panel's required runtime settings for full backup."""
    values = {str(key): str(value) for key, value in os.environ.items()}
    values.update({
        "APP_PORT": str(PORT),
        "PANEL_PATH": PANEL_PATH.lstrip("/"),
        "ADMIN_USER": ADMIN_USER,
        "ADMIN_PASSWORD_HASH": ADMIN_PASSWORD_HASH,
        "SESSION_SECRET": SESSION_SECRET,
        "DATA_DIR": str(DATA_DIR),
        "DB_PATH": str(DB_PATH),
        "TZ": values.get("TZ", "Asia/Tehran"),
    })
    if "USER_BOT_DB_PATH" in values:
        values["USER_BOT_DB_PATH"] = str(USER_BOT_DB_PATH)
    return values



def read_full_backup_telegram_config() -> dict:
    """Read the dedicated backup-bot settings without exposing them to the ZIP."""
    defaults = {
        "bot_token": "",
        "channel_id": "",
        "interval_minutes": 60,
        "enabled": False,
    }
    path = FULL_BACKUP_TELEGRAM_CONFIG_PATH
    if path.is_symlink():
        raise ValueError("فایل تنظیمات ربات بک‌آپ نباید پیوند نمادین باشد.")
    if not path.exists():
        return defaults
    if not path.is_file() or path.stat().st_size > 16 * 1024:
        raise ValueError("فایل تنظیمات ربات بک‌آپ معتبر نیست.")
    try:
        stored = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("خواندن تنظیمات ربات بک‌آپ ناموفق بود.") from exc
    if not isinstance(stored, dict) or set(stored) - set(defaults):
        raise ValueError("ساختار تنظیمات ربات بک‌آپ معتبر نیست.")
    result = dict(defaults)
    result.update(stored)
    result["bot_token"] = str(result.get("bot_token") or "").strip()
    result["channel_id"] = str(result.get("channel_id") or "").strip()
    try:
        result["interval_minutes"] = int(result["interval_minutes"])
    except (TypeError, ValueError) as exc:
        raise ValueError("فاصلهٔ زمانی بک‌آپ باید عدد صحیح باشد.") from exc
    if not FULL_BACKUP_TELEGRAM_MIN_INTERVAL_MINUTES <= result["interval_minutes"] <= FULL_BACKUP_TELEGRAM_MAX_INTERVAL_MINUTES:
        raise ValueError("فاصلهٔ زمانی بک‌آپ باید بین ۱۵ دقیقه تا ۷ روز باشد.")
    result["enabled"] = bool(result.get("enabled"))
    return result


def _normalize_backup_channel_id(value: str) -> str:
    """Accept a private channel post link and convert it to a Bot API chat ID."""
    raw = str(value or "").strip()
    if not raw:
        return ""

    candidate = raw if re.match(r"^[A-Za-z][A-Za-z0-9+.-]*://", raw) else "https://" + raw
    try:
        parsed = urllib.parse.urlsplit(candidate)
    except ValueError:
        parsed = None

    allowed_hosts = {"t.me", "www.t.me", "telegram.me", "www.telegram.me"}
    if parsed and parsed.hostname and parsed.hostname.lower() in allowed_hosts:
        invite_match = re.fullmatch(r"/\+([A-Za-z0-9_-]+)/*", parsed.path)
        if invite_match:
            raise ValueError(
                "لینک دعوت خصوصی (t.me/+) شناسهٔ کانال را در خود ندارد. "
                "از داخل کانال روی یکی از پست‌ها «Copy Link» بزن و لینک پست "
                "با قالب https://t.me/c/1234567890/8080 را وارد کن."
            )
        post_match = re.fullmatch(r"/c/([0-9]{5,})/[0-9]+/*", parsed.path)
        if post_match:
            return "-100" + post_match.group(1)

    return raw


def _valid_backup_channel_id(value: str) -> bool:
    return bool(
        re.fullmatch(r"@[A-Za-z0-9_]{5,32}", value)
        or re.fullmatch(r"-100[0-9]{5,}", value)
    )


def save_full_backup_telegram_config(form) -> dict:
    current = read_full_backup_telegram_config()
    submitted_token = str(form.get("bot_token", "") or "").strip()
    if form.get("clear_token") == "on":
        token = ""
    else:
        token = submitted_token or current["bot_token"]
    channel_id = _normalize_backup_channel_id(form.get("channel_id", ""))
    try:
        interval = int(str(form.get("interval_minutes", "60")).strip())
    except (TypeError, ValueError) as exc:
        raise ValueError("فاصلهٔ زمانی بک‌آپ باید عدد صحیح باشد.") from exc
    if not FULL_BACKUP_TELEGRAM_MIN_INTERVAL_MINUTES <= interval <= FULL_BACKUP_TELEGRAM_MAX_INTERVAL_MINUTES:
        raise ValueError("فاصلهٔ زمانی بک‌آپ باید بین ۱۵ دقیقه تا ۷ روز باشد.")
    if token and not re.fullmatch(r"[0-9]{6,}:[A-Za-z0-9_-]{20,}", token):
        raise ValueError("توکن ربات بک‌آپ معتبر نیست.")
    if channel_id and not _valid_backup_channel_id(channel_id):
        raise ValueError(
            "مقصد باید @Channel، شناسهٔ عددی -100... یا لینک یک پست خصوصی "
            "به شکل https://t.me/c/1234567890/8080 باشد؛ لینک دعوت t.me/+ کافی نیست."
        )
    enabled = form.get("enabled") == "on"
    if enabled and (not token or not channel_id):
        raise ValueError("برای فعال‌کردن زمان‌بندی، توکن ربات و شناسهٔ کانال را وارد کن.")

    values = {
        "bot_token": token,
        "channel_id": channel_id,
        "interval_minutes": interval,
        "enabled": enabled,
    }
    path = FULL_BACKUP_TELEGRAM_CONFIG_PATH
    if path.is_symlink():
        raise ValueError("فایل تنظیمات ربات بک‌آپ نباید پیوند نمادین باشد.")
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=".full-backup-telegram-", dir=str(DATA_DIR))
    temp_path = Path(temp_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(values, stream, ensure_ascii=False, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_path, path)
        os.chmod(path, 0o600)
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        temp_path.unlink(missing_ok=True)
        raise

    state_set("full_backup_manual_requested", False)
    state_set(
        "full_backup_next_run_epoch",
        time.time() + interval * 60 if enabled else None,
    )
    state_set("full_backup_last_error", "")
    return values


def full_backup_telegram_summary() -> dict:
    config = read_full_backup_telegram_config()
    next_epoch = state_get("full_backup_next_run_epoch")
    try:
        next_run = datetime.fromtimestamp(float(next_epoch)).strftime("%Y-%m-%d %H:%M:%S") if next_epoch else ""
    except (TypeError, ValueError, OSError, OverflowError):
        next_run = ""
    return {
        "token_saved": bool(config["bot_token"]),
        "channel_id": config["channel_id"],
        "interval_minutes": config["interval_minutes"],
        "enabled": config["enabled"],
        "last_sent_at": state_get("full_backup_last_sent_at", ""),
        "last_error": state_get("full_backup_last_error", ""),
        "next_run": next_run,
        "queued": bool(state_get("full_backup_manual_requested", False)),
    }


def _full_backup_bytes() -> bytes:
    if USER_BOT_DB_PATH.is_symlink():
        raise FullBackupError("مسیر دیتابیس ربات کاربران نباید پیوند نمادین باشد.")
    if not USER_BOT_DB_PATH.is_file():
        UserBotDatabase(USER_BOT_DB_PATH).initialize()
    return create_full_backup(
        manager_db_path=DB_PATH,
        user_bot_db_path=USER_BOT_DB_PATH,
        user_bot_config_path=USER_BOT_CONFIG_PATH,
        environment=full_backup_environment(),
    )


def send_full_backup_to_telegram() -> dict:
    config = read_full_backup_telegram_config()
    if not config["bot_token"] or not config["channel_id"]:
        raise ValueError("ابتدا توکن ربات اختصاصی بک‌آپ و شناسهٔ کانال را ذخیره کن.")
    payload = _full_backup_bytes()
    if len(payload) > FULL_BACKUP_TELEGRAM_MAX_BYTES:
        raise FullBackupError(
            "حجم ZIP از سقف ۵۰ مگابایت ارسال فایل با Bot API تلگرام بیشتر است؛ "
            "بک‌آپ ساخته شد اما ارسال نشد."
        )

    filename = "iranstock-full-backup-" + datetime.now().strftime("%Y%m%d-%H%M%S") + ".zip"
    caption = (
        "🛡 بک‌آپ کامل پنل دیده‌بان بورس ایران\n"
        f"زمان ساخت: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n"
        f"حجم فایل: {len(payload) / (1024 * 1024):.2f} MB"
    )
    proxy_pool = get_panel_telegram_proxy_pool()
    api = None
    try:
        api = TelegramBotAPI(
            config["bot_token"],
            proxy_pool=proxy_pool,
            timeout=(15, 300),
        )
        result = api.send_document(
            config["channel_id"],
            filename,
            payload,
            caption=caption,
        )
        message = result if isinstance(result, dict) else {}
        return {
            "filename": filename,
            "size_bytes": len(payload),
            "message_id": message.get("message_id"),
        }
    finally:
        if api is not None:
            api.close()


def verify_full_backup_telegram_config() -> None:
    config = read_full_backup_telegram_config()
    if not config["bot_token"] or not config["channel_id"]:
        raise ValueError("ابتدا توکن ربات بک‌آپ و شناسهٔ کانال را ذخیره کن.")
    proxy_pool = get_panel_telegram_proxy_pool()
    api = None
    try:
        api = TelegramBotAPI(
            config["bot_token"],
            proxy_pool=proxy_pool,
            timeout=(10, 30),
        )
        identity = api.get_me()
        if not isinstance(identity, dict) or not identity.get("id") or not identity.get("is_bot"):
            raise RuntimeError("توکن واردشده متعلق به ربات معتبر نیست.")
        member = api.get_chat_member(config["channel_id"], int(identity["id"]))
        status = str((member or {}).get("status", "")).lower()
        if status not in {"creator", "administrator"}:
            raise RuntimeError("ربات در کانال مقصد مدیر نیست؛ دسترسی Administrator بده.")
        if status == "administrator" and (member or {}).get("can_post_messages") is False:
            raise RuntimeError("ربات مدیر است اما اجازهٔ انتشار پیام در کانال را ندارد.")
        api.call(
            "sendMessage",
            {
                "chat_id": config["channel_id"],
                "text": "✅ اتصال ربات اختصاصی بک‌آپ به کانال مقصد تأیید شد.",
            },
        )
    finally:
        if api is not None:
            api.close()




def read_alert_telegram_config() -> dict:
    defaults = {"bot_token": "", "chat_id": "", "enabled": False}
    path = ALERT_TELEGRAM_CONFIG_PATH
    if path.is_symlink():
        raise ValueError("فایل تنظیمات ربات هشدار نباید پیوند نمادین باشد.")
    if not path.exists():
        return defaults
    if not path.is_file() or path.stat().st_size > 16 * 1024:
        raise ValueError("فایل تنظیمات ربات هشدار معتبر نیست.")
    try:
        stored = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("خواندن تنظیمات ربات هشدار ناموفق بود.") from exc
    if not isinstance(stored, dict) or set(stored) - set(defaults):
        raise ValueError("ساختار تنظیمات ربات هشدار معتبر نیست.")
    result = dict(defaults)
    result.update(stored)
    result["bot_token"] = str(result.get("bot_token") or "").strip()
    result["chat_id"] = str(result.get("chat_id") or "").strip()
    result["enabled"] = bool(result.get("enabled"))
    return result


def _valid_alert_chat_id(value: str) -> bool:
    return bool(re.fullmatch(r"-?[0-9]{5,}", value) or re.fullmatch(r"@[A-Za-z0-9_]{5,32}", value))


def save_alert_telegram_config(form) -> dict:
    current = read_alert_telegram_config()
    submitted = str(form.get("bot_token", "") or "").strip()
    token = "" if form.get("clear_token") == "on" else (submitted or current["bot_token"])
    chat_id = str(form.get("chat_id", "") or "").strip()
    enabled = form.get("enabled") == "on"
    if token and not re.fullmatch(r"[0-9]{6,}:[A-Za-z0-9_-]{20,}", token):
        raise ValueError("توکن ربات هشدار معتبر نیست.")
    if chat_id and not _valid_alert_chat_id(chat_id):
        raise ValueError("شناسه مقصد باید عددی یا به شکل @ChannelUsername باشد.")
    if enabled and (not token or not chat_id):
        raise ValueError("برای فعال‌کردن هشدارها، توکن ربات و شناسه مقصد لازم است.")
    if token:
        existing = [get_settings().get("telegram_token", "")]
        try:
            existing.append(read_user_bot_configuration(USER_BOT_CONFIG_PATH)["token"])
        except Exception:
            pass
        try:
            existing.append(read_full_backup_telegram_config()["bot_token"])
        except Exception:
            pass
        if any(value and hmac.compare_digest(token, str(value)) for value in existing):
            raise ValueError("توکن هشدار باید از ربات مدیر، کاربران و بک‌آپ مستقل باشد.")
    values = {"bot_token": token, "chat_id": chat_id, "enabled": enabled}
    path = ALERT_TELEGRAM_CONFIG_PATH
    if path.is_symlink():
        raise ValueError("فایل تنظیمات ربات هشدار نباید پیوند نمادین باشد.")
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=".alerts-telegram-", dir=str(DATA_DIR))
    temp_path = Path(temp_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(values, stream, ensure_ascii=False, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_path, path)
        os.chmod(path, 0o600)
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        temp_path.unlink(missing_ok=True)
        raise
    return values


def alert_telegram_summary() -> dict:
    config = read_alert_telegram_config()
    with db_connect() as con:
        pending = int(con.execute("SELECT COUNT(*) FROM alert_outbox WHERE status='pending'").fetchone()[0])
        last = con.execute(
            "SELECT created_at,status,last_error,title FROM alert_outbox ORDER BY id DESC LIMIT 1"
        ).fetchone()
    return {
        "token_saved": bool(config["bot_token"]),
        "chat_id": config["chat_id"],
        "enabled": config["enabled"],
        "pending_count": pending,
        "last_event_at": last["created_at"] if last else "",
        "last_event_status": last["status"] if last else "",
        "last_event_error": last["last_error"] if last else "",
        "last_event_title": last["title"] if last else "",
        "last_sent_at": state_get("alerts_last_sent_at", ""),
    }


def sanitize_alert_detail(value) -> str:
    text = str(value or "")
    text = re.sub(r"(?i)bot[0-9]{6,}:[A-Za-z0-9_-]{20,}", "bot[توکن مخفی]", text)
    text = re.sub(r"(?<![A-Za-z0-9_])[0-9]{6,}:[A-Za-z0-9_-]{20,}(?![A-Za-z0-9_])", "[توکن مخفی]", text)
    text = re.sub(
        r"(?i)(token|api[_-]?hash|password|secret|authorization)(\s*[=:]\s*)[^\s,;]+",
        r"\1\2[مخفی]", text,
    )
    text = re.sub(r"(?i)([a-z][a-z0-9+.-]*://)[^/\s@]+@", r"\1[اطلاعات ورود مخفی]@", text)
    text = re.sub(r"(?i)(/bot)[0-9]{6,}:[A-Za-z0-9_-]+", r"\1[توکن مخفی]", text)
    return text[:700]


_alert_state_lock = threading.RLock()


def _alert_state_key(event_key: str) -> str:
    return "alert_event_" + hashlib.sha256(str(event_key).encode("utf-8")).hexdigest()[:32]


def enqueue_alert_message(event_key: str, severity: str, title: str, detail: str = "") -> bool:
    config = read_alert_telegram_config()
    if not config["enabled"] or not config["bot_token"] or not config["chat_id"]:
        return False
    with db_connect() as con:
        con.execute(
            """INSERT INTO alert_outbox
               (created_at,event_key,severity,title,detail,status,attempts,next_attempt)
               VALUES(?,?,?,?,?,'pending',0,?)""",
            (
                datetime.now().isoformat(timespec="seconds"), str(event_key)[:160],
                str(severity or "ERROR")[:16].upper(),
                sanitize_alert_detail(title)[:180], sanitize_alert_detail(detail), time.time(),
            ),
        )
        con.execute("DELETE FROM alert_outbox WHERE status='sent' AND sent_at < datetime('now','-30 days')")
    return True


def report_alert(event_key: str, title: str, detail: str = "", severity: str = "ERROR") -> None:
    try:
        config = read_alert_telegram_config()
        if not config["enabled"]:
            return
        now = time.time()
        key = _alert_state_key(event_key)
        with _alert_state_lock:
            previous = state_get(key, {}) or {}
            active = bool(previous.get("active"))
            count = int(previous.get("count", 0) or 0) + 1 if active else 1
            last_notified = float(previous.get("last_notified_epoch", 0) or 0) if active else 0.0
            should_notify = (not active) or (now - last_notified >= ALERT_TELEGRAM_COOLDOWN_SECONDS)
            state = {
                "active": True,
                "first_seen_epoch": float(previous.get("first_seen_epoch", now) or now) if active else now,
                "last_seen_epoch": now,
                "last_notified_epoch": last_notified,
                "count": count,
                "title": sanitize_alert_detail(title)[:180],
                "detail": sanitize_alert_detail(detail),
            }
            if should_notify:
                suffix = f"\nتکرار از آخرین هشدار: {count} بار" if count > 1 else ""
                if enqueue_alert_message(str(event_key), severity, state["title"], state["detail"] + suffix):
                    state["last_notified_epoch"] = now
            state_set(key, state)
    except Exception as exc:
        app.logger.warning("Could not queue alert (type=%s)", type(exc).__name__)


def resolve_alert(event_key: str, title: str = "") -> None:
    try:
        config = read_alert_telegram_config()
        if not config["enabled"]:
            return
        key = _alert_state_key(event_key)
        with _alert_state_lock:
            previous = state_get(key, {}) or {}
            if not previous.get("active"):
                return
            now = time.time()
            first = float(previous.get("first_seen_epoch", now) or now)
            detail = (
                f"رخداد برطرف شد. تعداد دفعات ثبت‌شده: {int(previous.get('count', 1) or 1)}. "
                f"مدت وضعیت: {max(0, int(now-first)) // 60} دقیقه."
            )
            enqueue_alert_message(
                str(event_key) + ".recovered", "RECOVERY",
                title or ("رفع مشکل: " + str(previous.get("title", "رخداد"))), detail,
            )
            previous.update({"active": False, "resolved_epoch": now})
            state_set(key, previous)
    except Exception as exc:
        app.logger.warning("Could not queue alert recovery (type=%s)", type(exc).__name__)


def send_alert_test_message() -> None:
    config = read_alert_telegram_config()
    if not config["bot_token"] or not config["chat_id"]:
        raise ValueError("ابتدا توکن ربات هشدار و شناسه مقصد را ذخیره کن.")
    # Token/recipient are alert-specific; network transport is inherited from panel settings.
    settings = get_settings()
    settings["telegram_token"] = config["bot_token"]
    send_telegram_batch(settings, config["chat_id"], [
        "✅ اتصال ربات هشدار پنل برقرار شد. پراکسی از تنظیمات عمومی پنل استفاده می‌شود."
    ])


class AlertOutboxWorker:
    def __init__(self):
        self.stop_event = threading.Event()
        self.thread = None
        self.lock = threading.Lock()
        self.last_user_bot_check = 0.0
        self.last_service_check = 0.0

    def start(self):
        with self.lock:
            if self.thread and self.thread.is_alive():
                return False
            self.stop_event.clear()
            self.thread = threading.Thread(target=self.run, name="iranstock-alert-dispatcher", daemon=True)
            self.thread.start()
            return True

    def run(self):
        while not self.stop_event.is_set():
            try:
                self.check_user_bot_logs()
                self.check_user_bot_service()
                self.deliver_one()
            except Exception as exc:
                app.logger.warning("Alert dispatcher cycle failed (type=%s)", type(exc).__name__)
            self.stop_event.wait(5)

    def check_user_bot_logs(self):
        if time.time() - self.last_user_bot_check < 15:
            return
        self.last_user_bot_check = time.time()
        if not USER_BOT_DB_PATH.is_file() or USER_BOT_DB_PATH.is_symlink():
            return
        con = sqlite3.connect(str(USER_BOT_DB_PATH), timeout=3)
        con.row_factory = sqlite3.Row
        try:
            cursor = state_get("alerts_user_bot_log_cursor", None)
            if cursor is None:
                maximum = con.execute("SELECT COALESCE(MAX(id),0) FROM user_bot_logs").fetchone()[0]
                state_set("alerts_user_bot_log_cursor", int(maximum or 0))
                return
            rows = con.execute(
                """SELECT id,timestamp,level,component,event,result,user_ref_masked,details_json
                   FROM user_bot_logs WHERE id>? ORDER BY id LIMIT 250""",
                (int(cursor),),
            ).fetchall()
        except sqlite3.Error:
            return
        finally:
            con.close()
        if not rows:
            return
        for row in rows:
            if str(row["level"]).upper() not in {"ERROR", "CRITICAL"}:
                continue
            try:
                details = json.loads(row["details_json"] or "{}")
            except (TypeError, ValueError):
                details = {}
            context = {
                "component": row["component"], "event": row["event"], "result": row["result"],
                "user": row["user_ref_masked"], "details": details, "timestamp": row["timestamp"],
            }
            event_key = "userbot." + str(row["component"]) + "." + str(row["event"])
            report_alert(
                event_key,
                "خطای ربات کاربران: " + str(row["component"]) + " / " + str(row["event"]),
                json.dumps(context, ensure_ascii=False, sort_keys=True),
                str(row["level"]).upper(),
            )
        state_set("alerts_user_bot_log_cursor", int(rows[-1]["id"]))

    def check_user_bot_service(self):
        if time.time() - self.last_service_check < 30:
            return
        self.last_service_check = time.time()
        expected = state_get("alerts_user_bot_expected_running", None)
        if expected is None:
            status = user_bot_service_status()
            expected = bool(status.get("active"))
            state_set("alerts_user_bot_expected_running", expected)
            state_set("alerts_user_bot_expected_since", time.time() - 120 if expected else time.time())
        if not expected:
            return
        status = user_bot_service_status()
        if status.get("active"):
            resolve_alert("userbot.service", "سرویس ربات کاربران دوباره فعال شد.")
            state_set("alerts_user_bot_expected_since", time.time())
            return
        since = float(state_get("alerts_user_bot_expected_since", time.time()) or time.time())
        if time.time() - since >= 120:
            report_alert(
                "userbot.service", "سرویس ربات کاربران متوقف یا غیر‌فعال شده است.",
                "وضعیت systemd: " + str(status.get("active_state", "نامشخص")), "CRITICAL",
            )

    def deliver_one(self):
        config = read_alert_telegram_config()
        if not config["enabled"] or not config["bot_token"] or not config["chat_id"]:
            return
        with db_connect() as con:
            row = con.execute(
                """SELECT * FROM alert_outbox
                   WHERE status='pending' AND next_attempt<=? ORDER BY id LIMIT 1""",
                (time.time(),),
            ).fetchone()
        if not row:
            return
        settings = get_settings()
        # Shared global proxy and MTProxy options are reused here, never a separate alert proxy.
        settings["telegram_token"] = config["bot_token"]
        labels = {"CRITICAL": "بحرانی", "ERROR": "خطا", "WARNING": "هشدار", "RECOVERY": "رفع مشکل"}
        message = (
            "🚨 هشدار دیده‌بان بورس ایران\n"
            f"سطح: {labels.get(row['severity'], row['severity'])}\n"
            f"رویداد: {row['title']}\n"
            f"زمان: {row['created_at']}\n"
        )
        if row["detail"]:
            message += "\nجزئیات:\n" + str(row["detail"])
        try:
            send_telegram_batch(settings, config["chat_id"], [message[:3900]])
            with db_connect() as con:
                con.execute(
                    "UPDATE alert_outbox SET status='sent',sent_at=?,last_error='' WHERE id=?",
                    (datetime.now().isoformat(timespec="seconds"), row["id"]),
                )
            state_set("alerts_last_sent_at", datetime.now().isoformat(timespec="seconds"))
        except Exception as exc:
            attempts = int(row["attempts"]) + 1
            delay = min(ALERT_TELEGRAM_MAX_RETRY_SECONDS, 15 * (2 ** min(attempts, 7)))
            with db_connect() as con:
                con.execute(
                    "UPDATE alert_outbox SET attempts=?,next_attempt=?,last_error=? WHERE id=?",
                    (attempts, time.time() + delay, type(exc).__name__, row["id"]),
                )
            app.logger.warning(
                "Telegram alert delivery failed (type=%s; retry_seconds=%s)",
                type(exc).__name__, delay,
            )


alert_outbox_worker = AlertOutboxWorker()


@bp.route("/alerts")
@login_required
def alerts_page():
    return render_template(
        "alerts.html", csrf=csrf_token(), panel_path=PANEL_PATH,
        config=alert_telegram_summary(),
    )


@bp.route("/alerts/save", methods=["POST"])
@login_required
def alerts_save():
    try:
        save_alert_telegram_config(request.form)
        flash("تنظیمات ربات هشدار ذخیره شد.", "success")
    except Exception as exc:
        app.logger.warning("Alert-bot settings save failed (type=%s)", type(exc).__name__)
        flash("ذخیره تنظیمات ربات هشدار ناموفق بود: " + str(exc), "error")
    return redirect(url_for("panel.alerts_page"))


@bp.route("/alerts/test", methods=["POST"])
@login_required
def alerts_test():
    try:
        send_alert_test_message()
        flash("پیام آزمایشی با موفقیت ارسال شد؛ ربات از پراکسی عمومی پنل استفاده کرد.", "success")
    except Exception as exc:
        app.logger.warning("Alert-bot test failed (type=%s)", type(exc).__name__)
        flash("ارسال آزمایشی ناموفق بود: " + sanitize_alert_detail(exc), "error")
    return redirect(url_for("panel.alerts_page"))


class FullBackupTelegramScheduler:
    """Run scheduled and manually requested full backups in the panel process."""

    def __init__(self):
        self.stop_event = threading.Event()
        self.thread = None
        self.lock = threading.Lock()

    def start(self):
        with self.lock:
            if self.thread and self.thread.is_alive():
                return False
            self.stop_event.clear()
            self.thread = threading.Thread(
                target=self.run,
                name="iranstock-full-backup-scheduler",
                daemon=True,
            )
            self.thread.start()
            return True

    def run(self):
        while not self.stop_event.wait(5):
            try:
                config = read_full_backup_telegram_config()
                manual = bool(state_get("full_backup_manual_requested", False))
                if not manual and not config["enabled"]:
                    continue
                now = time.time()
                next_epoch = state_get("full_backup_next_run_epoch")
                if not manual:
                    if not next_epoch:
                        state_set(
                            "full_backup_next_run_epoch",
                            now + config["interval_minutes"] * 60,
                        )
                        continue
                    try:
                        due = now >= float(next_epoch)
                    except (TypeError, ValueError):
                        due = False
                    if not due:
                        continue
                if not full_backup_delivery_lock.acquire(blocking=False):
                    continue
                try:
                    if manual:
                        state_set("full_backup_manual_requested", False)
                    result = send_full_backup_to_telegram()
                    state_set(
                        "full_backup_last_sent_at",
                        datetime.now().isoformat(timespec="seconds"),
                    )
                    state_set("full_backup_last_error", "")
                    resolve_alert("panel.full_backup.telegram", "ارسال بک‌آپ کامل دوباره موفق شد.")
                    state_set("full_backup_last_size_bytes", result["size_bytes"])
                    app.logger.info(
                        "Full backup sent to configured Telegram channel "
                        "(size_bytes=%s, message_id=%s)",
                        result["size_bytes"],
                        result["message_id"],
                    )
                except Exception as exc:
                    if isinstance(exc, (FullBackupError, TelegramProxyError, TelegramAPIError, ValueError)):
                        error_text = str(exc)
                        if isinstance(exc, TelegramAPIError):
                            error_text = exc.description
                    else:
                        error_text = "خطای داخلی " + type(exc).__name__
                    state_set("full_backup_last_error", error_text[:500])
                    report_alert("panel.full_backup.telegram", "ارسال زمان‌بندی‌شده بک‌آپ کامل ناموفق است.",
                                 f"نوع خطا: {type(exc).__name__}\nجزئیات: {sanitize_alert_detail(error_text)}")
                    app.logger.warning(
                        "Scheduled full backup failed (error_type=%s)",
                        type(exc).__name__,
                    )
                finally:
                    if config["enabled"]:
                        state_set(
                            "full_backup_next_run_epoch",
                            time.time() + config["interval_minutes"] * 60,
                        )
                    else:
                        state_set("full_backup_next_run_epoch", None)
                    full_backup_delivery_lock.release()
            except Exception as exc:
                app.logger.warning(
                    "Full backup scheduler cycle failed (error_type=%s)",
                    type(exc).__name__,
                )


full_backup_delivery_lock = threading.Lock()
full_backup_telegram_scheduler = FullBackupTelegramScheduler()


def full_backup_apply_command() -> str:
    """Return a root command only when every validated staging file is present."""
    stage_manager = FULL_BACKUP_RESTORE_DIR / "restore-manager.sqlite3"
    stage_user_bot = FULL_BACKUP_RESTORE_DIR / "restore-user-bot.sqlite3"
    stage_config = FULL_BACKUP_RESTORE_DIR / "restore-user-bot.env"
    stage_environment = FULL_BACKUP_RESTORE_DIR / "iranstock-watcher.env"
    staged = (stage_manager, stage_user_bot, stage_config, stage_environment)
    if FULL_BACKUP_RESTORE_DIR.is_symlink() or not FULL_BACKUP_RESTORE_DIR.is_dir():
        return ""
    if any(path.is_symlink() or not path.is_file() for path in staged):
        return ""
    commands = [
        ["sudo", "systemctl", "stop", "iranstock-watcher.service"],
        ["sudo", "rm", "-f", "--", str(DB_PATH) + "-wal", str(DB_PATH) + "-shm",
         str(USER_BOT_DB_PATH) + "-wal", str(USER_BOT_DB_PATH) + "-shm"],
        ["sudo", "install", "-o", "iranstock", "-g", "iranstock", "-m", "0600",
         str(stage_manager), str(DB_PATH)],
        ["sudo", "install", "-o", "iranstock", "-g", "iranstock", "-m", "0600",
         str(stage_user_bot), str(USER_BOT_DB_PATH)],
        ["sudo", "install", "-o", "iranstock", "-g", "iranstock", "-m", "0600",
         str(stage_config), str(USER_BOT_CONFIG_PATH)],
        ["sudo", "install", "-o", "root", "-g", "root", "-m", "0600",
         str(stage_environment), "/etc/iranstock-watcher.env"],
        ["sudo", "systemctl", "start", "iranstock-watcher.service"],
        ["sudo", "rm", "-f", "--", str(stage_manager), str(stage_user_bot),
         str(stage_config), str(stage_environment)],
    ]
    return " && \n".join(
        " ".join(shlex.quote(part) for part in command)
        for command in commands
    )


def brsapi_observer_connection_test() -> dict:
    """Perform one safe, secret-free test request to the observer-message API."""
    config = read_api_provider_settings()
    api_key = config.get("brsapi_observer_api_key", "")
    if not api_key:
        raise ApiProviderConfigurationError(
            "ابتدا کلید مستقل API پیام ناظر BrsApi را ذخیره کن."
        )
    messages = fetch_brsapi_observer_messages(api_key)
    first = messages[0] if messages else {}
    return {
        "message_count": len(messages),
        "first_message_fields": sorted(first.keys()) if isinstance(first, dict) else [],
        "first_message_id": str(first.get("id", ""))[:40] if isinstance(first, dict) else "",
    }


def brsapi_connection_test() -> dict:
    """Perform exactly one BrsApi request and return secret-free account metadata."""
    config = read_api_provider_settings()
    api_key = config.get("brsapi_api_key", "")
    if not api_key:
        raise ApiProviderConfigurationError("ابتدا کلید BrsApi را ذخیره کن.")
    try:
        with brsapi_request_slot():
            response = requests.get(
                BRsAPI_CODAL_URL,
                params={"key": api_key, "page": 1, "date_field": "date_publish"},
                timeout=15,
                headers={"Accept": "application/json"},
            )
    except requests.RequestException as exc:
        raise RuntimeError("ارتباط با BrsApi برقرار نشد (" + type(exc).__name__ + ").") from None
    try:
        payload = response.json()
    except ValueError:
        raise RuntimeError("پاسخ BrsApi از نوع JSON معتبر نبود؛ وضعیت اشتراک یا دسترسی را بررسی کن.") from None
    if not isinstance(payload, dict):
        raise RuntimeError("ساختار پاسخ BrsApi معتبر نیست.")
    status = str(payload.get("status", ""))
    successful = payload.get("successful") is True
    if response.status_code != 200 or not successful or status not in {"success", "no_data"}:
        safe_status = status or "unknown"
        safe_http = int(response.status_code)
        messages = {
            "unauthorized": "کلید یا دسترسی BrsApi معتبر نیست.",
            "payment_required": "سهمیه یا دسترسی اشتراک BrsApi کافی نیست.",
            "rate_limit": "محدودیت درخواست BrsApi فعال شده است.",
            "invalid_param": "پارامتر آزمایش اتصال توسط BrsApi پذیرفته نشد.",
        }
        raise RuntimeError(messages.get(
            safe_status, f"BrsApi پاسخ موفق نداد (HTTP {safe_http}، وضعیت {safe_status})."
        ))
    account = payload.get("account") if isinstance(payload.get("account"), dict) else {}
    return {
        "status": status,
        "count_announcement": int(payload.get("count_announcement", 0) or 0),
        "count_page": int(payload.get("count_page", 0) or 0),
        "usage_today": account.get("usage_today"),
        "usage_today_limit": account.get("usage_today_limit"),
        "usage_5min": account.get("usage_5min"),
        "usage_5min_limit": account.get("usage_5min_limit"),
    }


@bp.route("/api-providers")
@login_required
def api_providers_page():
    values = read_api_provider_settings()
    return render_template(
        "api_providers.html",
        csrf=csrf_token(),
        panel_path=PANEL_PATH,
        config=public_api_provider_settings(values),
    )


@bp.route("/api-providers/save", methods=["POST"])
@login_required
def api_providers_save():
    try:
        provider_ids = (
            "brsapi_codal",
            "codal_search",
            "tsetmc_prepared_symbol",
            "tsetmc_prepared_global",
        )
        priorities = {}
        for provider_id in provider_ids:
            raw = request.form.get("priority_" + provider_id, "").strip()
            priority = int(raw)
            if priority not in {1, 2, 3, 4}:
                raise ApiProviderConfigurationError("اولویت هر منبع باید بین ۱ تا ۴ باشد.")
            priorities[provider_id] = priority
        if sorted(priorities.values()) != [1, 2, 3, 4]:
            raise ApiProviderConfigurationError("اولویت‌ها نباید تکراری باشند و باید از ۱ تا ۴ کامل شوند.")
        order = sorted(provider_ids, key=lambda provider_id: priorities[provider_id])
        enabled = [
            provider_id for provider_id in provider_ids
            if request.form.get("enabled_" + provider_id) == "on"
        ]
        save_api_provider_settings(
            codal_order=order,
            codal_enabled=enabled,
            brsapi_api_key=request.form.get("brsapi_api_key", ""),
            clear_brsapi_api_key=request.form.get("clear_brsapi_api_key") == "on",
            brsapi_observer_api_key=request.form.get("brsapi_observer_api_key", ""),
            clear_brsapi_observer_api_key=(
                request.form.get("clear_brsapi_observer_api_key") == "on"
            ),
            brsapi_pages_per_cycle=request.form.get("brsapi_pages_per_cycle", "10"),
        )
        flash("تنظیمات APIها ذخیره شد؛ کلید پیام ناظر در چرخهٔ بعدی هر دو جمع‌آورنده خوانده می‌شود.", "success")
    except ApiProviderConfigurationError as exc:
        flash(str(exc), "error")
    except (TypeError, ValueError):
        flash("اولویت‌ها باید عددی، یکتا و بین ۱ تا ۴ باشند.", "error")
    except Exception as exc:
        app.logger.warning("API-provider settings save failed (type=%s)", type(exc).__name__)
        flash("ذخیره تنظیمات APIها ناموفق بود.", "error")
    return redirect(url_for("panel.api_providers_page"))


@bp.route("/api-providers/test/brsapi-observer", methods=["POST"])
@login_required
def api_providers_test_brsapi_observer():
    try:
        result = brsapi_observer_connection_test()
        flash(
            "اتصال API پیام ناظر BrsApi موفق بود؛ "
            f"{result['message_count']} پیام دریافت شد. "
            f"فیلدهای نمونه: {', '.join(result['first_message_fields']) or 'بدون نمونه'}.",
            "success",
        )
    except Exception as exc:
        app.logger.warning(
            "BrsApi observer connection test failed (type=%s)", type(exc).__name__
        )
        flash("آزمایش API پیام ناظر BrsApi ناموفق بود: " + str(exc)[:300], "error")
    return redirect(url_for("panel.api_providers_page"))


@bp.route("/api-providers/test/brsapi", methods=["POST"])
@login_required
def api_providers_test_brsapi():
    try:
        result = brsapi_connection_test()
        today = (
            f"مصرف روزانه: {result['usage_today']}/{result['usage_today_limit']}"
            if result["usage_today"] is not None and result["usage_today_limit"] is not None
            else "سهمیه روزانه در پاسخ موجود نبود"
        )
        five_min = (
            f"مصرف پنج‌دقیقه‌ای: {result['usage_5min']}/{result['usage_5min_limit']}"
            if result["usage_5min"] is not None and result["usage_5min_limit"] is not None
            else "سهمیه پنج‌دقیقه‌ای در پاسخ موجود نبود"
        )
        flash(
            f"اتصال BrsApi موفق بود؛ {today} · {five_min}. "
            f"تعداد اطلاعیه‌های منطبق: {result['count_announcement']}.",
            "success",
        )
    except Exception as exc:
        app.logger.warning("BrsApi connection test failed (type=%s)", type(exc).__name__)
        flash("آزمایش BrsApi ناموفق بود: " + str(exc), "error")
    return redirect(url_for("panel.api_providers_page"))


@bp.route("/full-backup")
@login_required
def full_backup_page():
    return render_template(
        "full_backup.html",
        csrf=csrf_token(),
        panel_path=PANEL_PATH,
        recovery_env_path=str(FULL_BACKUP_RESTORE_DIR / "iranstock-watcher.env"),
        apply_command=full_backup_apply_command(),
        pre_restore_path=str(FULL_BACKUP_RESTORE_DIR / "pre-restore.zip"),
        telegram_config=full_backup_telegram_summary(),
    )


@bp.route("/full-backup/download")
@login_required
def full_backup_download():
    try:
        if USER_BOT_DB_PATH.is_symlink():
            raise FullBackupError("مسیر دیتابیس ربات کاربران نباید پیوند نمادین باشد.")
        if not USER_BOT_DB_PATH.is_file():
            UserBotDatabase(USER_BOT_DB_PATH).initialize()
        payload = create_full_backup(
            manager_db_path=DB_PATH,
            user_bot_db_path=USER_BOT_DB_PATH,
            user_bot_config_path=USER_BOT_CONFIG_PATH,
            environment=full_backup_environment(),
        )
    except FullBackupError as exc:
        flash(str(exc), "error")
        return redirect(url_for("panel.full_backup_page"))
    filename = "iranstock-full-backup-" + datetime.now().strftime("%Y%m%d-%H%M%S") + ".zip"
    response = send_file(
        io.BytesIO(payload),
        mimetype="application/zip",
        as_attachment=True,
        download_name=filename,
        max_age=0,
    )
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Pragma"] = "no-cache"
    return response



@bp.route("/full-backup/telegram/save", methods=["POST"])
@login_required
def full_backup_telegram_save():
    try:
        save_full_backup_telegram_config(request.form)
        flash("تنظیمات ربات بک‌آپ ذخیره شد؛ زمان‌بندی از فاصلهٔ انتخاب‌شده ادامه پیدا می‌کند.", "success")
    except Exception as exc:
        flash(str(exc), "error")
    return redirect(url_for("panel.full_backup_page"))


@bp.route("/full-backup/telegram/test", methods=["POST"])
@login_required
def full_backup_telegram_test():
    try:
        verify_full_backup_telegram_config()
        flash(
            "ربات با پراکسی اصلی پروژه به کانال وصل شد و پیام آزمایشی را با موفقیت فرستاد.",
            "success",
        )
    except (TelegramAPIError, TelegramProxyError, FullBackupError, ValueError, RuntimeError) as exc:
        detail = exc.description if isinstance(exc, TelegramAPIError) else str(exc)
        flash("آزمایش ربات بک‌آپ ناموفق بود: " + detail[:400], "error")
    except Exception as exc:
        app.logger.warning("Backup bot verification failed (error_type=%s)", type(exc).__name__)
        flash("آزمایش ربات بک‌آپ ناموفق بود؛ توکن، شناسهٔ کانال و دسترسی شبکه را بررسی کن.", "error")
    return redirect(url_for("panel.full_backup_page"))


@bp.route("/full-backup/telegram/send-now", methods=["POST"])
@login_required
def full_backup_telegram_send_now():
    try:
        config = read_full_backup_telegram_config()
        if not config["bot_token"] or not config["channel_id"]:
            raise ValueError("ابتدا توکن ربات بک‌آپ و شناسهٔ کانال را ذخیره کن.")
        state_set("full_backup_manual_requested", True)
        full_backup_telegram_scheduler.start()
        flash("درخواست ارسال فوری ثبت شد؛ نتیجه در همین بخش نمایش داده می‌شود.", "success")
    except Exception as exc:
        flash(str(exc), "error")
    return redirect(url_for("panel.full_backup_page"))


@bp.route("/full-backup/restore", methods=["POST"])
@login_required
def full_backup_restore():
    worker = get_worker()
    if worker.running:
        flash("برای بازیابی کامل، ابتدا پایشگر مدیر را از داشبورد متوقف کن.", "error")
        return redirect(url_for("panel.full_backup_page"))

    service = user_bot_service_status()
    if (
        not service.get("available")
        or service.get("active_state") != "inactive"
        or service.get("enabled_state") != "disabled"
    ):
        flash(
            "برای بازیابی کامل، سرویس ربات کاربران باید قابل بررسی، inactive و disabled باشد. "
            "ابتدا آن را متوقف و شروع خودکارش را غیرفعال کن.",
            "error",
        )
        return redirect(url_for("panel.full_backup_page"))

    uploaded = request.files.get("backup_file")
    if uploaded is None or not uploaded.filename:
        flash("فایل ZIP بک‌آپ کامل را انتخاب کن.", "error")
        return redirect(url_for("panel.full_backup_page"))
    if not uploaded.filename.lower().endswith(".zip"):
        flash("فقط فایل ZIP با پسوند zip پذیرفته می‌شود.", "error")
        return redirect(url_for("panel.full_backup_page"))
    raw_backup = uploaded.stream.read(MAX_BACKUP_BYTES + 1)
    if len(raw_backup) > MAX_BACKUP_BYTES:
        flash("حجم فایل بک‌آپ از حد مجاز ۲۵۶ مگابایت بیشتر است.", "error")
        return redirect(url_for("panel.full_backup_page"))

    try:
        if USER_BOT_DB_PATH.is_symlink():
            raise FullBackupError("مسیر دیتابیس ربات کاربران نباید پیوند نمادین باشد.")
        if not USER_BOT_DB_PATH.is_file():
            UserBotDatabase(USER_BOT_DB_PATH).initialize()
        result = restore_full_backup(
            raw_backup,
            manager_db_path=DB_PATH,
            user_bot_db_path=USER_BOT_DB_PATH,
            user_bot_config_path=USER_BOT_CONFIG_PATH,
            recovery_dir=FULL_BACKUP_RESTORE_DIR,
            current_environment=full_backup_environment(),
        )
        flash(
            "فایل‌های ZIP بازیابی با موفقیت بررسی و در مسیر staging آماده شدند؛ "
            "دیتابیس زنده هنوز تغییر نکرده است. پیش از اعمال، یک نسخهٔ ZIP از وضعیت فعلی مقصد نیز ذخیره شده است. "
            "برای اعمال نهایی، فرمان root که در همین صفحه نمایش داده می‌شود را از SSH اجرا کن. فرمان ابتدا پنل مدیر را متوقف می‌کند، "
            "فایل‌های دیتابیس و تنظیمات را نصب می‌کند و سپس فقط سرویس مدیر را دوباره راه می‌اندازد. "
            "سرویس ربات کاربران start یا enable نمی‌شود. پس از اعمال، کاربران ربات باید /start را برای تأیید عضویت بفرستند.",
            "success",
        )
    except FullBackupError as exc:
        flash(str(exc), "error")
    except Exception as exc:
        app.logger.warning("Full backup restore failed (%s)", type(exc).__name__)
        flash("بازیابی کامل ناموفق بود؛ وضعیت دیتابیس‌ها و مجوز مسیر مقصد را بررسی کن.", "error")
    return redirect(url_for("panel.full_backup_page"))


@bp.route("/user-bot/backup")
@login_required
def user_bot_backup_download():
    try:
        if not USER_BOT_DB_PATH.is_file():
            UserBotDatabase(USER_BOT_DB_PATH).initialize()
        payload = export_user_bot_backup(USER_BOT_DB_PATH)
    except UserBotBackupError as exc:
        abort(404, str(exc))
    filename = "iranstock-userbot-members-" + datetime.now().strftime("%Y%m%d-%H%M%S") + ".json"
    response = send_file(
        io.BytesIO(payload),
        mimetype="application/json",
        as_attachment=True,
        download_name=filename,
        max_age=0,
    )
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@bp.route("/user-bot/restore", methods=["POST"])
@login_required
def user_bot_restore():
    service = user_bot_service_status()
    if service.get("active_state") != "inactive":
        flash("برای جلوگیری از تداخل با صف و پردازش ربات، وضعیت سرویس باید دقیقاً inactive باشد؛ ابتدا ربات را متوقف کن و وضعیت را دوباره بررسی کن.", "error")
        return redirect(url_for("panel.user_bot_settings"))
    uploaded = request.files.get("backup_file")
    if uploaded is None or not uploaded.filename:
        flash("ابتدا فایل پشتیبان JSON را انتخاب کن.", "error")
        return redirect(url_for("panel.user_bot_settings"))
    if not uploaded.filename.lower().endswith(".json"):
        flash("فقط فایل پشتیبان با پسوند JSON پذیرفته می‌شود.", "error")
        return redirect(url_for("panel.user_bot_settings"))
    raw_backup = uploaded.stream.read(10 * 1024 * 1024 + 1)
    try:
        if len(raw_backup) > 10 * 1024 * 1024:
            raise UserBotBackupError("حجم فایل پشتیبان از حد مجاز ۱۰ مگابایت بیشتر است.")
        UserBotDatabase(USER_BOT_DB_PATH).initialize()
        result = restore_user_bot_backup(USER_BOT_DB_PATH, raw_backup)
        flash(
            f"بازیابی انجام شد: {result['users']} کاربر و {result['symbols']} انتخاب نماد. "
            "کاربران برای تأیید دوباره عضویت کانال باید /start را در ربات بفرستند؛ "
            "نمادهای انتخابی آن‌ها حفظ شده‌اند.",
            "success",
        )
    except UserBotBackupError as exc:
        flash(str(exc), "error")
    except Exception as exc:
        app.logger.warning("User-bot restore failed (%s)", type(exc).__name__)
        flash("بازیابی اطلاعات کاربران ناموفق بود؛ فایل و دیتابیس مقصد را بررسی کن.", "error")
    return redirect(url_for("panel.user_bot_settings"))


@bp.route("/user-bot/users")
@login_required
def user_bot_users():
    query = request.args.get("q", "").strip()[:80]
    overview = user_bot_user_overview(query)
    return render_template(
        "user_bot_users.html",
        csrf=csrf_token(),
        panel_path=PANEL_PATH,
        query=query,
        **overview,
    )


def user_bot_log_overview(level: str = "", component: str = "", query: str = "") -> dict:
    """Return a bounded, read-only view of user-bot component logs."""
    if not USER_BOT_DB_PATH.is_file():
        return {"available": False, "logs": [], "total_logs": 0}
    try:
        con = sqlite3.connect(str(USER_BOT_DB_PATH), timeout=5)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA query_only=ON")
        try:
            clauses = []
            values = []
            if level in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
                clauses.append("level=?")
                values.append(level)
            if component:
                clauses.append("component LIKE ?")
                values.append("%" + component[:80] + "%")
            if query:
                clauses.append(
                    "(event LIKE ? OR result LIKE ? OR correlation_id LIKE ? OR details_json LIKE ? OR user_ref_masked LIKE ?)"
                )
                needle = "%" + query[:100] + "%"
                values.extend([needle] * 5)
            where = " WHERE " + " AND ".join(clauses) if clauses else ""
            rows = con.execute(
                "SELECT timestamp,level,component,event,result,correlation_id,user_ref_masked,details_json "
                "FROM user_bot_logs" + where + " ORDER BY id DESC LIMIT 300",
                values,
            ).fetchall()
            count = con.execute("SELECT COUNT(*) FROM user_bot_logs").fetchone()[0]
        finally:
            con.close()
    except sqlite3.Error:
        app.logger.exception("Unable to read user-bot logs")
        return {"available": False, "logs": [], "total_logs": 0}

    logs = []
    for row in rows:
        item = dict(row)
        try:
            details = json.loads(item.pop("details_json") or "{}")
            item["details"] = json.dumps(details, ensure_ascii=False, sort_keys=True)
        except (TypeError, ValueError):
            item["details"] = "{}"
        logs.append(item)
    return {"available": True, "logs": logs, "total_logs": int(count)}


@bp.route("/user-bot/logs")
@login_required
def user_bot_logs():
    level = request.args.get("level", "").strip().upper()
    if level not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
        level = ""
    component = request.args.get("component", "").strip()[:80]
    query = request.args.get("q", "").strip()[:100]
    overview = user_bot_log_overview(level, component, query)
    return render_template(
        "user_bot_logs.html",
        panel_path=PANEL_PATH,
        level=level,
        component=component,
        query=query,
        **overview,
    )


def user_bot_manual_broadcast_overview() -> dict:
    """Read the current unverified-user target count and recent manual sends."""
    empty = {"unverified_count": 0, "broadcasts": [], "active": False}
    if USER_BOT_DB_PATH.is_symlink() or not USER_BOT_DB_PATH.is_file():
        return empty
    try:
        return UserBotDatabase(USER_BOT_DB_PATH).get_manual_broadcast_overview()
    except (OSError, sqlite3.Error, ValueError):
        app.logger.warning("Unable to read manual user-bot broadcast overview")
        return empty


def user_bot_delivery_statistics() -> dict:
    """Read send statistics exclusively from the independent user-bot database."""
    empty = {
        "timezone": "Asia/Tehran",
        "categories": {
            key: {
                "sent": 0, "failed": 0, "pending": 0,
                "today_sent": 0, "today_failed": 0,
            }
            for key in ("codal", "tsetmc", "tsetmc_state", "bot")
        },
        "total": {
            "sent": 0, "failed": 0, "pending": 0,
            "today_sent": 0, "today_failed": 0,
        },
    }
    if USER_BOT_DB_PATH.is_symlink() or not USER_BOT_DB_PATH.is_file():
        return empty
    try:
        return UserBotDatabase(USER_BOT_DB_PATH).get_delivery_statistics()
    except (OSError, sqlite3.Error, ValueError):
        app.logger.warning("Unable to read independent user-bot delivery statistics")
        return empty


@bp.route("/user-bot/settings", methods=["GET", "POST"])
@login_required
def user_bot_settings():
    if request.method == "POST":
        try:
            submitted_token = request.form.get("token", "").strip()
            clear_token = request.form.get("clear_token") == "on"
            if clear_token:
                effective_token = ""
            elif submitted_token:
                effective_token = submitted_token
            else:
                effective_token = read_user_bot_configuration(USER_BOT_CONFIG_PATH)["token"]
            if user_bot_token_conflicts_with_manager(effective_token):
                raise UserBotConfigurationError(
                    "توکن ربات کاربران باید با توکن ربات مدیر متفاوت باشد."
                )
            save_user_bot_configuration(
                USER_BOT_CONFIG_PATH,
                token=submitted_token,
                required_channel=request.form.get("required_channel", ""),
                join_url=request.form.get("join_url", ""),
                tsetmc_interval=request.form.get("tsetmc_interval", "45"),
                tsetmc_state_interval=request.form.get("tsetmc_state_interval", "60"),
                codal_interval=request.form.get("codal_interval", "180"),
                clear_token=clear_token,
                telegram_proxy=telegram_proxy_pool_text(get_settings()),
            )
            flash(
                "تنظیمات ربات در فایل مستقل و با دسترسی محدود ذخیره شد. برای اعمال تغییرات، سرویس را جداگانه راه‌اندازی مجدد کن.",
                "success",
            )
        except UserBotConfigurationError as exc:
            flash(str(exc), "error")
        except Exception as exc:
            app.logger.warning("User-bot config save failed (%s)", type(exc).__name__)
            flash("ذخیره تنظیمات ربات ناموفق بود.", "error")
        return redirect(url_for("panel.user_bot_settings"))

    return render_template(
        "user_bot_settings.html",
        csrf=csrf_token(),
        panel_path=PANEL_PATH,
        config=user_bot_configuration_summary(),
        service=user_bot_service_status(),
        statistics=user_bot_delivery_statistics(),
        manual_broadcast=user_bot_manual_broadcast_overview(),
    )


@bp.route("/user-bot/manual-broadcast", methods=["POST"])
@login_required
def user_bot_manual_broadcast():
    service = user_bot_service_status()
    if not service.get("active"):
        flash("برای ارسال دستی، ابتدا سرویس ربات کاربران را روشن کن.", "error")
        return redirect(url_for("panel.user_bot_settings"))
    if USER_BOT_DB_PATH.is_symlink() or not USER_BOT_DB_PATH.is_file():
        flash("دیتابیس ربات کاربران در دسترس نیست؛ ابتدا سرویس ربات را بررسی کن.", "error")
        return redirect(url_for("panel.user_bot_settings"))

    message = request.form.get("manual_message", "").strip()
    try:
        broadcast_id, target_count = UserBotDatabase(
            USER_BOT_DB_PATH
        ).create_manual_unverified_broadcast(message)
        if target_count <= 0 or broadcast_id is None:
            flash("در حال حاضر کاربری با وضعیت «عضویت تأیید نشده» برای ارسال وجود ندارد.", "error")
        else:
            flash(
                f"ارسال دستی شمارهٔ {broadcast_id} برای {target_count} کاربر در صف قرار گرفت؛ "
                "ربات پیام‌ها را به‌تدریج ارسال می‌کند. نتیجه در همین صفحه قابل پیگیری است.",
                "success",
            )
    except ValueError as exc:
        flash(str(exc), "error")
    except (OSError, sqlite3.Error, RuntimeError) as exc:
        app.logger.warning("Manual user-bot broadcast enqueue failed (%s)", type(exc).__name__)
        flash("ثبت ارسال دستی ناموفق بود؛ وضعیت دیتابیس ربات را بررسی کن.", "error")
    return redirect(url_for("panel.user_bot_settings"))


@bp.route("/user-bot/test", methods=["POST"])
@login_required
def user_bot_test():
    try:
        values = read_user_bot_configuration(USER_BOT_CONFIG_PATH)
        if user_bot_token_conflicts_with_manager(values["token"]):
            raise UserBotConfigurationError(
                "توکن ربات کاربران باید با توکن ربات مدیر متفاوت باشد."
            )
        if not public_user_bot_configuration(values)["ready"]:
            raise UserBotConfigurationError(
                "ابتدا تنظیمات ربات را کامل و ذخیره کن."
            )
        shared_routes = [
            parse_telegram_proxy(item)
            for item in parse_telegram_proxy_pool(telegram_proxy_pool_text(get_settings()))
        ]
        if any(route.get("kind") == "mtproto" for route in shared_routes):
            raise TelegramProxyError(
                "MTProxy مستقیم برای HTTP Bot API قابل استفاده نیست؛ "
                "برای ربات کاربران از HTTP/SOCKS5 یا VLESS استفاده کن."
            )
        proxy_pool = get_panel_telegram_proxy_pool()
        api = None
        try:
            api = TelegramBotAPI(values["token"], proxy_pool=proxy_pool)
            me = api.get_me()
            if not isinstance(me, dict) or not me.get("id") or not me.get("is_bot"):
                raise RuntimeError("Invalid bot identity.")
            membership = api.get_chat_member(
                values["required_channel"], int(me["id"])
            )
            status = str((membership or {}).get("status", "")).lower()
            if status not in {"creator", "administrator"}:
                flash(
                    "توکن معتبر است، اما ربات مدیر کانال اجباری نیست. دسترسی Administrator به ربات بده.",
                    "error",
                )
            else:
                username = str(me.get("username") or "").strip()
                suffix = f" (@{username})" if username else ""
                flash(
                    "اتصال Bot API برقرار است و پراکسی مشترک و دسترسی Administrator کانال تأیید شد." + suffix,
                    "success",
                )
        finally:
            if api is not None:
                api.close()
    except (UserBotConfigurationError, TelegramProxyError) as exc:
        flash(str(exc), "error")
    except Exception as exc:
        app.logger.warning("User-bot API verification failed (%s)", type(exc).__name__)
        flash(
            "بررسی اتصال ناموفق بود؛ توکن ربات، دسترسی شبکه و مدیر بودن ربات در کانال را بررسی کن.",
            "error",
        )
    return redirect(url_for("panel.user_bot_settings"))


@bp.route("/user-bot/service/<action>", methods=["POST"])
@login_required
def user_bot_service(action):
    if action not in {"start", "stop", "restart", "enable", "disable"}:
        abort(404)
    try:
        run_user_bot_service_action(action)
        labels = {
            "start": "شروع",
            "stop": "توقف",
            "restart": "راه‌اندازی مجدد",
            "enable": "فعال‌سازی شروع خودکار",
            "disable": "غیرفعال‌سازی شروع خودکار",
        }
        flash(f"درخواست «{labels[action]}» برای سرویس مستقل ربات اجرا شد.", "success")
        state_set("alerts_user_bot_expected_running", action in {"start", "restart"})
        state_set("alerts_user_bot_expected_since", time.time())
        if action in {"start", "restart", "enable"}:
            resolve_alert("userbot.service", "درخواست راه‌اندازی ربات کاربران انجام شد.")
    except (UserBotConfigurationError, ValueError) as exc:
        flash(str(exc), "error")
    except Exception as exc:
        report_alert("userbot.service_control", "عملیات مدیریت سرویس ربات کاربران ناموفق است.",
                     f"عملیات: {action}\nنوع خطا: {type(exc).__name__}")
        app.logger.warning(
            "User-bot service action failed (action=%s, type=%s)",
            action,
            type(exc).__name__,
        )
        flash("عملیات سرویس انجام نشد؛ وضعیت systemd و مجوزهای نصب را بررسی کن.", "error")
    return redirect(url_for("panel.user_bot_settings"))


@bp.route("/api/jalali-calendar")
@login_required
def jalali_calendar():
    try:
        year = int(request.args.get("year", ""))
        month = int(request.args.get("month", ""))
        return jsonify(jalali_calendar_data(year, month))
    except (TypeError, ValueError) as exc:
        return jsonify({"error": str(exc) or "ماه شمسی نامعتبر است."}), 400


@bp.route("/api/symbol-search")
@login_required
def symbol_search():
    q = request.args.get("q", "").strip()
    if len(q) < 2:
        return jsonify([])
    try:
        return jsonify(search_symbols(q))
    except Exception as exc:
        return jsonify({"error": str(exc)}), 502


@bp.route("/watchlist/add", methods=["POST"])
@login_required
def watchlist_add():
    code = request.form.get("ins_code", "").strip()
    symbol = request.form.get("symbol", "").strip()
    name = request.form.get("name", "").strip()
    flow = request.form.get("flow", "").strip()
    if not code or not symbol:
        flash("ابتدا نماد را از نتایج جست‌وجو انتخاب کن.", "error")
    else:
        with db_connect() as con:
            con.execute(
                "INSERT OR IGNORE INTO watchlist(ins_code,symbol,name,flow,added_at) VALUES(?,?,?,?,?)",
                (code, symbol, name, flow, datetime.now().isoformat(timespec="seconds")),
            )
        flash(f"نماد {symbol} به فهرست اضافه شد.", "success")
    return redirect(url_for("panel.dashboard"))


@bp.route("/watchlist/delete", methods=["POST"])
@login_required
def watchlist_delete():
    code = request.form.get("ins_code", "")
    with db_connect() as con:
        con.execute("DELETE FROM watchlist WHERE ins_code=?", (code,))
    flash("نماد حذف شد.", "success")
    return redirect(url_for("panel.dashboard"))


@bp.route("/start", methods=["POST"])
@login_required
def start_monitor():
    if not get_watchlist():
        flash("ابتدا حداقل یک نماد به فهرست پایش اضافه کن.", "error")
    else:
        state_set("monitor_enabled", True)
        get_worker().start()
        flash("پایش TSETMC و کدال آغاز شد؛ پس از راه‌اندازی مجدد سرور هم ادامه پیدا می‌کند.", "success")
    return redirect(url_for("panel.dashboard"))


@bp.route("/stop", methods=["POST"])
@login_required
def stop_monitor():
    state_set("monitor_enabled", False)
    get_worker().stop()
    flash("درخواست توقف پایش ثبت شد.", "success")
    return redirect(url_for("panel.dashboard"))


@bp.route("/test/telegram", methods=["POST"])
@login_required
def test_telegram():
    cfg = get_settings()
    targets = destinations(cfg)
    try:
        if not targets:
            raise RuntimeError("Chat ID یا آیدی کانال وارد نشده است.")
        with ThreadPoolExecutor(max_workers=len(targets)) as pool:
            list(pool.map(lambda target: send_telegram_batch(cfg, target, ["✅ اتصال آزمایشی پنل وب دیده‌بان بورس برقرار شد."]), targets))
        flash("پیام آزمایشی به همه مقصدهای تنظیم‌شده ارسال شد.", "success")
    except Exception as exc:
        flash("آزمایش تلگرام ناموفق بود: " + str(exc), "error")
    return redirect(url_for("panel.dashboard"))


@bp.route("/test/telegram/proxies", methods=["POST"])
@login_required
def test_telegram_proxies():
    cfg = get_settings()
    token = str(cfg.get("telegram_token", "") or "").strip()
    try:
        if not token:
            raise RuntimeError("ابتدا توکن ربات مدیر را در تنظیمات تلگرام ذخیره کن.")
        raw = telegram_proxy_pool_text(cfg)
        entries = parse_telegram_proxy_pool(raw)
        labels = telegram_proxy_pool_summary(raw)
        results = []
        healthy = 0
        tested = 0
        for index, proxy_raw in enumerate(entries):
            label = labels[index]["label"]
            parsed = parse_telegram_proxy(proxy_raw)
            result = {
                "index": index + 1,
                "label": label,
                "ok": False,
                "status": "بررسی‌نشده",
            }
            if parsed.get("kind") == "mtproto":
                result["status"] = "نیازمند آزمون اختصاصی MTProto"
                results.append(result)
                continue
            manager = TelegramProxyManager(proxy_raw, data_dir=DATA_DIR)
            api = None
            try:
                proxy_url = manager.start()
                api = TelegramBotAPI(
                    token,
                    proxy_url=proxy_url,
                    timeout=(6, 15),
                )
                identity = api.get_me()
                if not isinstance(identity, dict) or not identity.get("id") or not identity.get("is_bot"):
                    raise RuntimeError("invalid_bot_identity")
                healthy += 1
                tested += 1
                result["ok"] = True
                result["status"] = "سالم"
            except Exception as exc:
                tested += 1
                result["status"] = f"ناموفق ({type(exc).__name__})"
            finally:
                if api is not None:
                    api.close()
                manager.close()
            results.append(result)

        summary = {
            "tested_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "healthy": healthy,
            "tested": tested,
            "total": len(entries),
            "results": results,
        }
        state_set("telegram_proxy_pool_last_test", summary)
        detail = " | ".join(
            f"مسیر {item['index']} ({item['label']}): {item['status']}"
            for item in results
        )
        if healthy:
            flash(
                f"آزمایش مسیرها تمام شد؛ {healthy} از {tested} مسیر قابل‌آزمایش سالم بود. {detail}",
                "success" if healthy == tested and tested == len(entries) else "warning",
            )
        else:
            flash("هیچ مسیر Bot API سالمی پیدا نشد. " + detail, "error")
    except Exception as exc:
        flash("آزمایش پراکسی‌ها ناموفق بود: " + str(exc), "error")
    return redirect(url_for("panel.dashboard"))


@bp.route("/test/codal", methods=["POST"])
@login_required
def test_codal():
    cfg = get_settings()
    watchlist = get_watchlist()
    summaries = []
    try:
        for item in watchlist:
            result = codal_search(item["symbol"], 1, cfg["start_date"], jalali_today_ascii())
            letters = [
                x for x in result.get("Letters", [])
                if normalize_symbol(codal_field(x, "Symbol", "symbol")) == normalize_symbol(item["symbol"])
                and codal_date(x) and codal_date(x) >= parse_jalali(cfg["start_date"])
            ]
            summaries.append(f"{item['symbol']}: {len(letters)} گزارش واجد تاریخ")
        flash("آزمایش کدال انجام شد؛ " + " | ".join(summaries), "success")
    except Exception as exc:
        flash("آزمایش کدال ناموفق بود: " + str(exc), "error")
    return redirect(url_for("panel.dashboard"))


@bp.route("/api/status")
@login_required
def api_status():
    return jsonify({
        "running": get_worker().running,
        "pending": pending_count(),
        "messages": len(get_message_rows(1000)),
        "tsetmc_last_ok": state_get("tsetmc_last_ok", ""),
        "codal_last_ok": state_get("codal_last_ok", ""),
        "tsetmc_error": state_get("tsetmc_last_error", ""),
        "codal_error": state_get("codal_last_error", ""),
        "telegram_error": state_get("telegram_last_error", ""),
    })


@bp.route("/api/messages")
@login_required
def api_messages():
    return jsonify(get_message_rows(250))


app.register_blueprint(bp, url_prefix=PANEL_PATH)


@app.route("/")
def root_redirect():
    return redirect(PANEL_PATH + "/")


@app.errorhandler(400)
def bad_request(exc):
    return str(getattr(exc, "description", "درخواست نامعتبر است.")), 400


@app.errorhandler(500)
def internal_server_error(exc):
    original = getattr(exc, "original_exception", None)
    detail = f"نوع خطا: {type(original).__name__}" if original else "خطای داخلی بدون جزئیات بیشتر."
    report_alert("panel.http.500", "خطای داخلی در پنل وب رخ داده است.", detail, "CRITICAL")
    return "خطای داخلی سرور رخ داد؛ رخداد برای بررسی ثبت شد.", 500


init_db()
if os.environ.get("IRANSTOCK_DISABLE_BACKGROUND_WORKERS") != "1":
    full_backup_telegram_scheduler.start()
    alert_outbox_worker.start()
if state_get("monitor_enabled", False):
    get_worker().start()


def main():
    init_db()
    if not ADMIN_PASSWORD_HASH:
        raise SystemExit("ADMIN_PASSWORD_HASH در فایل محیطی تنظیم نشده است. install.sh را دوباره اجرا کن.")
    # Plain HTTP is intentional: no TLS or firewall configuration is installed here.
    app.run(host="0.0.0.0", port=PORT, debug=False, threaded=True)


if __name__ == "__main__":
    main()
