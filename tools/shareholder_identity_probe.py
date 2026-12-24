#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Read-only BrsApi TSETMC_Shareholder identity probe; never edits project data."""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
import unicodedata
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

API_URL = "https://api.brsapi.ir/Tsetmc/Shareholder.php"
TYPE_HINTS = ("type", "haghighi", "hoghooghi", "legal", "natural", "real", "person")


def norm_name(value):
    text = unicodedata.normalize("NFKC", str(value or ""))
    text = text.translate(str.maketrans({"ي": "ی", "ى": "ی", "ك": "ک"}))
    text = text.replace("\u200c", " ").replace("\u200f", "").replace("\u200e", "")
    return re.sub(r"\s+", " ", text).strip().casefold()


def normalize_date(value):
    digits = str(value).translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789"))
    match = re.fullmatch(r"\s*(\d{4})[-/](\d{1,2})[-/](\d{1,2})\s*", digits)
    if not match:
        raise ValueError(f"تاریخ نامعتبر: {value!r}؛ نمونه 1405-10-02")
    year, month, day = map(int, match.groups())
    if not (1 <= month <= 12 and 1 <= day <= 31):
        raise ValueError(f"تاریخ نامعتبر: {value!r}")
    return f"{year:04d}-{month:02d}-{day:02d}"


def default_dates():
    import jdatetime
    today = datetime.now(ZoneInfo("Asia/Tehran")).date()
    return [
        jdatetime.date.fromgregorian(date=today).strftime("%Y-%m-%d"),
        jdatetime.date.fromgregorian(date=today - timedelta(days=1)).strftime("%Y-%m-%d"),
    ]


def extract(payload):
    snapshots, fields = {}, set()

    def add(label, rows):
        if not isinstance(rows, list):
            return
        clean = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            fields.update(map(str, row.keys()))
            name = str(row.get("name") or row.get("shareholder") or "").strip()
            ident = row.get("id")
            clean.append({
                "id": None if ident in (None, "") else str(ident).strip(),
                "name": name, "normalized_name": norm_name(name),
                "volume": row.get("volume"), "percent": row.get("percent"),
                "change": row.get("change"),
            })
        snapshots[label] = clean

    if isinstance(payload, list):
        add("latest", payload)
    elif isinstance(payload, dict):
        if isinstance(payload.get("shareholder"), list):
            add("latest", payload["shareholder"])
        for stage in ("before_trade", "after_trade"):
            block = payload.get(stage)
            if isinstance(block, dict):
                add(stage, block.get("shareholder") or block.get("shareHolder"))
            elif isinstance(block, list):
                add(stage, block)
    return snapshots, fields


def by_name(left, right):
    a, b = defaultdict(list), defaultdict(list)
    for row in left:
        if row["normalized_name"]:
            a[row["normalized_name"]].append(row)
    for row in right:
        if row["normalized_name"]:
            b[row["normalized_name"]].append(row)
    return [
        {"name": x["name"], "left_id": x["id"], "right_id": y["id"],
         "same_id": bool(x["id"] and x["id"] == y["id"])}
        for key in sorted(set(a) & set(b)) for x in a[key] for y in b[key]
    ]


def by_id(left, right):
    a, b = defaultdict(list), defaultdict(list)
    for row in left:
        if row["id"]:
            a[row["id"]].append(row)
    for row in right:
        if row["id"]:
            b[row["id"]].append(row)
    return [
        {"id": ident, "left_name": x["name"], "right_name": y["name"],
         "same_name": x["normalized_name"] == y["normalized_name"]}
        for ident in sorted(set(a) & set(b)) for x in a[ident] for y in b[ident]
    ]


def main():
    parser = argparse.ArgumentParser(description="آزمایش مستقل شناسه سهامداران BrsApi؛ فقط خواندن، بدون تغییر پروژه.")
    parser.add_argument("--symbols", nargs="+", default=["شتران", "فولاد"], help="دقیقاً ۲ نماد؛ پیش‌فرض: شتران فولاد")
    parser.add_argument("--dates", nargs="+", help="دو تاریخ شمسی YYYY-MM-DD؛ پیش‌فرض: امروز و روز قبل تهران")
    parser.add_argument("--project-dir", default="/opt/iranstock-watcher/app")
    parser.add_argument("--config", default="/opt/iranstock-watcher/data/api-providers.json")
    parser.add_argument("--output", default="/tmp/iranstock-shareholder-probe.json")
    args = parser.parse_args()

    symbols = list(dict.fromkeys(str(x).strip() for x in args.symbols if str(x).strip()))
    if len(symbols) != 2:
        parser.error("برای کنترل سهمیه، دقیقاً ۲ نماد یکتا وارد کن.")
    dates = list(dict.fromkeys(normalize_date(x) for x in (args.dates or default_dates())))
    if len(dates) != 2:
        parser.error("دقیقاً دو تاریخ یکتا لازم است.")

    project_dir, config = Path(args.project_dir).resolve(), Path(args.config).resolve()
    if not project_dir.is_dir() or config.is_symlink() or not config.is_file():
        print("خطا: مسیر پروژه یا فایل تنظیمات API معتبر/قابل‌دسترسی نیست.", file=sys.stderr)
        return 2

    # Load the existing secret without printing it, and reuse the app's inter-process rate gate.
    sys.path.insert(0, str(project_dir))
    os.environ["IRANSTOCK_API_PROVIDERS_PATH"] = str(config)
    try:
        from user_bot.api_providers import read_api_provider_settings, brsapi_request_slot
        key = read_api_provider_settings(config).get("brsapi_api_key", "").strip()
        if not key:
            raise RuntimeError("کلید BrsApi در تنظیمات پروژه ثبت نشده است.")
    except Exception as exc:
        print(f"خطا در خواندن تنظیمات BrsApi ({type(exc).__name__}): {exc}", file=sys.stderr)
        return 2

    session = requests.Session()
    results, all_fields, request_count = {}, set(), 0

    def fetch(symbol, day):
        nonlocal request_count
        with brsapi_request_slot():
            request_count += 1  # Count every attempted request, including network failures.
            try:
                response = session.get(
                    API_URL, params={"key": key, "l18": symbol, "date": day},
                    timeout=(10, 25), headers={"Accept": "application/json"},
                )
            except requests.RequestException as exc:
                raise RuntimeError(f"خطای ارتباط برای {symbol} ({type(exc).__name__})") from None
        if response.status_code != 200:
            raise RuntimeError(f"نماد {symbol}، تاریخ {day}: پاسخ HTTP {response.status_code}")
        try:
            payload = response.json()
        except ValueError:
            raise RuntimeError(f"نماد {symbol}، تاریخ {day}: پاسخ JSON نامعتبر") from None
        snapshots, fields = extract(payload)
        if not snapshots:
            keys = ", ".join(sorted(payload.keys())) if isinstance(payload, dict) else type(payload).__name__
            raise RuntimeError(f"ساختار پاسخ برای {symbol} قابل‌شناسایی نیست؛ کلیدها: {keys}")
        all_fields.update(fields)
        return snapshots

    try:
        for symbol in symbols:
            results[symbol] = {}
            for day in dates:
                print(f"دریافت {symbol} در {day} ...", flush=True)
                results[symbol][day] = fetch(symbol, day)
        print(f"تکرار درخواست {symbols[0]} در {dates[0]} برای سنجش ثبات ID ...", flush=True)
        repeated = fetch(symbols[0], dates[0])
    except RuntimeError as exc:
        print(f"خطا: {exc}", file=sys.stderr)
        print(f"تعداد درخواست‌های شروع‌شده: {request_count} از سقف ۵", file=sys.stderr)
        return 3
    finally:
        session.close()

    first = results[symbols[0]][dates[0]]
    repeat_summary = {}
    for stage in sorted(set(first) | set(repeated)):
        matches = by_name(first.get(stage, []), repeated.get(stage, []))
        repeat_summary[stage] = {
            "matched_names": len(matches),
            "same_ids": sum(x["same_id"] for x in matches),
            "changed_ids": sum(x["left_id"] != x["right_id"] for x in matches),
        }

    cross, date_comparison = {}, {}
    for day in dates:
        cross[day] = []
        for i, left_symbol in enumerate(symbols):
            for right_symbol in symbols[i + 1:]:
                left = results[left_symbol][day].get("after_trade") or results[left_symbol][day].get("latest", [])
                right = results[right_symbol][day].get("after_trade") or results[right_symbol][day].get("latest", [])
                cross[day].append({
                    "symbols": [left_symbol, right_symbol],
                    "same_name_candidates": by_name(left, right),
                    "same_id_matches": by_id(left, right),
                })

    for symbol in symbols:
        left = results[symbol][dates[0]].get("after_trade") or results[symbol][dates[0]].get("latest", [])
        right = results[symbol][dates[1]].get("after_trade") or results[symbol][dates[1]].get("latest", [])
        date_comparison[symbol] = by_name(left, right)

    type_fields = sorted(f for f in all_fields if any(h in f.casefold().replace("_", "") for h in TYPE_HINTS))
    report = {
        "request_count": request_count, "symbols": symbols, "dates": dates,
        "response_fields_seen": sorted(all_fields), "possible_person_type_fields": type_fields,
        "repeat_same_request": repeat_summary, "cross_symbol_same_date": cross,
        "same_symbol_across_dates": date_comparison, "results": results,
        "note": "تطبیق نام فقط نامزد است و اثبات هویت یک شخص نیست؛ id فقط با ثبات بین نمادها و تاریخ‌ها می‌تواند شناسهٔ سراسری احتمالی باشد.",
    }

    output = Path(args.output).resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=".shareholder-probe-", dir=str(output.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(report, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, output)
        os.chmod(output, 0o600)
    except Exception:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise

    print("\n===== خلاصه آزمایش =====")
    print(f"درخواست‌ها: {request_count} از سقف آزمایش ۵ درخواست")
    print(f"نمادها: {'، '.join(symbols)} | تاریخ‌ها: {'، '.join(dates)}")
    print(f"فیلدهای برگشتی: {', '.join(sorted(all_fields)) or 'نامشخص'}")
    print(f"فیلدهای احتمالی نوع شخص: {', '.join(type_fields) if type_fields else 'در خروجی دیده نشد'}")
    print("تکرار دقیق همان درخواست:")
    for stage, item in repeat_summary.items():
        print(f"  {stage}: {item['same_ids']} ID ثابت از {item['matched_names']} نام مشترک؛ {item['changed_ids']} ID تغییرکرده")
    print("تطبیق بین نمادها:")
    for day, pairs in cross.items():
        for pair in pairs:
            print(f"  {day} | {' / '.join(pair['symbols'])}: {len(pair['same_name_candidates'])} نام مشترک، {len(pair['same_id_matches'])} ID مشترک")
    print("تغییر ID برای نام مشترک بین دو تاریخ:")
    for symbol, matches in date_comparison.items():
        changed = sum(not x["same_id"] for x in matches)
        print(f"  {symbol}: {len(matches) - changed} ثابت، {changed} تغییرکرده از {len(matches)} تطبیق نام")
    print(f"گزارش کامل (بدون کلید API): {output}")
    print("این آزمایش دقیقاً حداکثر ۵ درخواست BrsApi دارد؛ فقط API را می‌خواند و به دیتابیس یا سرویس‌های پروژه دست نمی‌زند.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
