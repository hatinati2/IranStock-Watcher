#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""IranStock Watcher - Persian web panel for Ubuntu Server."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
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
from flask import Flask, Blueprint, abort, flash, jsonify, redirect, render_template, request, session, url_for
from user_bot.configuration import (
    UserBotConfigurationError,
    public_user_bot_configuration,
    read_user_bot_configuration,
    save_user_bot_configuration,
)
from user_bot.telegram_api import TelegramBotAPI
from werkzeug.security import check_password_hash

ROOT = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("DATA_DIR", "/opt/iranstock-watcher/data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = Path(os.environ.get("DB_PATH", str(DATA_DIR / "iranstock.db")))
USER_BOT_DB_PATH = Path(os.environ.get("USER_BOT_DB_PATH", str(DATA_DIR / "user-bot.sqlite3")))
USER_BOT_CONFIG_PATH = DATA_DIR / "user-bot.env"
USER_BOT_SERVICE_NAME = "iranstock-userbot.service"
SYSTEMCTL_BIN = shutil.which("systemctl") or "/usr/bin/systemctl"
SUDO_BIN = shutil.which("sudo") or "/usr/bin/sudo"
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
    "telegram_api_id": "",
    "telegram_api_hash": "",
}

app = Flask(__name__, template_folder=str(ROOT / "templates"), static_folder=str(ROOT / "static"), static_url_path=PANEL_PATH + "/static")
app.secret_key = SESSION_SECRET
app.config.update(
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
        CREATE INDEX IF NOT EXISTS idx_deliveries_pending ON deliveries(status, next_attempt);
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
    try:
        return date(int(text[:4]), int(text[4:6]), int(text[6:8]))
    except ValueError:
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
    raw = digits_ascii(codal_field(report, "PublishDateTime", "SentDateTime", "published", "sent"))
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
    raw = digits_ascii(codal_field(report, "PublishDateTime", "SentDateTime", "published", "sent"))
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
        con.execute(
            """INSERT OR IGNORE INTO messages(source,external_id,symbol,title,body,published_at,url,created_at)
               VALUES(?,?,?,?,?,?,?,?)""",
            (source, str(external_id), symbol, title, body, published, link, now),
        )
        row = con.execute("SELECT id FROM messages WHERE source=? AND external_id=?", (source, str(external_id))).fetchone()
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


def parse_vmess(raw):
    import base64
    payload = raw[len("vmess://"):].split("#", 1)[0].split("?", 1)[0]
    payload += "=" * (-len(payload) % 4)
    try:
        data = json.loads(base64.urlsafe_b64decode(payload.encode()).decode("utf-8"))
    except Exception as exc:
        raise ValueError("بدنه لینک VMess معتبر نیست.") from exc
    server = data.get("add") or data.get("address")
    port = int(data.get("port") or 0)
    user_id = data.get("id") or data.get("uuid")
    if not server or not port or not user_id:
        raise ValueError("لینک VMess باید add، port و id داشته باشد.")
    out = {
        "type": "vmess", "tag": "proxy-out", "server": server,
        "server_port": port, "uuid": user_id,
        "security": data.get("scy") or data.get("cipher") or "auto",
        "alter_id": int(data.get("aid") or data.get("alterId") or 0),
    }
    tls_mode = str(data.get("tls") or "").lower()
    if tls_mode in {"tls", "true", "1"}:
        tls = {"enabled": True, "server_name": data.get("sni") or data.get("host") or server}
        if data.get("alpn"):
            tls["alpn"] = [x.strip() for x in str(data["alpn"]).split(",") if x.strip()]
        out["tls"] = tls
    net = str(data.get("net") or "tcp").lower()
    path = data.get("path") or ""
    host = data.get("host") or ""
    if net in {"ws", "websocket"}:
        transport = {"type": "ws"}
        if path:
            transport["path"] = path
        if host:
            transport["headers"] = {"Host": host}
        out["transport"] = transport
    elif net == "grpc":
        out["transport"] = {"type": "grpc", "service_name": path.lstrip("/")}
    elif net in {"httpupgrade", "http-upgrade"}:
        out["transport"] = {"type": "httpupgrade", "path": path}
    elif net not in {"tcp", "raw", ""}:
        raise ValueError("نوع انتقال VMess پشتیبانی نمی‌شود.")
    return out


def parse_trojan(raw):
    parsed = urllib.parse.urlsplit(raw)
    server, port = parsed.hostname, parsed.port
    password = urllib.parse.unquote(parsed.username or "")
    if not server or not port or not password:
        raise ValueError("لینک Trojan باید رمز، سرور و پورت داشته باشد.")
    q = urllib.parse.parse_qs(parsed.query)
    tls = {"enabled": True, "server_name": (q.get("sni") or q.get("peer") or [server])[0]}
    alpn = (q.get("alpn") or [""])[0]
    if alpn:
        tls["alpn"] = [x.strip() for x in alpn.split(",") if x.strip()]
    out = {"type": "trojan", "tag": "proxy-out", "server": server, "server_port": port, "password": password, "tls": tls}
    net = (q.get("type") or q.get("network") or ["tcp"])[0].lower()
    path = (q.get("path") or [""])[0]
    host = (q.get("host") or [""])[0]
    if net in {"ws", "websocket"}:
        transport = {"type": "ws"}
        if path:
            transport["path"] = path
        if host:
            transport["headers"] = {"Host": host}
        out["transport"] = transport
    elif net == "grpc":
        out["transport"] = {"type": "grpc", "service_name": (q.get("serviceName") or [path.lstrip("/")])[0]}
    elif net not in {"tcp", "raw", ""}:
        raise ValueError("نوع انتقال Trojan پشتیبانی نمی‌شود.")
    return out


def parse_shadowsocks(raw):
    import base64
    payload = raw[len("ss://"):].split("#", 1)[0].split("?", 1)[0]
    if "@" not in payload:
        payload += "=" * (-len(payload) % 4)
        try:
            payload = base64.urlsafe_b64decode(payload.encode()).decode("utf-8")
        except Exception as exc:
            raise ValueError("بخش رمزگذاری‌شده لینک Shadowsocks معتبر نیست.") from exc
    parsed = urllib.parse.urlsplit("ss://" + payload)
    server, port = parsed.hostname, parsed.port
    username = urllib.parse.unquote(parsed.username or "")
    password_part = urllib.parse.unquote(parsed.password or "")
    # SIP002 links encode method:password as base64 in the username.
    if ":" not in username:
        try:
            decoded = base64.urlsafe_b64decode((username + "=" * (-len(username) % 4)).encode()).decode("utf-8")
            if ":" in decoded:
                username = decoded
        except Exception:
            pass
    if ":" in username:
        method, password = username.split(":", 1)
    else:
        method, password = username, password_part
    if not server or not port or not method or not password:
        raise ValueError("لینک Shadowsocks باید method:password@server:port داشته باشد.")
    return {
        "type": "shadowsocks", "tag": "proxy-out", "server": server,
        "server_port": port, "method": method, "password": password,
    }

def parse_tuic(raw):
    parsed = urllib.parse.urlsplit(raw)
    server, port = parsed.hostname, parsed.port
    uuid = urllib.parse.unquote(parsed.username or "")
    password = urllib.parse.unquote(parsed.password or "")
    if not server or not port or not uuid or not password:
        raise ValueError("لینک TUIC باید UUID، رمز، سرور و پورت داشته باشد.")
    q = urllib.parse.parse_qs(parsed.query)
    tls = {"enabled": True, "server_name": (q.get("sni") or [server])[0], "alpn": (q.get("alpn") or ["h3"])[0].split(",")}
    insecure = (q.get("allowInsecure") or q.get("insecure") or [""])[0]
    if insecure in {"1", "true", "yes"}:
        tls["insecure"] = True
    return {
        "type": "tuic", "tag": "proxy-out", "server": server, "server_port": port,
        "uuid": uuid, "password": password,
        "congestion_control": (q.get("congestion_control") or ["bbr"])[0],
        "udp_relay_mode": (q.get("udp_relay_mode") or ["native"])[0],
        "tls": tls,
    }


def telegram_proxy(settings):
    raw = (settings.get("telegram_proxy") or "").strip()
    if not raw:
        return {"kind": "direct"}
    if raw.startswith(("t.me/proxy", "https://t.me/proxy", "http://t.me/proxy", "tg://proxy")):
        parsed = urllib.parse.urlsplit(raw if "://" in raw else "https://" + raw)
        q = urllib.parse.parse_qs(parsed.query)
        secret = (q.get("secret") or [""])[0].lower()
        server = (q.get("server") or [""])[0]
        port = int((q.get("port") or ["0"])[0])
        if not server or not port or not secret:
            raise ValueError("لینک MTProxy باید شامل server، port و secret باشد.")
        return {"kind": "mtproto", "server": server, "port": port, "secret": secret}
    if raw.startswith(("t.me/socks", "https://t.me/socks", "tg://socks")):
        parsed = urllib.parse.urlsplit(raw if "://" in raw else "https://" + raw)
        q = urllib.parse.parse_qs(parsed.query)
        server = (q.get("server") or [""])[0]
        port = int((q.get("port") or ["0"])[0])
        user = (q.get("user") or [""])[0]
        password = (q.get("pass") or [""])[0]
        auth = (urllib.parse.quote(user, safe="") + ":" + urllib.parse.quote(password, safe="") + "@") if user or password else ""
        return {"kind": "http", "url": f"socks5h://{auth}{server}:{port}"}
    p = urllib.parse.urlsplit(raw)
    scheme = p.scheme.lower()
    if scheme in {"http", "https", "socks5", "socks5h", "socks4", "socks4a"}:
        if not p.hostname or not p.port:
            raise ValueError("آدرس پراکسی باید شامل سرور و پورت باشد.")
        return {"kind": "http", "url": raw}
    if scheme == "vless":
        vless_query = urllib.parse.parse_qs(p.query, keep_blank_values=True)
        vless_transport = (vless_query.get("type") or vless_query.get("network") or ["tcp"])[0].lower()
        if vless_transport in {"xhttp", "splithttp"}:
            return {
                "kind": "xray",
                "protocol": "VLESS XHTTP",
                "outbound": parse_vless_xhttp(raw),
            }
    parsers = {
        "vless": ("VLESS", parse_vless),
        "vmess": ("VMess", parse_vmess),
        "trojan": ("Trojan", parse_trojan),
        "ss": ("Shadowsocks", parse_shadowsocks),
        "tuic": ("TUIC", parse_tuic),
        "hysteria2": ("Hysteria2", parse_hy2),
        "hy2": ("Hysteria2", parse_hy2),
    }
    if scheme in parsers:
        label, parser = parsers[scheme]
        return {"kind": "singbox", "protocol": label, "outbound": parser(raw)}
    raise ValueError("پروکسی پشتیبانی نمی‌شود. HTTP/SOCKS5، MTProxy یا لینک‌های VLESS، VMess، Trojan، Shadowsocks، TUIC و Hysteria2 را وارد کن.")


def parse_vless_xhttp(raw):
    """Build an official Xray-core VLESS outbound for XHTTP/SplitHTTP links."""
    p = urllib.parse.urlsplit(raw)
    server, port, user_id = p.hostname, p.port, urllib.parse.unquote(p.username or "")
    if not server or not port or not user_id:
        raise ValueError("لینک VLESS XHTTP ناقص است؛ UUID، سرور یا پورت وجود ندارد.")

    q = urllib.parse.parse_qs(p.query, keep_blank_values=True)
    security = (q.get("security") or ["none"])[0].lower()
    if security not in {"none", "tls", "reality"}:
        raise ValueError(f"نوع امنیت VLESS با نام «{security}» پشتیبانی نمی‌شود.")

    def first(*names, default=""):
        for name in names:
            values = q.get(name)
            if values:
                return values[0]
        return default

    user = {
        "id": user_id,
        "encryption": first("encryption", default="none") or "none",
    }
    flow = first("flow")
    if flow:
        user["flow"] = flow

    stream = {"network": "xhttp", "security": security}
    xhttp = {}
    host = first("host")
    path = first("path")
    mode = first("mode")
    if host:
        xhttp["host"] = host
    if path:
        xhttp["path"] = path
    if mode:
        mode = mode.lower()
        if mode not in {"auto", "packet-up", "stream-up", "stream-one"}:
            raise ValueError("حالت XHTTP نامعتبر است؛ مقادیر مجاز: auto، packet-up، stream-up، stream-one.")
        xhttp["mode"] = mode

    extra_raw = first("extra")
    if extra_raw:
        try:
            extra = json.loads(extra_raw)
        except json.JSONDecodeError:
            # Some subscription generators apply one additional URL-encoding layer.
            try:
                extra = json.loads(urllib.parse.unquote(extra_raw))
            except json.JSONDecodeError as exc:
                raise ValueError("پارامتر extra در لینک XHTTP باید یک شیء JSON معتبر باشد.") from exc
        if not isinstance(extra, dict):
            raise ValueError("پارامتر extra در لینک XHTTP باید یک شیء JSON باشد.")
        xhttp["extra"] = extra

    stream["xhttpSettings"] = xhttp

    sni = first("sni", "serverName", default=server) or server
    fingerprint = first("fp", "fingerprint")
    alpn = [item.strip() for item in first("alpn").split(",") if item.strip()]

    if security == "tls":
        tls_settings = {"serverName": sni}
        if fingerprint:
            tls_settings["fingerprint"] = fingerprint
        if alpn:
            tls_settings["alpn"] = alpn
        ech = first("ech")
        if ech:
            tls_settings["echConfigList"] = ech
        verify_name = first("vcn")
        if verify_name:
            tls_settings["verifyPeerCertByName"] = verify_name
        stream["tlsSettings"] = tls_settings
    elif security == "reality":
        public_key = first("pbk", "publicKey")
        if not public_key:
            raise ValueError("VLESS Reality به پارامتر pbk نیاز دارد.")
        reality = {
            "serverName": sni,
            "password": public_key,
        }
        if fingerprint:
            reality["fingerprint"] = fingerprint
        short_id = first("sid", "shortId")
        if short_id:
            reality["shortId"] = short_id
        spider_x = first("spx")
        if spider_x:
            reality["spiderX"] = spider_x
        pq_verify = first("pqv")
        if pq_verify:
            reality["mldsa65Verify"] = pq_verify
        stream["realitySettings"] = reality

    return {
        "tag": "proxy-out",
        "protocol": "vless",
        "settings": {
            "vnext": [{
                "address": server,
                "port": port,
                "users": [user],
            }]
        },
        "streamSettings": stream,
    }


def parse_vless(raw):
    p = urllib.parse.urlsplit(raw)
    server, port, uid = p.hostname, p.port, urllib.parse.unquote(p.username or "")
    if not server or not port or not uid:
        raise ValueError("لینک VLESS ناقص است.")
    q = urllib.parse.parse_qs(p.query)
    security = (q.get("security") or ["none"])[0].lower()
    out = {"type": "vless", "tag": "proxy-out", "server": server, "server_port": port, "uuid": uid}
    flow = (q.get("flow") or [""])[0]
    if flow:
        out["flow"] = flow
    if security in {"tls", "reality"}:
        tls = {"enabled": True, "server_name": (q.get("sni") or q.get("serverName") or [server])[0]}
        fp = (q.get("fp") or q.get("fingerprint") or [""])[0]
        if fp:
            tls["utls"] = {"enabled": True, "fingerprint": fp}
        if security == "reality":
            pbk = (q.get("pbk") or q.get("publicKey") or [""])[0]
            if not pbk:
                raise ValueError("VLESS Reality به پارامتر pbk نیاز دارد.")
            reality = {"enabled": True, "public_key": pbk}
            sid = (q.get("sid") or q.get("shortId") or [""])[0]
            if sid:
                reality["short_id"] = sid
            tls["reality"] = reality
        out["tls"] = tls
    net = (q.get("type") or q.get("network") or ["tcp"])[0].lower()
    path = (q.get("path") or [""])[0]
    host = (q.get("host") or q.get("authority") or [""])[0]
    if net in {"ws", "websocket"}:
        transport = {"type": "ws"}
        if path:
            transport["path"] = path
        if host:
            transport["headers"] = {"Host": host}
        out["transport"] = transport
    elif net in {"grpc", "gun"}:
        out["transport"] = {"type": "grpc", "service_name": (q.get("serviceName") or [path.lstrip("/")])[0]}
    elif net in {"httpupgrade", "http-upgrade"}:
        transport = {"type": "httpupgrade", "path": path}
        if host:
            transport["host"] = host
        out["transport"] = transport
    elif net in {"http", "h2"}:
        transport = {"type": "http"}
        if path:
            transport["path"] = path
        if host:
            transport["host"] = [part.strip() for part in host.split(",") if part.strip()]
        out["transport"] = transport
    elif net == "quic":
        out["transport"] = {"type": "quic"}
    elif net in {"tcp", "raw", ""}:
        pass
    else:
        raise ValueError(
            f"نوع انتقال VLESS با نام «{net}» در پارسر فعلی پشتیبانی نمی‌شود. "
            "نوع‌های TCP، WS، gRPC، HTTP، HTTPUpgrade و QUIC پشتیبانی می‌شوند؛ "
            "XHTTP/SplitHTTP با نسخه رسمی sing-box نصب‌شده قابل اجرا نیست."
        )
    return out


def parse_hy2(raw):
    p = urllib.parse.urlsplit(raw)
    server, port = p.hostname, p.port
    password = urllib.parse.unquote(p.username or p.password or "")
    if not server or not port or not password:
        raise ValueError("لینک Hysteria2 باید سرور، پورت و رمز داشته باشد.")
    q = urllib.parse.parse_qs(p.query)
    tls = {"enabled": True, "server_name": (q.get("sni") or [server])[0], "alpn": (q.get("alpn") or ["h3"])[0].split(",")}
    insecure = (q.get("insecure") or q.get("allowInsecure") or [""])[0]
    if insecure in {"1", "true", "yes"}:
        tls["insecure"] = True
    out = {"type": "hysteria2", "tag": "proxy-out", "server": server, "server_port": port, "password": password, "tls": tls}
    obfs = (q.get("obfs") or [""])[0]
    obfs_password = (q.get("obfs-password") or q.get("obfs_password") or [""])[0]
    if obfs:
        if not obfs_password:
            raise ValueError("Hysteria2 obfs-password ندارد.")
        out["obfs"] = {"type": obfs, "password": obfs_password}
    return out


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
    proxy = telegram_proxy(settings)
    if proxy["kind"] == "mtproto":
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

    proxy_url = proxy.get("url", "")
    if proxy["kind"] == "singbox":
        proxy_url = start_singbox(proxy["outbound"])
    elif proxy["kind"] == "xray":
        proxy_url = start_xray(proxy["outbound"])
    proxies = {"http": proxy_url, "https": proxy_url} if proxy_url else None
    with requests.Session() as client:
        for text in messages:
            response = client.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                data={"chat_id": destination, "text": text},
                proxies=proxies, timeout=(12, 35),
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
            for row in rows:
                text = notification_text(dict(row))
                try:
                    send_telegram_batch(settings, target, [text])
                    with db_connect() as con:
                        con.execute(
                            "UPDATE deliveries SET status='sent', attempts=attempts+1, last_error='', sent_at=? WHERE id=?",
                            (datetime.now().isoformat(timespec="seconds"), row["delivery_id"]),
                        )
                except Exception as exc:
                    attempts = int(row["attempts"]) + 1
                    delay = min(900, max(10, 2 ** min(attempts, 9)))
                    retry_match = re.search(r"محدودیت تلگرام؛\\s*(\\d+)\\s*ثانیه", str(exc))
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
    body = clean(message.get("tseDesc") or message.get("content") or message.get("desc"))
    external = next((str(message[k]) for k in ("tseMsgIdn", "msgId", "id", "idn") if message.get(k) not in (None, "")), "")
    if not external:
        external = hashlib.sha1(json.dumps(message, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    clock = re.sub(r"\D", "", str(message.get("hEven") or ""))[-6:].zfill(6)
    publish_text = jalali_text(published) + (f" {clock[:2]}:{clock[2:4]}:{clock[4:]}" if clock.strip("0") else "")
    return enqueue_message("tsetmc", external, item["symbol"], title, body, publish_text.translate(PERSIAN_DIGITS), "", settings)


def poll_tsetmc(settings, watchlist):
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
    company = clean(codal_field(report, "CompanyName", "company"))
    body = company
    link = clean(codal_field(report, "Url", "url"))
    if link and not link.startswith("http"):
        link = "https://www.codal.ir/" + link.lstrip("/")
    if not link:
        link = "https://www.codal.ir/"
    enqueue_message("codal", str(tracing), report_symbol, title, body, codal_datetime_text(report), link, settings)


def poll_codal(settings, watchlist):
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
    if settings.get("codal_enabled") == "1":
        last_codal = float(state_get("codal_last_poll_epoch", 0) or 0)
        codal_interval = max(60, min(1800, int(settings.get("codal_interval", "120") or 120)))
        if time.time() - last_codal >= codal_interval:
            try:
                poll_codal(settings, watchlist)
                state_set("codal_last_ok", datetime.now().isoformat(timespec="seconds"))
                state_set("codal_last_error", "")
                state_set("codal_last_poll_epoch", time.time())
            except Exception as exc:
                state_set("codal_last_error", str(exc)[:500])
                # Back off briefly after a failed pass instead of hammering Codal.
                state_set("codal_last_poll_epoch", time.time() - max(0, codal_interval - 60))
    try:
        dispatch_outbox()
        state_set("telegram_last_error", "")
    except Exception as exc:
        state_set("telegram_last_error", str(exc)[:500])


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
            monitor_cycle()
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
            values = {
                "telegram_token": request.form.get("telegram_token", "").strip(),
                "telegram_chat_id": request.form.get("telegram_chat_id", "").strip(),
                "telegram_tsetmc_channel_id": request.form.get("telegram_tsetmc_channel_id", "").strip(),
                "telegram_codal_channel_id": request.form.get("telegram_codal_channel_id", "").strip(),
                "telegram_proxy": request.form.get("telegram_proxy", "").strip(),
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
                "codal_interval": str(max(60, min(1800, int(request.form.get("codal_interval", "120"))))),
                "codal_enabled": "1" if request.form.get("codal_enabled") == "on" else "0",
                "send_history": "1" if request.form.get("send_history") == "on" else "0",
                "include_keywords": request.form.get("include_keywords", "").strip(),
                "exclude_keywords": request.form.get("exclude_keywords", "").strip(),
            }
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


def user_bot_configuration_summary() -> dict:
    """Return display-safe bot settings; never pass the token to a template."""
    try:
        values = read_user_bot_configuration(USER_BOT_CONFIG_PATH)
        public = public_user_bot_configuration(values)
        conflict = user_bot_token_conflicts_with_manager(values["token"])
        return {
            "available": True,
            **public,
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
            "codal_interval": "180",
            "ready": False,
            "conflict": False,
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
    """Run only explicitly allow-listed commands against the user-bot unit."""
    allowed_actions = {"start", "stop", "restart", "enable", "disable"}
    if action not in allowed_actions:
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

    result = subprocess.run(
        [SUDO_BIN, "-n", SYSTEMCTL_BIN, action, USER_BOT_SERVICE_NAME],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(
            "فرمان سرویس اجرا نشد؛ نصب‌کننده و مجوز محدود systemd را بررسی کن."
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
                codal_interval=request.form.get("codal_interval", "180"),
                clear_token=clear_token,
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
    )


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
        api = TelegramBotAPI(values["token"])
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
                "اتصال Bot API برقرار است و دسترسی Administrator کانال تأیید شد." + suffix,
                "success",
            )
    except UserBotConfigurationError as exc:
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
    except (UserBotConfigurationError, ValueError) as exc:
        flash(str(exc), "error")
    except Exception as exc:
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


init_db()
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
