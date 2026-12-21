"""Independent TSETMC and Codal collectors for user-bot subscriptions.

The collectors never read the manager watchlist or write to the manager database.
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
import time
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import date, datetime, time as datetime_time, timedelta, timezone

TEHRAN_TZ = timezone(timedelta(hours=3, minutes=30))

import jdatetime
import requests

from user_bot.database import UserBotDatabase

TSETMC_API_ROOT = "https://cdn.tsetmc.com/api"
CODAL_API_URL = "https://search.codal.ir/api/search/v2/q"
CODAL_PAGE_SIZE = 20
CODAL_MAX_PAGES_PER_SYMBOL = 10
USER_BOT_MAX_NOTICE_AGE_SECONDS = 72 * 60 * 60
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "Chrome/126 Safari/537.36"
)


def digits_ascii(value) -> str:
    return str(value or "").translate(
        str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "0123456789" * 2)
    )


def normalize_symbol(value) -> str:
    translation = str.maketrans({"ي": "ی", "ى": "ی", "ك": "ک", "‌": "", "‍": ""})
    return re.sub(r"\s+", "", str(value or "").translate(translation)).lower()


def parse_tsetmc_date(message: dict) -> date | None:
    """Parse TSETMC dEven, accepting Gregorian API values and Jalali values.

    The current CDN API documents dEven as Gregorian YYYYMMDD, while other
    TSETMC surfaces and Persian-facing data can expose Jalali dates. Convert
    either calendar to a Gregorian date for internal epoch comparisons. Any
    ambiguous year range or invalid calendar date fails closed.
    """
    raw = message.get("dEven") or message.get("date") or ""
    text = re.sub(r"\D", "", digits_ascii(raw))
    if len(text) < 8:
        return None
    try:
        year, month, day = int(text[:4]), int(text[4:6]), int(text[6:8])
        if 1200 <= year <= 1600:
            return jdatetime.date(year, month, day).togregorian()
        if 1700 <= year <= 2500:
            return date(year, month, day)
    except ValueError:
        return None
    return None


def tsetmc_published_epoch(message: dict) -> float | None:
    """Parse the source date + HHMMSS clock as Tehran local time."""
    published = parse_tsetmc_date(message)
    raw_clock = re.sub(
        r"\D", "", digits_ascii(message.get("hEven") or message.get("time") or "")
    )
    if published is None or len(raw_clock) < 6:
        return None
    raw_clock = raw_clock[-6:]
    try:
        hour, minute, second = int(raw_clock[:2]), int(raw_clock[2:4]), int(raw_clock[4:6])
        value = datetime.combine(
            published, datetime_time(hour, minute, second), tzinfo=TEHRAN_TZ
        )
        return value.timestamp()
    except (ValueError, OverflowError):
        return None


def codal_published_epoch(report: dict) -> float | None:
    """Parse Codal Jalali/Gregorian publication date and optional time."""
    published = codal_date(report)
    if published is None:
        return None
    raw = digits_ascii(
        codal_field(report, "PublishDateTime", "SentDateTime", "publishDateTime_Gregorian", "sentDateTime_Gregorian", "published", "sent")
    )
    match = re.search(
        r"\d{4}[/.-]\d{1,2}[/.-]\d{1,2}(?:[ T]+(\d{1,2}):(\d{1,2})(?::(\d{1,2}))?)?",
        raw,
    )
    hour = int(match.group(1)) if match and match.group(1) else 0
    minute = int(match.group(2)) if match and match.group(2) else 0
    second = int(match.group(3) or 0) if match and match.group(3) else 0
    try:
        return datetime.combine(
            published, datetime_time(hour, minute, second), tzinfo=TEHRAN_TZ
        ).timestamp()
    except (ValueError, OverflowError):
        return None


def jalali_datetime_text(gregorian: date | None, clock: str = "") -> str:
    if gregorian is None:
        return "نامشخص"
    text = jdatetime.date.fromgregorian(date=gregorian).strftime("%Y/%m/%d")
    if clock:
        text += " " + clock
    return text.translate(str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹"))


def codal_field(obj: dict, *names, default=""):
    if not isinstance(obj, dict):
        return default
    for name in names:
        if name in obj and obj[name] not in (None, ""):
            return obj[name]
    wanted = {name.casefold() for name in names}
    for key, value in obj.items():
        if str(key).casefold() in wanted and value not in (None, ""):
            return value
    return default


def codal_date(report: dict) -> date | None:
    raw = digits_ascii(codal_field(report, "PublishDateTime", "SentDateTime", "publishDateTime_Gregorian", "sentDateTime_Gregorian", "published", "sent"))
    match = re.search(r"(\d{4})[/.-](\d{1,2})[/.-](\d{1,2})", raw)
    if not match:
        compact = re.sub(r"\D", "", raw)
        match = re.match(r"(\d{4})(\d{2})(\d{2})", compact) if len(compact) >= 8 else None
    if not match:
        return None
    year, month, day = map(int, match.groups())
    try:
        if 1200 <= year <= 1600:
            return jdatetime.date(year, month, day).togregorian()
        if 1700 <= year <= 2500:
            return date(year, month, day)
    except ValueError:
        return None
    return None


def codal_datetime_text(report: dict) -> str:
    raw = digits_ascii(codal_field(report, "PublishDateTime", "SentDateTime", "publishDateTime_Gregorian", "sentDateTime_Gregorian", "published", "sent"))
    match = re.search(
        r"(\d{4})[/.-](\d{1,2})[/.-](\d{1,2})(?:[ T]+(\d{1,2}):(\d{1,2})(?::(\d{1,2}))?)?",
        raw,
    )
    if not match:
        parsed = codal_date(report)
        return jalali_datetime_text(parsed)
    year, month, day = map(int, match.group(1, 2, 3))
    try:
        if 1200 <= year <= 1600:
            jalali = jdatetime.date(year, month, day)
        else:
            jalali = jdatetime.date.fromgregorian(date=date(year, month, day))
        result = jalali.strftime("%Y/%m/%d")
    except ValueError:
        return "نامشخص"
    if match.group(4) and match.group(5):
        result += f" {int(match.group(4)):02d}:{int(match.group(5)):02d}:{int(match.group(6) or 0):02d}"
    return result.translate(str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹"))


def codal_xml(raw: bytes) -> dict:
    root = ET.fromstring(raw)
    result = {"Letters": [], "Total": "0"}
    for node in root.iter():
        tag = node.tag.rsplit("}", 1)[-1]
        if tag == "Total":
            result["Total"] = node.text or "0"
        elif tag == "CodalLetterHeaderDto":
            item = {}
            for child in list(node):
                name = child.tag.rsplit("}", 1)[-1]
                if not list(child):
                    item[name] = child.text or ""
            if item:
                result["Letters"].append(item)
    return result


class CodalRateLimitError(RuntimeError):
    """Codal returned HTTP 429 or the collector is still in its cooldown."""

    def __init__(
        self,
        cooldown_seconds: int,
        *,
        already_active: bool,
        retry_after_header: str | None = None,
        retry_after_seconds: int | None = None,
    ):
        self.cooldown_seconds = max(1, int(cooldown_seconds))
        self.already_active = bool(already_active)
        self.retry_after_header = retry_after_header
        self.retry_after_seconds = retry_after_seconds
        super().__init__("Codal rate limit cooldown is active.")


class TSETMCRequestGate:
    """Serialize TSETMC CDN requests and prioritize market-supervisor polling."""

    def __init__(self, *, minimum_interval_seconds: float = 0.35):
        self.minimum_interval_seconds = max(0.0, float(minimum_interval_seconds))
        self._condition = threading.Condition()
        self._request_in_progress = False
        self._high_priority_waiters = 0
        self._next_request_at = 0.0

    def get(self, session, url: str, *, priority: str = "normal", **kwargs):
        # TSETMC message collection is high priority. Codal's prepared-data
        # fallback is lower priority, so a busy fallback cannot repeatedly
        # get ahead of the actual market-supervisor collector.
        high_priority = priority == "high"
        with self._condition:
            if high_priority:
                self._high_priority_waiters += 1
            try:
                while True:
                    delay = self._next_request_at - time.monotonic()
                    can_start = (
                        not self._request_in_progress
                        and delay <= 0
                        and (high_priority or self._high_priority_waiters == 0)
                    )
                    if can_start:
                        self._request_in_progress = True
                        break
                    self._condition.wait(timeout=delay if delay > 0 else None)
            finally:
                if high_priority:
                    self._high_priority_waiters -= 1
                    self._condition.notify_all()

        try:
            return session.get(url, **kwargs)
        finally:
            with self._condition:
                # Also throttle after failures so concurrent fallback retries
                # cannot create a burst against the same CDN host.
                self._request_in_progress = False
                self._next_request_at = (
                    time.monotonic() + self.minimum_interval_seconds
                )
                self._condition.notify_all()


class UserMarketCollector:
    def __init__(
        self,
        database: UserBotDatabase,
        *,
        session=None,
        tsetmc_pause_seconds: float = 0.35,
        codal_pause_seconds: float = 4.0,
        tsetmc_request_gate: TSETMCRequestGate | None = None,
    ):
        self.db = database
        self.session = session or requests.Session()
        self.tsetmc_pause_seconds = max(0.0, float(tsetmc_pause_seconds))
        self.codal_pause_seconds = max(1.0, float(codal_pause_seconds))
        self.tsetmc_request_gate = (
            tsetmc_request_gate
            or TSETMCRequestGate(
                minimum_interval_seconds=self.tsetmc_pause_seconds
            )
        )
        self._codal_lock = threading.Lock()
        self._last_codal_request = 0.0
        self._codal_cooldown_until = 0.0
        self._codal_retry_after_header = None
        self._codal_retry_after_seconds = None

        # Keep a Codal 429 cooldown across collector/service restarts. Codal
        # can temporarily block a client IP for much longer than the ordinary
        # polling interval, so restarting the process must not trigger another
        # immediate request.
        cooldown_state = self.db.get_state("codal_rate_limit_state", {})
        if isinstance(cooldown_state, dict):
            try:
                until_epoch = float(cooldown_state.get("cooldown_until_epoch", 0))
            except (TypeError, ValueError):
                until_epoch = 0.0
            remaining = until_epoch - time.time()
            if remaining > 0:
                self._codal_cooldown_until = time.monotonic() + remaining
                self._codal_retry_after_header = cooldown_state.get(
                    "retry_after_header"
                )
                self._codal_retry_after_seconds = cooldown_state.get(
                    "retry_after_seconds"
                )

    def _log(self, level: str, component: str, event: str, result: str, **details):
        self.db.log(
            level=level,
            component=component,
            event=event,
            result=result,
            details=details,
        )

    def close(self):
        close = getattr(self.session, "close", None)
        if callable(close):
            close()

    def _get_json(self, url: str) -> dict:
        priority = (
            "high" if "/Msg/GetMsgByInsCode/" in url else "normal"
        )
        response = self.tsetmc_request_gate.get(
            self.session,
            url,
            priority=priority,
            timeout=20,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "application/json,text/plain,*/*",
                "Referer": "https://tsetmc.ir/",
                "Origin": "https://tsetmc.ir",
            },
        )
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict):
            raise RuntimeError("TSETMC returned an invalid response.")
        return payload

    @staticmethod
    def _tsetmc_external_id(message: dict) -> str:
        value = next(
            (
                str(message[key])
                for key in ("tseMsgIdn", "msgId", "id", "idn")
                if message.get(key) not in (None, "")
            ),
            "",
        )
        if value:
            return value
        raw = json.dumps(message, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def poll_tsetmc_symbol(self, instrument: dict) -> dict:
        ins_code = str(instrument["ins_code"])
        symbol = str(instrument["symbol"])
        payload = self._get_json(
            f"{TSETMC_API_ROOT}/Msg/GetMsgByInsCode/{urllib.parse.quote(ins_code, safe='')}"
        )
        messages = payload.get("msg", [])
        if not isinstance(messages, list):
            raise RuntimeError("TSETMC message list is invalid.")

        ordered = sorted(
            (item for item in messages if isinstance(item, dict)),
            key=lambda item: (
                parse_tsetmc_date(item) or date.max,
                re.sub(r"\D", "", str(item.get("hEven") or "")),
            ),
        )
        state_key = f"tsetmc_seen_{ins_code}"
        previous = self.db.get_state(state_key, None)
        seen = set(previous or [])
        current_ids = [self._tsetmc_external_id(item) for item in ordered]
        new_items = []
        if previous is not None:
            for item in ordered:
                external_id = self._tsetmc_external_id(item)
                if external_id not in seen:
                    new_items.append((external_id, item))

        queued = 0
        for external_id, item in new_items:
            published = parse_tsetmc_date(item)
            raw_clock = re.sub(r"\D", "", str(item.get("hEven") or item.get("time") or ""))[-6:].zfill(6)
            clock = ""
            if raw_clock.strip("0"):
                clock = f"{raw_clock[:2]}:{raw_clock[2:4]}:{raw_clock[4:6]}"
            title = str(item.get("tseTitle") or item.get("title") or "پیام جدید ناظر").strip()[:1000]
            body = str(item.get("tseDesc") or item.get("content") or item.get("desc") or "").strip()[:3000]
            inserted, deliveries = self.db.enqueue_market_message(
                source="tsetmc",
                external_id=external_id,
                ins_code=ins_code,
                symbol=symbol,
                title=title,
                body=body,
                published_at=jalali_datetime_text(published, clock),
                published_epoch=tsetmc_published_epoch(item),
            )
            if inserted:
                queued += deliveries

        self.db.set_state(state_key, list(dict.fromkeys(current_ids + list(seen)))[:5000])
        return {
            "symbol": symbol,
            "messages_seen": len(ordered),
            "new_messages": len(new_items),
            "deliveries_queued": queued,
            "baseline": previous is None,
        }

    def _codal_search(self, symbol: str, page: int = 1) -> dict:
        params = {
            "Audited": "true", "AuditorRef": -1, "Category": -1, "Childs": "false",
            "CompanyState": -1, "CompanyType": -1, "Consolidatable": "true",
            "IsNotAudited": "false", "Length": -1, "LetterType": -1, "Mains": "true",
            "NotAudited": "true", "NotConsolidatable": "true", "PageNumber": max(1, int(page)),
            "Publisher": "false", "ReportingType": -1, "TracingNo": -1, "search": "true",
            "Symbol": symbol, "FromDate": "1300/01/01",
            "ToDate": jdatetime.date.today().strftime("%Y/%m/%d"),
        }
        with self._codal_lock:
            now = time.monotonic()
            if self._codal_cooldown_until > now:
                remaining = max(1, int(self._codal_cooldown_until - now))
                raise CodalRateLimitError(
                    remaining,
                    already_active=True,
                    retry_after_header=self._codal_retry_after_header,
                    retry_after_seconds=self._codal_retry_after_seconds,
                )
            delay = self.codal_pause_seconds - (now - self._last_codal_request)
            if delay > 0:
                time.sleep(delay)
            self._last_codal_request = time.monotonic()
            response = self.session.get(
                CODAL_API_URL,
                params=params,
                timeout=25,
                headers={
                    "User-Agent": USER_AGENT,
                    "Accept": "application/json, text/plain, */*",
                    "Accept-Language": "fa-IR,fa;q=0.9,en;q=0.8",
                    "Referer": "https://www.codal.ir/",
                    "Origin": "https://www.codal.ir",
                },
            )
            if response.status_code == 429:
                retry_after_header = response.headers.get("Retry-After")
                try:
                    retry_after = int(retry_after_header) if retry_after_header else 3600
                except (TypeError, ValueError):
                    retry_after = 3600
                cooldown_seconds = max(60, retry_after)
                cooldown_until_epoch = time.time() + cooldown_seconds
                self._codal_cooldown_until = time.monotonic() + cooldown_seconds
                self._codal_retry_after_header = retry_after_header
                self._codal_retry_after_seconds = retry_after
                self.db.set_state(
                    "codal_rate_limit_state",
                    {
                        "cooldown_until_epoch": cooldown_until_epoch,
                        "retry_after_header": retry_after_header,
                        "retry_after_seconds": retry_after,
                        "cooldown_seconds": cooldown_seconds,
                    },
                )
                raise CodalRateLimitError(
                    cooldown_seconds,
                    already_active=False,
                    retry_after_header=retry_after_header,
                    retry_after_seconds=retry_after,
                )
            response.raise_for_status()
            raw = response.content
        try:
            result = response.json()
        except ValueError:
            result = codal_xml(raw)
        if not isinstance(result, dict) or not isinstance(result.get("Letters"), list):
            result = codal_xml(raw)
        return result

    @staticmethod
    def _codal_external_id(report: dict) -> str:
        value = codal_field(report, "TracingNo", "tracing_no", "tracingNo")
        if value:
            return str(value)
        material = "|".join(
            str(codal_field(report, name))
            for name in (
                "Symbol", "symbol", "Title", "title", "PublishDateTime",
                "SentDateTime", "publishDateTime_Gregorian", "Url", "id",
            )
        )
        return hashlib.sha256(material.encode("utf-8")).hexdigest()

    def poll_codal_symbol(self, instrument: dict) -> dict:
        ins_code = str(instrument["ins_code"])
        symbol = str(instrument["symbol"])
        state_key = f"codal_seen_{ins_code}"
        backfill_key = f"codal_backfill_page_{ins_code}"
        baseline_backfill_key = f"codal_baseline_backfill_{ins_code}"
        partial_baseline_key = f"codal_partial_baseline_since_{ins_code}"
        partial_baseline_since = self.db.get_state(partial_baseline_key, None)
        try:
            partial_baseline_since = (
                float(partial_baseline_since)
                if partial_baseline_since is not None else None
            )
        except (TypeError, ValueError):
            partial_baseline_since = None

        previous = self.db.get_state(state_key, None)
        seen = set(previous or [])
        baseline = previous is None
        baseline_backfill = bool(self.db.get_state(baseline_backfill_key, False))
        suppress_backfill_delivery = baseline_backfill
        pending_page = self.db.get_state(backfill_key, None)
        try:
            pending_page = max(1, int(pending_page)) if pending_page else None
        except (TypeError, ValueError):
            pending_page = None

        # Codal returns 20 results per page, newest first. The regular scan
        # starts at page one and stops at the first page containing known IDs.
        # If a burst exceeds the per-cycle cap, a separate cursor continues the
        # older pages on later cycles. The cursor is shifted by newly discovered
        # head records so page-number pagination does not skip rows when newer
        # reports are inserted between cycles.
        scanned_ids = []
        scanned_set = set()
        latest_new_reports = []
        latest_new_ids = set()
        backfill_new_reports = []
        backfill_new_ids = set()
        pages_read = 0
        total_pages = None
        cutoff = time.time() - USER_BOT_MAX_NOTICE_AGE_SECONDS
        head_truncated = False
        backfill_truncated = False

        def fetch_page(page: int) -> list[dict]:
            nonlocal total_pages, pages_read
            result = self._codal_search(symbol, page=page)
            if total_pages is None and page == 1:
                try:
                    total_count = int(digits_ascii(result.get("Total", 0)).replace(",", ""))
                    if total_count >= 0:
                        total_pages = (
                            total_count + CODAL_PAGE_SIZE - 1
                        ) // CODAL_PAGE_SIZE
                except (TypeError, ValueError):
                    total_pages = None
            reports = result.get("Letters", [])
            if not isinstance(reports, list):
                raise RuntimeError("Codal report list is invalid.")
            pages_read += 1
            return reports

        def inspect_page(reports: list, target: list, target_ids: set):
            page_ids = []
            page_epochs = []
            page_has_known = False
            for report in reports:
                if not isinstance(report, dict):
                    continue
                report_symbol = str(
                    codal_field(report, "Symbol", "symbol") or ""
                ).strip()
                if normalize_symbol(report_symbol) != normalize_symbol(symbol):
                    continue
                external_id = self._codal_external_id(report)
                known_before_page = external_id in seen or external_id in scanned_set
                page_ids.append(external_id)
                epoch = codal_published_epoch(report)
                page_epochs.append(epoch)
                if known_before_page:
                    page_has_known = True
                elif external_id not in target_ids:
                    target_ids.add(external_id)
                    target.append((external_id, report))
                if external_id not in scanned_set:
                    scanned_set.add(external_id)
                    scanned_ids.append(external_id)
            # IDs discovered earlier in the current scan are also known
            # when a later page overlaps because page offsets shifted.
            page_all_known = bool(page_ids) and all(
                external_id in seen or external_id in ids_before_page
                for external_id in page_ids
            )
            page_all_old = bool(page_epochs) and all(
                epoch is not None and epoch < cutoff for epoch in page_epochs
            )
            return {
                "page_ids": page_ids,
                "has_known": page_has_known,
                "all_known": page_all_known,
                "all_old": page_all_old,
            }

        def shift_page_cursor(page: int | None, newly_inserted: int) -> int | None:
            if page is None:
                return None
            offset = (page - 1) * CODAL_PAGE_SIZE + max(0, newly_inserted)
            return offset // CODAL_PAGE_SIZE + 1

        # Latest/head scan. Keep the IDs known before each page so overlapping
        # page boundaries do not cause duplicate work.
        head_next_page = 1
        for page in range(1, CODAL_MAX_PAGES_PER_SYMBOL + 1):
            if total_pages is not None and page > total_pages:
                break
            reports = fetch_page(page)
            ids_before_page = set(seen) | set(scanned_set)
            inspected = inspect_page(reports, latest_new_reports, latest_new_ids)
            head_next_page = page + 1
            if not reports or not inspected["page_ids"]:
                break
            if inspected["has_known"] or inspected["all_old"]:
                break
            if total_pages is not None and page >= total_pages:
                break
            if len(reports) < CODAL_PAGE_SIZE:
                break
            if page == CODAL_MAX_PAGES_PER_SYMBOL:
                head_truncated = True

        # Move the continuation cursor by all new IDs observed in the head
        # pages. If the head itself reached the cap, resume at the earliest
        # unscanned page rather than skipping the range between old cursors.
        shifted_pending_page = shift_page_cursor(
            pending_page, len(latest_new_ids)
        )
        if head_truncated:
            next_page = head_next_page
            if shifted_pending_page is not None:
                pending_page = min(next_page, shifted_pending_page)
            else:
                pending_page = next_page
        else:
            pending_page = shifted_pending_page

        # Continue older pages within the same total per-symbol request budget.
        # During a multi-cycle initial baseline, these continuation pages are
        # marked seen but never delivered as historical backlog.
        if pending_page is not None and pages_read < CODAL_MAX_PAGES_PER_SYMBOL:
            page = pending_page
            while pages_read < CODAL_MAX_PAGES_PER_SYMBOL:
                if total_pages is not None and page > total_pages:
                    pending_page = None
                    break
                reports = fetch_page(page)
                ids_before_page = set(seen) | set(scanned_set)
                inspected = inspect_page(
                    reports, backfill_new_reports, backfill_new_ids
                )
                if not reports or not inspected["page_ids"]:
                    pending_page = None
                    break
                if inspected["all_known"] or inspected["all_old"]:
                    pending_page = None
                    break
                if total_pages is not None and page >= total_pages:
                    pending_page = None
                    break
                if len(reports) < CODAL_PAGE_SIZE:
                    pending_page = None
                    break
                page += 1
                pending_page = page
            if pending_page is not None and pages_read >= CODAL_MAX_PAGES:
                backfill_truncated = True

        if head_truncated and pending_page is None:
            pending_page = head_next_page
        pagination_truncated = bool(head_truncated or backfill_truncated)

        # Only the first successful observation is an unconditional baseline.
        # If that baseline needed multiple cycles, continuation rows are also
        # suppressed. Fresh rows arriving meanwhile on page one are still
        # eligible and can be sent normally on subsequent polls.
        if baseline and pending_page is not None:
            baseline_backfill = True
        elif baseline and pending_page is None:
            baseline_backfill = False
        elif baseline_backfill and pending_page is None:
            baseline_backfill = False

        candidates = []
        if not baseline:
            candidates.extend(latest_new_reports)
            if not suppress_backfill_delivery:
                candidates.extend(backfill_new_reports)

        if partial_baseline_since is not None:
            candidates = [
                (external_id, report)
                for external_id, report in candidates
                if (
                    codal_published_epoch(report) is not None
                    and codal_published_epoch(report) >= partial_baseline_since
                )
            ]

        # De-duplicate and enqueue oldest first, regardless of which cursor
        # phase found the report.
        unique_candidates = {}
        for external_id, report in candidates:
            unique_candidates.setdefault(external_id, report)
        ordered_candidates = sorted(
            unique_candidates.items(),
            key=lambda item: codal_published_epoch(item[1]) or 0,
        )

        queued = 0
        for external_id, report in ordered_candidates:
            title = str(
                codal_field(report, "Title", "title") or "اطلاعیه جدید کدال"
            ).strip()[:1000]
            company = str(
                codal_field(report, "CompanyName", "company") or ""
            ).strip()[:500]
            link = str(codal_field(report, "Url", "url") or "").strip()
            if link and not link.startswith("http"):
                link = "https://www.codal.ir/" + link.lstrip("/")
            if not link:
                link = "https://www.codal.ir/"
            inserted, deliveries = self.db.enqueue_market_message(
                source="codal",
                external_id=external_id,
                ins_code=ins_code,
                symbol=symbol,
                title=title,
                body=company,
                published_at=codal_datetime_text(report),
                url=link,
                published_epoch=codal_published_epoch(report),
            )
            if inserted:
                queued += deliveries

        self.db.set_state(
            state_key,
            list(dict.fromkeys(scanned_ids + list(seen)))[:5000],
        )
        self.db.set_state(backfill_key, pending_page)
        self.db.set_state(baseline_backfill_key, baseline_backfill)
        if (
            partial_baseline_since is not None
            and pending_page is None
            and not pagination_truncated
        ):
            self.db.set_state(partial_baseline_key, None)
        return {
            "symbol": symbol,
            "reports_seen": len(scanned_ids),
            "new_reports": len(ordered_candidates),
            "deliveries_queued": queued,
            "baseline": baseline,
            "pages_read": pages_read,
            "pagination_truncated": pagination_truncated,
            "backfill_pending": pending_page is not None,
            "baseline_backfill": baseline_backfill,
        }

    def poll_tsetmc(self) -> dict:
        instruments = self.db.get_subscribed_symbols()
        summary = {"symbols": len(instruments), "new_messages": 0, "deliveries_queued": 0, "errors": 0}
        for instrument in instruments:
            try:
                result = self.poll_tsetmc_symbol(instrument)
                summary["new_messages"] += result["new_messages"]
                summary["deliveries_queued"] += result["deliveries_queued"]
                self._log(
                    "INFO", "tsetmc_collector",
                    "symbol_poll_completed",
                    "baseline" if result["baseline"] else "ok",
                    symbol=result["symbol"],
                    messages_seen=result["messages_seen"],
                    new_messages=result["new_messages"],
                    deliveries_queued=result["deliveries_queued"],
                )
            except Exception as exc:
                summary["errors"] += 1
                self._log(
                    "ERROR", "tsetmc_collector", "symbol_poll_failed", "error",
                    symbol=str(instrument.get("symbol", "")),
                    error_type=type(exc).__name__,
                )
            # The shared request gate enforces the inter-request pause and
            # lets the next high-priority observer request queue immediately.
        self._log(
            "INFO" if summary["errors"] == 0 else "WARNING",
            "tsetmc_collector", "poll_cycle_completed",
            "ok" if summary["errors"] == 0 else "partial",
            **summary,
        )
        return summary

    def poll_codal(self) -> dict:
        instruments = self.db.get_subscribed_symbols()
        unique_by_symbol = {}
        for instrument in instruments:
            unique_by_symbol.setdefault(normalize_symbol(instrument["symbol"]), instrument)
        instruments = list(unique_by_symbol.values())
        summary = {
            "symbols": len(instruments),
            "new_reports": 0,
            "deliveries_queued": 0,
            "errors": 0,
            "pagination_truncated_symbols": 0,
            "rate_limited": False,
            "cooldown_seconds": 0,
            "symbols_skipped_rate_limit": 0,
            "failed_symbols": [],
        }
        for index, instrument in enumerate(instruments):
            try:
                result = self.poll_codal_symbol(instrument)
                summary["new_reports"] += result["new_reports"]
                summary["deliveries_queued"] += result["deliveries_queued"]
                if result["pagination_truncated"]:
                    summary["pagination_truncated_symbols"] += 1
                partial_symbol = result["pagination_truncated"]
                self._log(
                    "WARNING" if partial_symbol else "INFO",
                    "codal_collector",
                    "symbol_poll_completed",
                    (
                        "baseline" if result["baseline"]
                        else "partial" if partial_symbol
                        else "ok"
                    ),
                    symbol=result["symbol"],
                    reports_seen=result["reports_seen"],
                    new_reports=result["new_reports"],
                    deliveries_queued=result["deliveries_queued"],
                    pages_read=result["pages_read"],
                    pagination_truncated=partial_symbol,
                )
            except CodalRateLimitError as exc:
                summary["rate_limited"] = True
                summary["cooldown_seconds"] = exc.cooldown_seconds
                summary["symbols_skipped_rate_limit"] = len(instruments) - index - (0 if exc.already_active else 1)
                # The current symbol failed (or was not attempted when the
                # cooldown was already active); later symbols were not scanned.
                # Keep previously successful symbols out of the fallback set.
                summary["failed_symbols"] = list(dict.fromkeys(
                    summary["failed_symbols"]
                    + [
                        str(item.get("symbol", ""))
                        for item in instruments[index:]
                    ]
                ))
                self._log(
                    "WARNING", "codal_collector", "rate_limit_cooldown",
                    "cooldown", symbol=str(instrument.get("symbol", "")),
                    http_status=429 if not exc.already_active else None,
                    retry_after_header=exc.retry_after_header,
                    retry_after_seconds=exc.retry_after_seconds,
                    cooldown_seconds=exc.cooldown_seconds,
                    cooldown_already_active=exc.already_active,
                    symbols_skipped=summary["symbols_skipped_rate_limit"],
                )
                # A 429 applies to the whole Codal endpoint, not just this symbol.
                # Do not keep iterating and create one misleading error per symbol.
                break
            except Exception as exc:
                summary["errors"] += 1
                summary["failed_symbols"].append(str(instrument.get("symbol", "")))
                response = getattr(exc, "response", None)
                self._log(
                    "ERROR", "codal_collector", "symbol_poll_failed", "error",
                    symbol=str(instrument.get("symbol", "")),
                    error_type=type(exc).__name__,
                    http_status=getattr(response, "status_code", None),
                )
        partial = (
            summary["errors"] > 0
            or summary["pagination_truncated_symbols"] > 0
            or summary["rate_limited"]
        )
        cycle_result = (
            "rate_limited" if summary["rate_limited"]
            else "partial" if partial
            else "ok"
        )
        self._log(
            "WARNING" if partial else "INFO",
            "codal_collector", "poll_cycle_completed",
            cycle_result,
            **summary,
        )
        return summary

    def _consume_prepared_codal_reports(
        self, instrument: dict, reports: list[dict]
    ) -> dict:
        """Consume TSETMC's Codal prepared-data rows with the same safe-start gate."""
        ins_code = str(instrument["ins_code"])
        symbol = str(instrument["symbol"])
        normalized_symbol = normalize_symbol(symbol)
        state_key = f"codal_seen_{ins_code}"
        previous = self.db.get_state(state_key, None)
        seen = set(str(value) for value in (previous or []))
        baseline = previous is None
        partial_baseline_key = f"codal_partial_baseline_since_{ins_code}"
        partial_baseline_since = self.db.get_state(partial_baseline_key, None)
        try:
            partial_baseline_since = (
                float(partial_baseline_since)
                if partial_baseline_since is not None else None
            )
        except (TypeError, ValueError):
            partial_baseline_since = None

        unique_reports = {}
        for report in reports:
            if not isinstance(report, dict):
                continue
            report_symbol = str(codal_field(report, "symbol", "Symbol") or "")
            if normalize_symbol(report_symbol) != normalized_symbol:
                continue
            external_id = self._codal_external_id(report)
            unique_reports.setdefault(external_id, report)

        current_ids = list(unique_reports)
        new_reports = [
            (external_id, report)
            for external_id, report in unique_reports.items()
            if not baseline and external_id not in seen
        ]
        # The global feed is only a partial snapshot. On recovery to a complete
        # per-symbol feed, suppress records published before that snapshot while
        # still allowing genuinely new publications to be delivered.
        if partial_baseline_since is not None:
            new_reports = [
                (external_id, report)
                for external_id, report in new_reports
                if (
                    codal_published_epoch(report) is not None
                    and codal_published_epoch(report) >= partial_baseline_since
                )
            ]
        new_reports.sort(key=lambda pair: codal_published_epoch(pair[1]) or 0)

        queued = 0
        for external_id, report in new_reports:
            title = str(
                codal_field(report, "title", "Title") or "اطلاعیه جدید کدال"
            ).strip()[:1000]
            company = str(
                codal_field(report, "name", "CompanyName", "company") or ""
            ).strip()[:500]
            epoch = codal_published_epoch(report)
            tracing_no = codal_field(report, "tracingNo", "TracingNo", "tracing_no")
            link = "https://www.codal.ir/"
            if tracing_no:
                link = (
                    "https://www.codal.ir/ReportList.aspx?search&TracingNo="
                    + urllib.parse.quote(str(tracing_no), safe="")
                )
            inserted, deliveries = self.db.enqueue_market_message(
                source="codal",
                external_id=external_id,
                ins_code=ins_code,
                symbol=symbol,
                title=title,
                body=company,
                published_at=codal_datetime_text(report),
                url=link,
                published_epoch=epoch,
            )
            if inserted:
                queued += deliveries

        self.db.set_state(
            state_key,
            list(dict.fromkeys(current_ids + list(seen)))[:5000],
        )
        return {
            "symbol": symbol,
            "reports_seen": len(unique_reports),
            "new_reports": len(new_reports),
            "deliveries_queued": queued,
            "baseline": baseline,
        }

    def _poll_codal_prepared_symbol(self, instrument: dict) -> dict:
        """Second-choice source: the TSETMC CDN feed for a single instrument."""
        ins_code = urllib.parse.quote(str(instrument["ins_code"]), safe="")
        url = f"{TSETMC_API_ROOT}/Codal/GetPreparedDataByInsCode/20/{ins_code}"
        payload = self._get_json(url)
        reports = payload.get("preparedData")
        if not isinstance(reports, list):
            raise RuntimeError("TSETMC Codal prepared-data list is invalid.")
        result = self._consume_prepared_codal_reports(instrument, reports)
        partial_baseline_key = f"codal_partial_baseline_since_{instrument['ins_code']}"
        # A response shorter than the endpoint's 20-row cap is a complete
        # per-symbol snapshot, so the partial-baseline guard can be retired.
        if (
            self.db.get_state(partial_baseline_key, None) is not None
            and len(reports) < 20
        ):
            self.db.set_state(partial_baseline_key, None)
        return result

    def _poll_codal_prepared_global(
        self, instruments: list[dict]
    ) -> dict:
        """Last-choice source: one global TSETMC feed, filtered to failed symbols."""
        # Capture the start of this partial snapshot. The feed contains only
        # the latest 100 rows globally, not a complete view for each symbol.
        snapshot_started_epoch = time.time()
        payload = self._get_json(f"{TSETMC_API_ROOT}/Codal/GetPreparedData/100")
        reports = payload.get("preparedData")
        if not isinstance(reports, list):
            raise RuntimeError("TSETMC global Codal prepared-data list is invalid.")

        by_symbol = {}
        for instrument in instruments:
            by_symbol.setdefault(normalize_symbol(instrument["symbol"]), instrument)
        grouped = {str(item["ins_code"]): [] for item in instruments}
        for report in reports:
            if not isinstance(report, dict):
                continue
            key = normalize_symbol(codal_field(report, "symbol", "Symbol"))
            instrument = by_symbol.get(key)
            if instrument is not None:
                grouped[str(instrument["ins_code"])].append(report)

        summary = {
            "symbols": len(instruments),
            "reports_seen": 0,
            "new_reports": 0,
            "deliveries_queued": 0,
            "errors": 0,
        }
        for instrument in instruments:
            try:
                result = self._consume_prepared_codal_reports(
                    instrument, grouped[str(instrument["ins_code"])]
                )
                partial_baseline_key = (
                    f"codal_partial_baseline_since_{instrument['ins_code']}"
                )
                if (
                    result["baseline"]
                    and self.db.get_state(partial_baseline_key, None) is None
                ):
                    self.db.set_state(partial_baseline_key, snapshot_started_epoch)
                summary["reports_seen"] += result["reports_seen"]
                summary["new_reports"] += result["new_reports"]
                summary["deliveries_queued"] += result["deliveries_queued"]
                self._log(
                    "INFO", "codal_fallback", "global_symbol_poll_completed",
                    "baseline" if result["baseline"] else "ok",
                    symbol=result["symbol"],
                    reports_seen=result["reports_seen"],
                    new_reports=result["new_reports"],
                    deliveries_queued=result["deliveries_queued"],
                )
            except Exception as exc:
                summary["errors"] += 1
                self._log(
                    "ERROR", "codal_fallback", "global_symbol_poll_failed", "error",
                    symbol=str(instrument.get("symbol", "")),
                    error_type=type(exc).__name__,
                )
        return summary

    def poll_codal_with_fallback(self) -> dict:
        """Try Codal search, then per-instrument TSETMC, then global TSETMC."""
        primary = self.poll_codal()
        failed_keys = {
            normalize_symbol(value)
            for value in primary.get("failed_symbols", [])
            if value
        }
        if not failed_keys:
            primary.update({
                "fallback_used": False,
                "fallback_source": "codal_search",
                "fallback_new_reports": 0,
                "fallback_deliveries_queued": 0,
                "fallback_errors": 0,
            })
            return primary

        all_instruments = self.db.get_subscribed_symbols()
        unique_by_symbol = {}
        for instrument in all_instruments:
            unique_by_symbol.setdefault(normalize_symbol(instrument["symbol"]), instrument)
        fallback_instruments = [
            item for key, item in unique_by_symbol.items() if key in failed_keys
        ]
        per_symbol_failed = []
        fallback_summary = {
            "symbols": len(fallback_instruments),
            "new_reports": 0,
            "deliveries_queued": 0,
            "errors": 0,
        }

        for instrument in fallback_instruments:
            try:
                result = self._poll_codal_prepared_symbol(instrument)
                fallback_summary["new_reports"] += result["new_reports"]
                fallback_summary["deliveries_queued"] += result["deliveries_queued"]
                self._log(
                    "INFO", "codal_fallback", "prepared_symbol_poll_completed",
                    "baseline" if result["baseline"] else "ok",
                    symbol=result["symbol"],
                    reports_seen=result["reports_seen"],
                    new_reports=result["new_reports"],
                    deliveries_queued=result["deliveries_queued"],
                )
            except Exception as exc:
                fallback_summary["errors"] += 1
                per_symbol_failed.append(instrument)
                self._log(
                    "WARNING", "codal_fallback", "prepared_symbol_poll_failed", "fallback",
                    symbol=str(instrument.get("symbol", "")),
                    error_type=type(exc).__name__,
                    http_status=getattr(getattr(exc, "response", None), "status_code", None),
                )
            if self.tsetmc_pause_seconds:
                time.sleep(self.tsetmc_pause_seconds)

        global_summary = {
            "symbols": 0,
            "reports_seen": 0,
            "new_reports": 0,
            "deliveries_queued": 0,
            "errors": 0,
        }
        global_used = False
        if per_symbol_failed:
            try:
                global_summary = self._poll_codal_prepared_global(per_symbol_failed)
                global_used = True
            except Exception as exc:
                global_summary["errors"] = len(per_symbol_failed)
                self._log(
                    "ERROR", "codal_fallback", "global_feed_failed", "error",
                    error_type=type(exc).__name__,
                    http_status=getattr(getattr(exc, "response", None), "status_code", None),
                )

        primary.update({
            "fallback_used": True,
            "fallback_source": (
                "tsetmc_by_inscode+global" if global_used
                else "tsetmc_by_inscode"
            ),
            "fallback_new_reports": (
                fallback_summary["new_reports"] + global_summary["new_reports"]
            ),
            "fallback_deliveries_queued": (
                fallback_summary["deliveries_queued"] + global_summary["deliveries_queued"]
            ),
            "fallback_errors": global_summary["errors"] if global_used else fallback_summary["errors"],
            "fallback_by_inscode_errors": fallback_summary["errors"],
            "fallback_symbols": fallback_summary["symbols"],
            "global_fallback_errors": global_summary["errors"],
        })
        self._log(
            "WARNING" if primary.get("rate_limited") or primary.get("fallback_errors") else "INFO",
            "codal_fallback",
            "provider_chain_completed",
            "partial" if primary.get("fallback_errors") else primary["fallback_source"],
            primary_source_failed_symbols=sorted(failed_keys),
            fallback_source=primary["fallback_source"],
            fallback_new_reports=primary["fallback_new_reports"],
            fallback_deliveries_queued=primary["fallback_deliveries_queued"],
            fallback_errors=primary["fallback_errors"],
        )
        return primary

