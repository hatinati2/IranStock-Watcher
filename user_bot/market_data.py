"""Independent TSETMC and Codal collectors for user-bot subscriptions.

The collectors never read the manager watchlist or write to the manager database.
"""
from __future__ import annotations

import hashlib
import json
import random
import re
import threading
import time
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import date, datetime, time as datetime_time, timedelta, timezone

TEHRAN_TZ = timezone(timedelta(hours=3, minutes=30))

import jdatetime
import requests
from requests.adapters import HTTPAdapter
from requests.utils import select_proxy

from user_bot.database import UserBotDatabase
from user_bot.api_providers import (
    BRsAPI_CODAL_URL,
    BRsAPI_REQUEST_GATE_PATH,
    BRsAPI_MIN_REQUEST_GAP_SECONDS,
    DEFAULT_API_PROVIDERS_PATH,
    DEFAULT_SETTINGS as DEFAULT_API_PROVIDER_SETTINGS,
    brsapi_request_slot,
    fetch_brsapi_observer_messages,
    read_api_provider_settings,
)

TSETMC_API_ROOT = "https://cdn.tsetmc.com/api"
CODAL_API_URL = "https://search.codal.ir/api/search/v2/q"
CODAL_PAGE_SIZE = 20
CODAL_MAX_PAGES_PER_SYMBOL = 10
TSETMC_STATE_TOP_LIMIT = 500
TSETMC_STATE_CURSOR_KEY = "tsetmc_state_seen_ids"
TSETMC_GLOBAL_MESSAGE_CURSOR_KEY = "tsetmc_global_message_seen_ids"
TSETMC_FLOW_LIMIT = 300
BRSAPI_PAGE_SIZE = 20
BRSAPI_HEAD_PAGES_PER_CYCLE = 5
BRSAPI_BACKFILL_PAGES_PER_CYCLE = 5
USER_BOT_MAX_NOTICE_AGE_SECONDS = 72 * 60 * 60
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "Chrome/126 Safari/537.36"
)



class TSETMCStateRoutingAdapter(HTTPAdapter):
    """Route TSETMC API requests through the hostname or one of three pinned IPs.

    For pinned-IP routes the URL and TLS hostname remain cdn.tsetmc.com. The
    TCP connection is directed to the selected IP, while SNI, certificate
    verification and the HTTP Host header continue to use the original host.
    """

    ROUTES = (
        ("DOMAIN-DNS", None),
        ("IP-212.16.75.245", "212.16.75.245"),
        ("IP-86.104.39.108", "86.104.39.108"),
        ("IP-94.182.113.115", "94.182.113.115"),
    )

    def __init__(self):
        super().__init__(max_retries=0)
        self._route_lock = threading.Lock()
        self._forced_route = None
        self._last_route = ("DOMAIN-DNS", None)
        self._preferred_route = None

    @classmethod
    def routes_in_random_order(cls):
        routes = list(cls.ROUTES)
        random.SystemRandom().shuffle(routes)
        return routes

    def routes_with_preferred(self):
        """Try the last successful route first while retaining random failover."""
        routes = self.routes_in_random_order()
        with self._route_lock:
            preferred = self._preferred_route
        if preferred in routes:
            routes.remove(preferred)
            routes.insert(0, preferred)
        return routes

    def mark_route_success(self):
        """Remember the actual successful route so its pooled TLS connection can be reused."""
        route = self.last_route()
        if route[0] == "DOMAIN-DNS-PROXY":
            route = ("DOMAIN-DNS", None)
        with self._route_lock:
            self._preferred_route = route if route in self.ROUTES else None

    def mark_route_failure(self):
        """Forget a preferred route when it produces a request failure."""
        route = self.last_route()
        if route[0] == "DOMAIN-DNS-PROXY":
            route = ("DOMAIN-DNS", None)
        with self._route_lock:
            if self._preferred_route == route:
                self._preferred_route = None

    def set_route(self, route):
        with self._route_lock:
            self._forced_route = tuple(route)
            self._last_route = tuple(route)

    def clear_route(self):
        with self._route_lock:
            self._forced_route = None

    def last_route(self):
        with self._route_lock:
            return tuple(self._last_route)

    def get_connection_with_tls_context(
        self, request, verify, proxies=None, cert=None
    ):
        parsed = urllib.parse.urlsplit(request.url)
        if (
            parsed.scheme.lower() != "https"
            or (parsed.hostname or "").lower() != "cdn.tsetmc.com"
            or not parsed.path.startswith("/api/")
        ):
            return super().get_connection_with_tls_context(
                request, verify, proxies=proxies, cert=cert
            )

        with self._route_lock:
            route = self._forced_route
        if route is None:
            route = random.SystemRandom().choice(self.ROUTES)

        route_name, route_ip = route
        original_host = parsed.hostname
        proxy = select_proxy(request.url, proxies)

        # A proxy resolves the destination itself, so client-side IP pinning
        # cannot be honored. Keep the normal hostname route in that case.
        if proxy and route_ip:
            route_name, route_ip = "DOMAIN-DNS-PROXY", None

        with self._route_lock:
            self._last_route = (route_name, route_ip)

        # Explicit Host is required when the underlying connection pool is
        # keyed by an IP. It does not change TLS SNI or certificate checking.
        request.headers["Host"] = original_host

        if route_ip is None:
            return super().get_connection_with_tls_context(
                request, verify, proxies=proxies, cert=cert
            )

        host_params, pool_kwargs = self.build_connection_pool_key_attributes(
            request, verify, cert
        )
        host_params = dict(host_params)
        pool_kwargs = dict(pool_kwargs)
        host_params["host"] = route_ip
        pool_kwargs["server_hostname"] = original_host
        pool_kwargs["assert_hostname"] = original_host

        if proxy:
            # Defensive fallback; the proxy case above normally takes the
            # hostname branch, but retain correct behavior if selection changes.
            return super().get_connection_with_tls_context(
                request, verify, proxies=proxies, cert=cert
            )

        return self.poolmanager.connection_from_host(
            **host_params, pool_kwargs=pool_kwargs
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
    if published is None or len(raw_clock) < 5 or not raw_clock.strip("0"):
        return None
    # TSETMC often serializes times like 06:01:30 as integer 60130.
    raw_clock = raw_clock[-6:].zfill(6)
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
        api_providers_config_path: str | None = None,
        api_providers_gate_path: str | None = None,
    ):
        self.db = database
        self.session = session or requests.Session()
        self._tsetmc_state_route_adapter = None
        self._last_tsetmc_state_request_info = {}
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
        self.api_providers_config_path = (
            api_providers_config_path or str(DEFAULT_API_PROVIDERS_PATH)
        )
        self.api_providers_gate_path = (
            api_providers_gate_path or str(BRsAPI_REQUEST_GATE_PATH)
        )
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
        # The state endpoint can be slow while building its top-500 response.
        # Allow a little more read time, but keep it below the observer-feed
        # timeout so it cannot monopolize the shared TSETMC request gate.
        timeout = (3.05, 12.0) if "/MarketData/GetInstrumentStateTop/" in url else 20
        priority = (
            "high"
            if (
                "/Msg/GetMsgByInsCode/" in url
                or "/Msg/GetMsgByFlow/" in url
                or "/MarketData/GetInstrumentStateTop/" in url
            )
            else "normal"
        )
        response = self.tsetmc_request_gate.get(
            self.session,
            url,
            priority=priority,
            timeout=timeout,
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


    def enable_tsetmc_state_route_rotation(self) -> bool:
        """Enable four-route rotation for this collector's state endpoint only."""
        if not isinstance(self.session, requests.Session):
            return False
        adapter = TSETMCStateRoutingAdapter()
        self.session.mount("https://cdn.tsetmc.com/", adapter)
        self._tsetmc_state_route_adapter = adapter
        return True

    @staticmethod
    def _is_retryable_tsetmc_state_error(exc) -> bool:
        if isinstance(exc, requests.exceptions.SSLError):
            return False
        if isinstance(exc, requests.exceptions.Timeout):
            return True
        if isinstance(exc, requests.exceptions.ConnectionError):
            return True
        if isinstance(exc, requests.exceptions.HTTPError):
            response = getattr(exc, "response", None)
            return getattr(response, "status_code", None) in {
                500, 502, 503, 504
            }
        return False

    def _get_state_top_json(self, url: str) -> dict:
        """Try a random state route, then one different route on transient failure."""
        adapter = self._tsetmc_state_route_adapter
        self._last_tsetmc_state_request_info = {}
        if adapter is None:
            return self._get_json(url)

        route_order = adapter.routes_in_random_order()
        max_attempts = min(2, len(route_order))
        failures = []

        for attempt, route in enumerate(route_order[:max_attempts], start=1):
            adapter.set_route(route)
            try:
                payload = self._get_json(url)
            except requests.RequestException as exc:
                route_name, route_ip = adapter.last_route()
                failure = {
                    "route": route_name,
                    "ip": route_ip or "dns",
                    "error_type": type(exc).__name__,
                }
                response = getattr(exc, "response", None)
                status = getattr(response, "status_code", None)
                if status is not None:
                    failure["http_status"] = status
                failures.append(failure)

                try:
                    exc.tsetmc_route = route_name
                    exc.tsetmc_route_ip = route_ip or "dns"
                    exc.tsetmc_route_attempts = attempt
                    exc.tsetmc_routes_tried = list(failures)
                except Exception:
                    pass

                if (
                    attempt < max_attempts
                    and self._is_retryable_tsetmc_state_error(exc)
                ):
                    continue
                raise
            finally:
                adapter.clear_route()

            route_name, route_ip = adapter.last_route()
            info = {
                "state_request_route": route_name,
                "state_request_ip": route_ip or "dns",
                "state_request_attempts": attempt,
            }
            if failures:
                info["state_request_fallback_errors"] = failures
            self._last_tsetmc_state_request_info = info
            return payload

        raise RuntimeError("TSETMC state endpoint failed without a response.")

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

        state_key = f"tsetmc_seen_{ins_code}"
        previous = self.db.get_state(state_key, None)
        seen = set(str(value) for value in (previous or []))

        # The CDN response contains the full notice history for an instrument.
        # Walk it once: the previous implementation sorted every historical
        # row and then traversed it twice more to build IDs and detect updates.
        # Only unseen notices need chronological sorting before delivery.
        current_ids = []
        current_id_set = set()
        new_items = []
        messages_seen = 0
        now_epoch = time.time()
        recent_cutoff_epoch = now_epoch - USER_BOT_MAX_NOTICE_AGE_SECONDS
        for index, item in enumerate(messages):
            if not isinstance(item, dict):
                continue
            messages_seen += 1
            external_id = self._tsetmc_external_id(item)
            if external_id not in current_id_set:
                current_ids.append(external_id)
                current_id_set.add(external_id)

            published_epoch = tsetmc_published_epoch(item)
            is_recent_notice = (
                published_epoch is not None
                and published_epoch >= recent_cutoff_epoch
                and published_epoch <= now_epoch + 300
            )
            if external_id in seen and not is_recent_notice:
                continue
            if previous is None and not is_recent_notice:
                # First scan is a history baseline: suppress old history, but do
                # not silently discard notices that are still within the normal
                # notification-age window.
                seen.add(external_id)
                continue

            # The cursor is not a delivery ledger. A previous baseline may have
            # marked a recent notice as seen without persisting it in the durable
            # message table; recent IDs are reconsidered until stored.
            seen.add(external_id)
            published = parse_tsetmc_date(item)
            raw_clock = re.sub(
                r"\D", "", str(item.get("hEven") or item.get("time") or "")
            )[-6:]
            sort_key = (published or date.max, raw_clock, index)
            new_items.append((sort_key, external_id, item))

        # The durable message table has a UNIQUE(source, external_id) index.
        # Use it in bounded batches to skip IDs that were already stored but
        # dropped from the old 5,000-ID cursor. This avoids thousands of
        # per-message SQLite connections after a truncated cursor.
        already_stored = self.db.existing_market_message_ids(
            "tsetmc", [external_id for _key, external_id, _item in new_items]
        )
        if already_stored:
            new_items = [
                entry for entry in new_items if entry[1] not in already_stored
            ]

        new_items.sort(key=lambda entry: entry[0])

        queued = 0
        inserted_messages = 0
        for _sort_key, external_id, item in new_items:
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
                inserted_messages += 1
                queued += deliveries

        # Keep the complete set of IDs returned by the source. A hard 5,000-ID
        # truncation made instruments with larger histories reprocess the same
        # older notices on every polling cycle. IDs omitted by a temporary
        # source-history shift remain protected by the message table's UNIQUE
        # constraint and the batched existing-ID check above.
        self.db.set_state(state_key, current_ids)
        return {
            "symbol": symbol,
            "messages_seen": messages_seen,
            "new_messages": inserted_messages,
            "already_stored_skipped": len(already_stored),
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

    def poll_tsetmc_state_changes(self, instruments: list[dict] | None = None) -> dict:
        """Collect recent market-wide instrument-state changes once per cycle.

        The first successful poll seeds the cursor without sending historical
        state changes. Later polls only enqueue newly observed IDs for symbols
        currently subscribed by at least one user.
        """
        instruments = (
            self.db.get_subscribed_symbols() if instruments is None else instruments
        )
        subscribed_by_ins_code = {
            str(item.get("ins_code") or ""): item
            for item in instruments
            if str(item.get("ins_code") or "")
        }
        result = {
            "state_rows_seen": 0,
            "state_rows_new": 0,
            "state_messages_new": 0,
            "state_deliveries_queued": 0,
            "state_messages_skipped_existing": 0,
            "state_baseline": False,
        }
        if not subscribed_by_ins_code:
            return result

        payload = self._get_state_top_json(
            f"{TSETMC_API_ROOT}/MarketData/GetInstrumentStateTop/{TSETMC_STATE_TOP_LIMIT}"
        )
        result.update(self._last_tsetmc_state_request_info)
        rows = payload.get("instrumentState", [])
        if not isinstance(rows, list):
            raise RuntimeError("TSETMC instrument-state list is invalid.")
        result["state_rows_seen"] = len(rows)

        current_ids = []
        current_id_set = set()
        valid_rows = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            raw_id = digits_ascii(row.get("idn")).strip()
            if not raw_id.isdigit() or int(raw_id) <= 0:
                # The single-row empty response from the per-day endpoint uses
                # idn=0 and insCode=0; ignore that sentinel if it appears here.
                continue
            external_id = str(int(raw_id))
            if external_id in current_id_set:
                continue
            current_id_set.add(external_id)
            current_ids.append(external_id)
            valid_rows.append((external_id, row))

        # An empty/malformed response is not a valid baseline and must not
        # reset the cursor; retry it on the next scheduled cycle.
        if not valid_rows:
            return result

        previous = self.db.get_state(TSETMC_STATE_CURSOR_KEY, None)
        valid_previous = (
            isinstance(previous, list)
            and bool(previous)
            and all(
                str(value).strip().isdigit() and int(str(value).strip()) > 0
                for value in previous
            )
        )
        if not valid_previous:
            # Missing, empty or malformed cursors must baseline rather than
            # risk sending up to 500 historical rows as new notifications.
            self.db.set_state(TSETMC_STATE_CURSOR_KEY, current_ids)
            result["state_baseline"] = True
            return result

        previous_ids = {str(int(value)) for value in previous}
        new_rows = [
            (external_id, row)
            for external_id, row in valid_rows
            if external_id not in previous_ids
        ]
        result["state_rows_new"] = len(new_rows)

        pending = []
        for external_id, row in new_rows:
            ins_code = str(row.get("insCode") or "").strip()
            instrument = subscribed_by_ins_code.get(ins_code)
            if instrument is None:
                continue

            published = parse_tsetmc_date(row)
            published_epoch = tsetmc_published_epoch(row)
            if published is None or published_epoch is None:
                continue

            raw_clock = re.sub(
                r"\D", "", digits_ascii(row.get("hEven") or "")
            )[-6:].zfill(6)
            clock = f"{raw_clock[:2]}:{raw_clock[2:4]}:{raw_clock[4:6]}"
            symbol = str(instrument.get("symbol") or row.get("lVal18AFC") or "").strip()
            if not symbol:
                continue

            status_title = str(
                row.get("cEtavalTitle") or row.get("cEtaval") or "نامشخص"
            ).strip()
            body = f"وضعیت نماد به «{status_title}» تغییر کرد."
            under_supervision = digits_ascii(row.get("underSupervision")).strip().casefold()
            if under_supervision not in {"", "0", "false", "no"}:
                body += "\nاین نماد تحت نظارت است."

            pending.append({
                "external_id": f"state-change:{external_id}",
                "ins_code": ins_code,
                "symbol": symbol,
                "title": f"تغییر وضعیت نماد {symbol}",
                "body": body,
                "published_at": jalali_datetime_text(published, clock),
                "published_epoch": published_epoch,
                "sort_key": (published_epoch, int(external_id)),
            })

        pending.sort(key=lambda item: item["sort_key"])
        existing = self.db.existing_market_message_ids(
            "tsetmc", [item["external_id"] for item in pending]
        )
        result["state_messages_skipped_existing"] = len(existing)

        for item in pending:
            if item["external_id"] in existing:
                continue
            inserted, deliveries = self.db.enqueue_market_message(
                source="tsetmc",
                external_id=item["external_id"],
                ins_code=item["ins_code"],
                symbol=item["symbol"],
                title=item["title"],
                body=item["body"],
                published_at=item["published_at"],
                published_epoch=item["published_epoch"],
            )
            if inserted:
                result["state_messages_new"] += 1
                result["state_deliveries_queued"] += deliveries

        # The endpoint is a rolling top-N list, not a paginated history. Keep
        # only its current IDs; the durable messages table protects against a
        # row reappearing after it falls out of the top-N window.
        self.db.set_state(TSETMC_STATE_CURSOR_KEY, current_ids)
        return result

    def poll_tsetmc(self) -> dict:
        """Collect the latest market-supervisor notices with one market-wide request.

        TSETMC's flow feed is a rolling top-N list. Match subscribed symbols
        only as parenthesized tickers in the title or body: (SYMBOL) or
        (SYMBOL1). A numeric contract suffix such as 07 is not stripped.
        """
        cycle_started = time.monotonic()
        instruments = self.db.get_subscribed_symbols()
        symbols_by_key = {}
        ins_codes_by_key = {}
        for instrument in instruments:
            display_symbol = str(instrument.get("symbol") or "").strip()
            symbol_key = normalize_symbol(digits_ascii(display_symbol))
            ins_code = str(instrument.get("ins_code") or "").strip()
            if symbol_key:
                symbols_by_key.setdefault(symbol_key, display_symbol)
                if ins_code:
                    codes = ins_codes_by_key.setdefault(symbol_key, [])
                    if ins_code not in codes:
                        codes.append(ins_code)

        # Extract parenthesized ticker tokens once per notice and use dictionary
        # lookups. This keeps matching proportional to tokens in the feed, not
        # to the number of subscribed symbols multiplied by feed rows.
        summary = {
            "symbols": len(symbols_by_key),
            "messages_seen": 0,
            "messages_matched": 0,
            "multi_symbol_messages": 0,
            "new_messages": 0,
            "deliveries_queued": 0,
            "already_stored_skipped": 0,
        }
        if not symbols_by_key:
            summary["duration_ms"] = round((time.monotonic() - cycle_started) * 1000)
            self._log(
                "INFO", "tsetmc_collector", "poll_cycle_completed", "no_subscriptions",
                **summary,
            )
            return summary

        # Prefer the separately purchased BrsApi observer feed when its key is
        # configured. The older TSETMC global feed remains a backwards-compatible
        # fallback for installations that have not configured the new API.
        try:
            provider_settings = read_api_provider_settings(
                self.api_providers_config_path
            )
        except Exception as exc:
            self._log(
                "WARNING", "tsetmc_collector", "observer_provider_config_unavailable",
                "direct_fallback", error_type=type(exc).__name__,
            )
            provider_settings = {}
        observer_api_key = str(
            provider_settings.get("brsapi_observer_api_key", "") or ""
        ).strip()

        if observer_api_key:
            messages = fetch_brsapi_observer_messages(
                observer_api_key,
                session=self.session,
                gate_path=self.api_providers_gate_path,
            )
            feed_limit = 200
            summary["provider"] = "brsapi_observer"
        else:
            # Exactly one TSETMC notice request per poll. There is deliberately
            # no per-symbol fallback: this preserves the existing global-feed
            # behavior until the BrsApi observer key is configured.
            payload = self._get_json(
                f"{TSETMC_API_ROOT}/Msg/GetMsgByFlow/0/{TSETMC_FLOW_LIMIT}"
            )
            messages = payload.get("msg", [])
            if not isinstance(messages, list):
                raise RuntimeError("TSETMC global message list is invalid.")
            feed_limit = TSETMC_FLOW_LIMIT
            summary["provider"] = "tsetmc_global"
        if not messages:
            # An empty response is not a trustworthy cursor baseline. Keep the
            # old cursor so the same window can be retried on the next cycle.
            summary["feed_empty"] = True
            summary["duration_ms"] = round((time.monotonic() - cycle_started) * 1000)
            self._log(
                "WARNING", "tsetmc_collector", "poll_cycle_empty", "empty",
                **summary,
            )
            return summary
        summary["feed_at_limit"] = len(messages) >= feed_limit

        previous = self.db.get_state(TSETMC_GLOBAL_MESSAGE_CURSOR_KEY, None)
        if not isinstance(previous, list):
            previous = None
        seen = {str(value) for value in (previous or [])}
        current_ids = []
        current_id_set = set()
        candidates = []
        now_epoch = time.time()
        recent_cutoff_epoch = now_epoch - USER_BOT_MAX_NOTICE_AGE_SECONDS

        for index, item in enumerate(messages):
            if not isinstance(item, dict):
                continue
            summary["messages_seen"] += 1
            external_id = self._tsetmc_external_id(item)
            if external_id in current_id_set:
                continue
            current_id_set.add(external_id)
            current_ids.append(external_id)

            published_epoch = tsetmc_published_epoch(item)
            is_recent_notice = (
                published_epoch is not None
                and published_epoch >= recent_cutoff_epoch
                and published_epoch <= now_epoch + 300
            )
            if previous is None and not is_recent_notice:
                # The first global scan establishes a baseline for old history,
                # while still recovering notices from the normal 72-hour window.
                continue
            # The cursor is advanced only after every candidate has been
            # committed. Each message+delivery set is itself written atomically,
            # so an ID already in the last successful cursor needs no 72-hour
            # reprocessing on every poll.
            if external_id in seen:
                continue

            title = str(
                item.get("tseTitle") or item.get("title") or "پیام جدید ناظر"
            ).strip()[:1000]
            body = str(
                item.get("tseDesc") or item.get("content") or item.get("desc")
                or item.get("message") or ""
            ).strip()[:3000]
            searchable_text = normalize_symbol(digits_ascii(title + " " + body))
            matched_keys = set()
            matched_symbols = []
            matched_ins_codes = []
            for ticker_match in re.finditer(r"\(([^()]*)\)", searchable_text):
                ticker_key = normalize_symbol(ticker_match.group(1))
                candidate_keys = [ticker_key]
                # TSETMC sometimes appends one "1" to a ticker in notices.
                # Keep the old exact (SYMBOL)/(SYMBOL1) rule, without stripping
                # other numeric suffixes such as 07.
                if ticker_key.endswith("1"):
                    candidate_keys.append(ticker_key[:-1])
                for candidate_key in candidate_keys:
                    display_symbol = symbols_by_key.get(candidate_key)
                    if display_symbol and candidate_key not in matched_keys:
                        matched_keys.add(candidate_key)
                        matched_symbols.append(display_symbol)
                        matched_ins_codes.extend(ins_codes_by_key.get(candidate_key, ()))
            if not matched_symbols:
                continue

            summary["messages_matched"] += 1
            if len(matched_symbols) > 1:
                summary["multi_symbol_messages"] += 1

            published = parse_tsetmc_date(item)
            raw_clock = re.sub(
                r"\D", "", digits_ascii(item.get("hEven") or item.get("time") or "")
            )[-6:].zfill(6)
            clock = ""
            if raw_clock.strip("0"):
                clock = f"{raw_clock[:2]}:{raw_clock[2:4]}:{raw_clock[4:6]}"
            sort_epoch = published_epoch if published_epoch is not None else float("inf")
            candidates.append((
                (sort_epoch, index),
                external_id,
                matched_symbols,
                list(dict.fromkeys(matched_ins_codes)),
                title,
                body,
                jalali_datetime_text(published, clock),
                published_epoch,
            ))

        candidates.sort(key=lambda entry: entry[0])
        for (
            _sort_key,
            external_id,
            matched_symbols,
            matched_ins_codes,
            title,
            body,
            published_at,
            published_epoch,
        ) in candidates:
            inserted, deliveries = self.db.enqueue_market_message_for_symbols(
                external_id=external_id,
                symbols=matched_symbols,
                ins_codes=matched_ins_codes,
                title=title,
                body=body,
                published_at=published_at,
                published_epoch=published_epoch,
            )
            if inserted:
                summary["new_messages"] += 1
            else:
                summary["already_stored_skipped"] += 1
            # Existing per-symbol rows may need newly discovered recipients for
            # other tickers in the same notice. Count those deliveries too.
            summary["deliveries_queued"] += deliveries

        # Advance only after the whole response has been processed and stored.
        # If the request or any database write fails, the previous cursor stays.
        self.db.set_state(TSETMC_GLOBAL_MESSAGE_CURSOR_KEY, current_ids)
        summary["duration_ms"] = round((time.monotonic() - cycle_started) * 1000)
        self._log(
            "INFO", "tsetmc_collector", "poll_cycle_completed", "ok",
            **summary,
        )
        return summary

    def poll_codal(self, target_symbols: set[str] | None = None) -> dict:
        instruments = self.db.get_subscribed_symbols()
        unique_by_symbol = {}
        for instrument in instruments:
            unique_by_symbol.setdefault(normalize_symbol(instrument["symbol"]), instrument)
        if target_symbols is not None:
            allowed_symbols = {normalize_symbol(value) for value in target_symbols}
            unique_by_symbol = {
                key: value for key, value in unique_by_symbol.items()
                if key in allowed_symbols
            }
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

    def _brsapi_get_page(
        self,
        *,
        api_key: str,
        page: int,
        date_start: str,
        date_end: str,
    ) -> dict:
        """Fetch one BrsApi page without ever logging its key-bearing URL."""
        with brsapi_request_slot(
            self.api_providers_gate_path,
            minimum_gap_seconds=BRsAPI_MIN_REQUEST_GAP_SECONDS,
        ):
            try:
                response = self.session.get(
                    BRsAPI_CODAL_URL,
                    params={
                        "key": api_key,
                        "date_field": "date_publish",
                        "date_start": date_start,
                        "date_end": date_end,
                        "page": int(page),
                    },
                    timeout=20,
                    headers={
                        "User-Agent": USER_AGENT,
                        "Accept": "application/json",
                    },
                )
            except requests.RequestException as exc:
                raise RuntimeError(
                    "BrsApi request failed (" + type(exc).__name__ + ")."
                ) from None

        if response.status_code != 200:
            if response.status_code == 429:
                raise RuntimeError("BrsApi rate limit (HTTP 429).")
            if response.status_code == 402:
                raise RuntimeError("BrsApi quota or subscription limit (HTTP 402).")
            raise RuntimeError(
                f"BrsApi HTTP error ({int(response.status_code)})."
            )
        try:
            payload = response.json()
        except ValueError:
            raise RuntimeError("BrsApi returned a non-JSON response.") from None
        if not isinstance(payload, dict):
            raise RuntimeError("BrsApi response structure is invalid.")
        status = str(payload.get("status", ""))
        if payload.get("successful") is not True:
            raise RuntimeError(
                "BrsApi rejected the request (status=" + (status or "unknown") + ")."
            )
        if status not in {"success", "no_data"}:
            raise RuntimeError(
                "BrsApi returned an unsupported status (" + (status or "unknown") + ")."
            )
        data = payload.get("data", [])
        if not isinstance(data, list):
            raise RuntimeError("BrsApi data field is not a list.")
        payload["data"] = data
        return payload

    @staticmethod
    def _brsapi_quota_allows_request(payload: dict, *, reserve: int = 10) -> bool:
        account = payload.get("account")
        if not isinstance(account, dict):
            return True
        try:
            used = int(account.get("usage_today"))
            limit = int(account.get("usage_today_limit"))
            if limit > 0 and used >= limit - reserve:
                return False
        except (TypeError, ValueError):
            pass
        try:
            used_5min = int(account.get("usage_5min"))
            limit_5min = int(account.get("usage_5min_limit"))
            if limit_5min > 0 and used_5min >= limit_5min - 10:
                return False
        except (TypeError, ValueError):
            pass
        return True

    @staticmethod
    def _brsapi_to_codal_report(item: dict) -> dict:
        publish_date = str(item.get("date_publish") or "").strip()
        publish_time = str(item.get("time_publish") or "").strip()
        published = (publish_date + (" " + publish_time if publish_time else "")).strip()
        return {
            "tracing_no": item.get("tracing_no"),
            "Symbol": item.get("l18") or "",
            "CompanyName": item.get("l30") or "",
            "Title": item.get("title") or "اطلاعیه جدید کدال",
            "PublishDateTime": published,
            "Url": item.get("link") or "",
        }

    def poll_brsapi_codal(self) -> dict:
        """Read the latest global Codal feed through BrsApi with a bounded cursor."""
        settings = read_api_provider_settings(self.api_providers_config_path)
        api_key = settings.get("brsapi_api_key", "")
        if not api_key:
            raise RuntimeError("BrsApi API key is not configured.")
        page_budget = max(2, min(100, int(settings.get("brsapi_pages_per_cycle", 10) or 10)))
        head_page_budget = (page_budget + 1) // 2
        backfill_page_budget = page_budget - head_page_budget

        # This is a global feed and its pagination/seen-ID cursor is global.
        # Always process all subscribed symbols, even when called as fallback
        # for a subset, otherwise IDs for out-of-scope symbols could be marked
        # seen and later be skipped when those symbols need fallback themselves.
        unique_by_symbol = {}
        for instrument in self.db.get_subscribed_symbols():
            unique_by_symbol.setdefault(normalize_symbol(instrument["symbol"]), instrument)
        if not unique_by_symbol:
            return {
                "provider": "brsapi_codal", "symbols": 0, "reports_seen": 0,
                "new_reports": 0, "deliveries_queued": 0, "pages_read": 0,
                "pagination_truncated": False, "backfill_pending": False,
                "quota_limited": False,
            }

        now_tehran = datetime.now(TEHRAN_TZ).date()
        date_start = jdatetime.date.fromgregorian(
            date=now_tehran - timedelta(days=3)
        ).strftime("%Y-%m-%d")
        date_end = jdatetime.date.fromgregorian(date=now_tehran).strftime("%Y-%m-%d")

        baseline_epoch = self.db.get_state("brsapi_codal_baseline_epoch", None)
        if baseline_epoch is None:
            baseline_epoch = time.time()
            self.db.set_state("brsapi_codal_baseline_epoch", baseline_epoch)
        try:
            baseline_epoch = float(baseline_epoch)
        except (TypeError, ValueError):
            baseline_epoch = 0.0

        raw_seen = self.db.get_state("brsapi_codal_seen_ids", [])
        seen_ids = set(str(value) for value in raw_seen) if isinstance(raw_seen, list) else set()
        pending_page = self.db.get_state("brsapi_codal_backfill_page", None)
        try:
            pending_page = max(1, int(pending_page)) if pending_page else None
        except (TypeError, ValueError):
            pending_page = None

        summary = {
            "provider": "brsapi_codal",
            "symbols": len(unique_by_symbol),
            "reports_seen": 0,
            "new_reports": 0,
            "deliveries_queued": 0,
            "pages_read": 0,
            "page_budget": page_budget,
            "pagination_truncated": False,
            "backfill_pending": False,
            "quota_limited": False,
        }
        total_pages = 0
        head_new_ids = 0
        latest_payload = None
        cutoff = time.time() - USER_BOT_MAX_NOTICE_AGE_SECONDS

        first_payload = self._brsapi_get_page(
            api_key=api_key,
            page=1,
            date_start=date_start,
            date_end=date_end,
        )
        latest_payload = first_payload
        summary["pages_read"] = 1
        total_pages = max(0, int(first_payload.get("count_page", 0) or 0))
        # Process page one without issuing a second HTTP call.
        # The local helper below consumes already-fetched payloads from this point.
        def process_loaded_page(payload: dict) -> tuple[bool, bool, int, int]:
            nonlocal latest_payload
            latest_payload = payload
            page_data = payload.get("data", [])
            summary["reports_seen"] += len(page_data)
            known_flags = []
            newly_seen = 0
            page_ids = []
            for item in page_data:
                if not isinstance(item, dict):
                    continue
                external_id = str(item.get("tracing_no") or "").strip()
                if not external_id:
                    continue
                page_ids.append(external_id)
                symbol = str(item.get("l18") or "").strip()
                symbol_key = normalize_symbol(symbol)
                known = (
                    external_id in seen_ids
                    or self.db.market_message_exists(
                        source="codal", external_id=external_id
                    )
                )
                known_flags.append(known)
                if known:
                    continue
                seen_ids.add(external_id)
                newly_seen += 1
                if symbol_key not in unique_by_symbol:
                    continue
                report = self._brsapi_to_codal_report(item)
                published_epoch = codal_published_epoch(report)
                if published_epoch is None or published_epoch < cutoff:
                    continue
                if baseline_epoch and published_epoch <= baseline_epoch:
                    continue
                link = str(item.get("link") or "").strip()
                if link and not link.startswith(("http://", "https://")):
                    link = "https://www.codal.ir/" + link.lstrip("/")
                if not link:
                    link = (
                        "https://www.codal.ir/ReportList.aspx?search&TracingNo="
                        + urllib.parse.quote(external_id, safe="")
                    )
                inserted, queued = self.db.enqueue_market_message(
                    source="codal",
                    external_id=external_id,
                    ins_code=str(unique_by_symbol[symbol_key]["ins_code"]),
                    symbol=symbol,
                    title=str(item.get("title") or "اطلاعیه جدید کدال"),
                    body=str(item.get("l30") or ""),
                    published_at=codal_datetime_text(report),
                    url=link,
                    published_epoch=published_epoch,
                )
                if inserted:
                    summary["new_reports"] += 1
                    summary["deliveries_queued"] += queued
            self.db.set_state(
                "brsapi_codal_seen_ids",
                list(dict.fromkeys(page_ids + list(seen_ids)))[:10000],
            )
            page_all_known = bool(known_flags) and all(known_flags)
            page_has_known = any(known_flags)
            return page_all_known, page_has_known, newly_seen, len(page_data)

        page_all_known, page_has_known, newly_seen, page_length = process_loaded_page(first_payload)
        head_new_ids += newly_seen
        head_next_page = None
        head_truncated = False
        if (
            first_payload.get("status") != "no_data"
            and first_payload.get("successful") is True
            and page_length == BRSAPI_PAGE_SIZE
            and total_pages > 1
        ):
            head_next_page = 2
            last_head_page = min(total_pages, head_page_budget)
            for page_number in range(2, last_head_page + 1):
                if latest_payload and not self._brsapi_quota_allows_request(latest_payload):
                    summary["quota_limited"] = True
                    head_next_page = page_number
                    break
                page_payload = self._brsapi_get_page(
                    api_key=api_key,
                    page=page_number,
                    date_start=date_start,
                    date_end=date_end,
                )
                summary["pages_read"] += 1
                page_all_known, page_has_known, newly_seen, page_length = process_loaded_page(page_payload)
                head_new_ids += newly_seen
                if page_length < BRSAPI_PAGE_SIZE:
                    head_next_page = None
                    break
                head_next_page = page_number + 1
                # Only continue beyond the five-page head window when its
                # last page still contains no previously known IDs. Otherwise
                # page five has reached the overlap boundary and the normal
                # scan can resume next cycle without spending catch-up quota.
                if page_number == last_head_page and page_has_known:
                    head_next_page = None
                    break
            if head_next_page is not None and head_next_page > total_pages:
                head_next_page = None
            head_truncated = head_next_page is not None

        shifted_pending = None
        if pending_page is not None:
            offset = (pending_page - 1) * BRSAPI_PAGE_SIZE + head_new_ids
            shifted_pending = offset // BRSAPI_PAGE_SIZE + 1
        if head_truncated and shifted_pending is None:
            shifted_pending = head_next_page
        next_pending = shifted_pending

        if (
            next_pending is not None
            and next_pending <= total_pages
            and summary["pages_read"] < page_budget
            and backfill_page_budget > 0
        ):
            page_number = next_pending
            backfill_pages = 0
            while (
                page_number <= total_pages
                and backfill_pages < backfill_page_budget
                and summary["pages_read"] < page_budget
            ):
                if latest_payload and not self._brsapi_quota_allows_request(latest_payload, reserve=50):
                    summary["quota_limited"] = True
                    break
                page_payload = self._brsapi_get_page(
                    api_key=api_key,
                    page=page_number,
                    date_start=date_start,
                    date_end=date_end,
                )
                latest_payload = page_payload
                summary["pages_read"] += 1
                backfill_pages += 1
                page_all_known, page_has_known, newly_seen, page_length = process_loaded_page(page_payload)
                if page_all_known or page_length < BRSAPI_PAGE_SIZE:
                    next_pending = None
                    break
                page_number += 1
                next_pending = page_number
            else:
                if page_number > total_pages:
                    next_pending = None
            if next_pending is not None and next_pending <= total_pages:
                summary["pagination_truncated"] = True

        self.db.set_state("brsapi_codal_backfill_page", next_pending)
        summary["backfill_pending"] = next_pending is not None
        self._log(
            "WARNING" if summary["pagination_truncated"] or summary["quota_limited"] else "INFO",
            "codal_collector",
            "brsapi_poll_cycle_completed",
            "partial" if summary["pagination_truncated"] or summary["quota_limited"] else "ok",
            **summary,
        )
        return summary

    def poll_codal_with_fallback(self) -> dict:
        """Run enabled Codal providers in the admin-configured priority order."""
        try:
            settings = read_api_provider_settings(self.api_providers_config_path)
        except Exception as exc:
            self._log(
                "ERROR", "codal_collector", "provider_configuration_invalid", "defaults_used",
                error_type=type(exc).__name__,
            )
            settings = dict(DEFAULT_API_PROVIDER_SETTINGS)
            settings["codal_order"] = list(DEFAULT_API_PROVIDER_SETTINGS["codal_order"])
            settings["codal_enabled"] = list(DEFAULT_API_PROVIDER_SETTINGS["codal_enabled"])

        order = [
            provider_id for provider_id in settings["codal_order"]
            if provider_id in set(settings["codal_enabled"])
        ]
        all_instruments = self.db.get_subscribed_symbols()
        unique_by_symbol = {}
        for instrument in all_instruments:
            unique_by_symbol.setdefault(normalize_symbol(instrument["symbol"]), instrument)
        pending_keys = set(unique_by_symbol)
        summary = {
            "symbols": len(unique_by_symbol),
            "new_reports": 0,
            "deliveries_queued": 0,
            "errors": 0,
            "pagination_truncated_symbols": 0,
            "rate_limited": False,
            "cooldown_seconds": 0,
            "symbols_skipped_rate_limit": 0,
            "failed_symbols": [],
            "fallback_used": False,
            "fallback_source": "",
            "fallback_new_reports": 0,
            "fallback_deliveries_queued": 0,
            "fallback_errors": 0,
            "provider_order": list(order),
            "provider_attempts": [],
        }
        first_successful_provider = None
        primary_provider = order[0] if order else None
        fallback_candidate_keys = set()
        fallback_provider_ids = []
        fallback_provider_used = False
        fallback_new_reports = 0
        fallback_deliveries_queued = 0
        fallback_by_inscode_errors = 0
        fallback_symbols = 0
        global_fallback_errors = 0

        for provider_id in order:
            if not pending_keys:
                break
            if provider_id != primary_provider:
                fallback_provider_ids.append(provider_id)
            pending_instruments = [
                instrument for key, instrument in unique_by_symbol.items()
                if key in pending_keys
            ]
            if provider_id == "brsapi_codal":
                try:
                    result = self.poll_brsapi_codal()
                    summary["new_reports"] += result["new_reports"]
                    summary["deliveries_queued"] += result["deliveries_queued"]
                    summary["provider_attempts"].append({
                        "provider": provider_id,
                        "result": "ok",
                        "pages_read": result["pages_read"],
                        "backfill_pending": result["backfill_pending"],
                        "quota_limited": result["quota_limited"],
                    })
                    if first_successful_provider is None:
                        first_successful_provider = provider_id
                    if provider_id != primary_provider:
                        fallback_provider_used = True
                        fallback_new_reports += result["new_reports"]
                        fallback_deliveries_queued += result["deliveries_queued"]
                    pending_keys.clear()
                except Exception as exc:
                    summary["errors"] += 1
                    summary["provider_attempts"].append({
                        "provider": provider_id,
                        "result": "error",
                        "error_type": type(exc).__name__,
                    })
                    self._log(
                        "WARNING", "codal_fallback", "brsapi_provider_failed", "fallback",
                        error_type=type(exc).__name__,
                    )
                continue

            if provider_id == "codal_search":
                try:
                    result = self.poll_codal(target_symbols=pending_keys)
                except Exception as exc:
                    summary["errors"] += 1
                    summary["provider_attempts"].append({
                        "provider": provider_id,
                        "result": "error",
                        "error_type": type(exc).__name__,
                    })
                    self._log(
                        "ERROR", "codal_collector", "direct_codal_provider_failed", "fallback",
                        error_type=type(exc).__name__,
                    )
                    continue
                summary["new_reports"] += result.get("new_reports", 0)
                summary["deliveries_queued"] += result.get("deliveries_queued", 0)
                summary["errors"] += result.get("errors", 0)
                summary["pagination_truncated_symbols"] += result.get(
                    "pagination_truncated_symbols", 0
                )
                summary["rate_limited"] = summary["rate_limited"] or result.get(
                    "rate_limited", False
                )
                summary["cooldown_seconds"] = max(
                    summary["cooldown_seconds"], result.get("cooldown_seconds", 0)
                )
                summary["symbols_skipped_rate_limit"] += result.get(
                    "symbols_skipped_rate_limit", 0
                )
                pending_keys = {
                    normalize_symbol(value)
                    for value in result.get("failed_symbols", [])
                    if value
                }
                fallback_candidate_keys.update(pending_keys)
                summary["provider_attempts"].append({
                    "provider": provider_id,
                    "result": "partial" if pending_keys else "ok",
                    "failed_symbols": len(pending_keys),
                })
                if first_successful_provider is None:
                    first_successful_provider = provider_id
                if provider_id != primary_provider:
                    fallback_provider_used = True
                    fallback_new_reports += result.get("new_reports", 0)
                    fallback_deliveries_queued += result.get("deliveries_queued", 0)
                continue

            if provider_id == "tsetmc_prepared_symbol":
                failed = []
                reports_before_provider = summary["new_reports"]
                deliveries_before_provider = summary["deliveries_queued"]
                for instrument in pending_instruments:
                    try:
                        result = self._poll_codal_prepared_symbol(instrument)
                        summary["new_reports"] += result["new_reports"]
                        summary["deliveries_queued"] += result["deliveries_queued"]
                        self._log(
                            "INFO", "codal_fallback", "prepared_symbol_poll_completed",
                            "baseline" if result["baseline"] else "ok",
                            symbol=result["symbol"],
                            reports_seen=result["reports_seen"],
                            new_reports=result["new_reports"],
                            deliveries_queued=result["deliveries_queued"],
                        )
                    except Exception as exc:
                        failed.append(normalize_symbol(instrument["symbol"]))
                        summary["errors"] += 1
                        self._log(
                            "WARNING", "codal_fallback", "prepared_symbol_poll_failed", "fallback",
                            symbol=str(instrument.get("symbol", "")),
                            error_type=type(exc).__name__,
                            http_status=getattr(getattr(exc, "response", None), "status_code", None),
                        )
                    if self.tsetmc_pause_seconds:
                        time.sleep(self.tsetmc_pause_seconds)
                pending_keys = set(failed)
                fallback_candidate_keys.update(pending_keys)
                fallback_symbols = len(pending_instruments)
                fallback_by_inscode_errors = len(failed)
                summary["provider_attempts"].append({
                    "provider": provider_id,
                    "result": "partial" if pending_keys else "ok",
                    "failed_symbols": len(pending_keys),
                })
                if first_successful_provider is None:
                    first_successful_provider = provider_id
                if provider_id != primary_provider:
                    fallback_provider_used = True
                    fallback_new_reports += summary["new_reports"] - reports_before_provider
                    fallback_deliveries_queued += (
                        summary["deliveries_queued"] - deliveries_before_provider
                    )
                continue

            if provider_id == "tsetmc_prepared_global":
                if not pending_instruments:
                    pending_keys.clear()
                    break
                try:
                    reports_before_provider = summary["new_reports"]
                    deliveries_before_provider = summary["deliveries_queued"]
                    result = self._poll_codal_prepared_global(pending_instruments)
                    summary["new_reports"] += result["new_reports"]
                    summary["deliveries_queued"] += result["deliveries_queued"]
                    summary["errors"] += result["errors"]
                    global_fallback_errors = result["errors"]
                    if result["errors"] == 0:
                        pending_keys.clear()
                    summary["provider_attempts"].append({
                        "provider": provider_id,
                        "result": "partial" if pending_keys else "ok",
                        "errors": result["errors"],
                    })
                    if first_successful_provider is None:
                        first_successful_provider = provider_id
                    if provider_id != primary_provider:
                        fallback_provider_used = True
                        fallback_new_reports += summary["new_reports"] - reports_before_provider
                        fallback_deliveries_queued += (
                            summary["deliveries_queued"] - deliveries_before_provider
                        )
                except Exception as exc:
                    summary["errors"] += 1
                    summary["provider_attempts"].append({
                        "provider": provider_id,
                        "result": "error",
                        "error_type": type(exc).__name__,
                    })
                    self._log(
                        "ERROR", "codal_fallback", "global_feed_failed", "error",
                        error_type=type(exc).__name__,
                    )
                continue

        summary["unresolved_symbols"] = [
            unique_by_symbol[key]["symbol"]
            for key in sorted(pending_keys)
            if key in unique_by_symbol
        ]
        # Backwards-compatible field: list symbols that needed an alternate
        # source, even when that fallback successfully recovered them.
        reported_failed_keys = fallback_candidate_keys | pending_keys
        summary["failed_symbols"] = [
            unique_by_symbol[key]["symbol"]
            for key in sorted(reported_failed_keys)
            if key in unique_by_symbol
        ]
        summary["fallback_used"] = fallback_provider_used
        provider_labels = {
            "tsetmc_prepared_symbol": "tsetmc_by_inscode",
            "tsetmc_prepared_global": "global",
        }
        if fallback_provider_ids:
            source_labels = [
                provider_labels.get(value, value)
                for value in fallback_provider_ids
            ]
            summary["fallback_source"] = (
                "tsetmc_by_inscode+global"
                if source_labels == ["tsetmc_by_inscode", "global"]
                else "+".join(source_labels)
            )
        else:
            summary["fallback_source"] = provider_labels.get(
                first_successful_provider or primary_provider,
                first_successful_provider or primary_provider or "none",
            )
        summary["fallback_new_reports"] = fallback_new_reports
        summary["fallback_deliveries_queued"] = fallback_deliveries_queued
        summary["fallback_errors"] = len(pending_keys)
        summary["fallback_by_inscode_errors"] = fallback_by_inscode_errors
        summary["fallback_symbols"] = fallback_symbols
        summary["global_fallback_errors"] = global_fallback_errors
        partial = bool(pending_keys or summary["errors"] or summary["rate_limited"])
        self._log(
            "WARNING" if partial else "INFO",
            "codal_fallback",
            "provider_chain_completed",
            "partial" if partial else "ok",
            provider_order=order,
            provider_attempts=summary["provider_attempts"],
            fallback_source=summary["fallback_source"],
            new_reports=summary["new_reports"],
            deliveries_queued=summary["deliveries_queued"],
            failed_symbols=summary["failed_symbols"],
            errors=summary["errors"],
            rate_limited=summary["rate_limited"],
        )
        return summary
