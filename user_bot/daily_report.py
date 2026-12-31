"""On-demand daily symbol reports, isolated from the market collectors.

The report worker owns its HTTP session and queue while sharing the bot's
TSETMC request gate so report requests cannot flood the CDN or starve collectors.
"""
from __future__ import annotations

import queue
import threading
import time
from datetime import date

import jdatetime
import requests

from user_bot.telegram_api import TelegramAPIError
from user_bot.market_data import TSETMCStateRoutingAdapter

TSETMC_API_ROOT = "https://cdn.tsetmc.com/api"
_REQUEST_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "Chrome/126 Safari/537.36"
    ),
    "Accept": "application/json,text/plain,*/*",
    "Referer": "https://tsetmc.ir/",
    "Origin": "https://tsetmc.ir",
}


def _number(row: dict, key: str) -> float:
    try:
        return float(row.get(key) or 0)
    except (TypeError, ValueError):
        return 0.0


def _ascii_digits(value: str) -> str:
    return str(value).translate(
        str.maketrans(
            "۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩",
            "01234567890123456789",
        )
    )


def _format_number(value: float, decimals: int = 2, *, signed: bool = False) -> str:
    text = f"{value:+,.{decimals}f}" if signed else f"{value:,.{decimals}f}"
    return _ascii_digits(text)


def _isolated(value: str) -> str:
    return "\u2066" + value + "\u2069"


def _ratio_percent(part: float, total: float) -> float | None:
    return part / total * 100 if total else None


def _average(volume: float, count: float) -> float | None:
    return volume / count if count > 0 else None


def _date_key(row: dict, field: str) -> int | None:
    try:
        value = int(row.get(field) or 0)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def _jalali_date(value: int) -> str:
    raw = str(value)
    if len(raw) != 8:
        raise ValueError("TSETMC returned an invalid trading date.")
    gregorian = date(int(raw[:4]), int(raw[4:6]), int(raw[6:8]))
    return _ascii_digits(
        jdatetime.date.fromgregorian(date=gregorian).strftime("%Y/%m/%d")
    )


def _net_direction(value: float, actor: str) -> str:
    if value > 0:
        return f"🟢 خرید خالص پول {actor}"
    if value < 0:
        return f"🔴 خروج خالص پول {actor}"
    return f"⚪ خالص خرید و فروش {actor} متعادل"


def _is_retryable_tsetmc_error(exc: Exception) -> bool:
    if isinstance(exc, requests.exceptions.SSLError):
        return False
    if isinstance(exc, (requests.Timeout, requests.ConnectionError)):
        return True
    if isinstance(exc, requests.HTTPError):
        response = getattr(exc, "response", None)
        return getattr(response, "status_code", None) in {
            403, 408, 425, 429, 500, 502, 503, 504
        }
    return False


def _fetch_rows(
    session, request_gate, path: str, key: str, *, route_adapter=None
) -> list[dict]:
    """Fetch one TSETMC endpoint, failing over across all configured routes."""
    url = f"{TSETMC_API_ROOT}/{path}"
    kwargs = {
        "timeout": (5, 25),
        "headers": _REQUEST_HEADERS,
    }
    if route_adapter is None:
        routes = [None]
    else:
        preferred_order = getattr(route_adapter, "routes_with_preferred", None)
        routes = (
            preferred_order()
            if callable(preferred_order)
            else route_adapter.routes_in_random_order()
        )
    failures = []

    for attempt, route in enumerate(routes, start=1):
        if route_adapter is not None:
            route_adapter.set_route(route)
        try:
            if request_gate is None:
                response = session.get(url, **kwargs)
            else:
                response = request_gate.get(
                    session, url, priority="normal", **kwargs
                )
            response.raise_for_status()
            payload = response.json()
            if route_adapter is not None:
                mark_success = getattr(route_adapter, "mark_route_success", None)
                if callable(mark_success):
                    mark_success()
        except requests.RequestException as exc:
            if route_adapter is not None:
                route_name, route_ip = route_adapter.last_route()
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
                mark_failure = getattr(route_adapter, "mark_route_failure", None)
                if callable(mark_failure):
                    mark_failure()
                try:
                    exc.tsetmc_routes_tried = list(failures)
                except Exception:
                    pass

            if (
                route_adapter is not None
                and attempt < len(routes)
                and _is_retryable_tsetmc_error(exc)
            ):
                continue
            raise
        finally:
            if route_adapter is not None:
                route_adapter.clear_route()

        rows = payload.get(key) if isinstance(payload, dict) else None
        if not isinstance(rows, list) or not rows:
            raise RuntimeError(f"TSETMC returned no {key} rows.")
        return [row for row in rows if isinstance(row, dict)]

    raise RuntimeError("TSETMC routes exhausted without a response.")


def build_daily_symbol_report(
    session,
    request_gate,
    *,
    ins_code: str,
    symbol: str,
    name: str = "",
    route_adapter=None,
) -> str:
    """Fetch and format one completed trading session using TSETMC data only."""
    from urllib.parse import quote

    safe_code = quote(str(ins_code), safe="")
    price_rows = _fetch_rows(
        session,
        request_gate,
        f"ClosingPrice/GetClosingPriceDailyList/{safe_code}/45",
        "closingPriceDaily",
        route_adapter=route_adapter,
    )
    client_rows = _fetch_rows(
        session,
        request_gate,
        f"ClientType/GetClientTypeHistory/{safe_code}",
        "clientType",
        route_adapter=route_adapter,
    )

    prices = {
        day: row
        for row in price_rows
        if (day := _date_key(row, "dEven")) is not None
    }
    client_types = {
        day: row
        for row in client_rows
        if (day := _date_key(row, "recDate")) is not None
    }
    common_days = sorted(set(prices) & set(client_types), reverse=True)
    if not common_days:
        raise RuntimeError("No matching trading date for price and investor data.")

    trading_day = common_days[0]
    price = prices[trading_day]
    clients = client_types[trading_day]

    buy_i_value = _number(clients, "buy_I_Value")
    sell_i_value = _number(clients, "sell_I_Value")
    buy_n_value = _number(clients, "buy_N_Value")
    sell_n_value = _number(clients, "sell_N_Value")
    net_i = buy_i_value - sell_i_value
    net_n = buy_n_value - sell_n_value

    buy_total = buy_i_value + buy_n_value
    sell_total = sell_i_value + sell_n_value
    buy_i_pct = _ratio_percent(buy_i_value, buy_total)
    buy_n_pct = _ratio_percent(buy_n_value, buy_total)
    sell_i_pct = _ratio_percent(sell_i_value, sell_total)
    sell_n_pct = _ratio_percent(sell_n_value, sell_total)

    buy_i_count = _number(clients, "buy_I_Count")
    sell_i_count = _number(clients, "sell_I_Count")
    buy_n_count = _number(clients, "buy_N_Count")
    sell_n_count = _number(clients, "sell_N_Count")

    avg_buy_i_volume = _average(_number(clients, "buy_I_Volume"), buy_i_count)
    avg_buy_n_volume = _average(_number(clients, "buy_N_Volume"), buy_n_count)
    avg_sell_i_volume = _average(_number(clients, "sell_I_Volume"), sell_i_count)
    avg_sell_n_volume = _average(_number(clients, "sell_N_Volume"), sell_n_count)

    avg_buy_i_value = _average(buy_i_value, buy_i_count)
    avg_sell_i_value = _average(sell_i_value, sell_i_count)
    power = (
        avg_buy_i_value / avg_sell_i_value
        if avg_buy_i_value is not None
        and avg_sell_i_value is not None
        and avg_sell_i_value > 0
        else None
    )

    yesterday = _number(price, "priceYesterday")
    last_price = _number(price, "pDrCotVal")
    close_price = _number(price, "pClosing")
    last_change = (
        (last_price / yesterday - 1) * 100
        if yesterday > 0 and last_price > 0 else None
    )
    close_change = (
        (close_price / yesterday - 1) * 100
        if yesterday > 0 and close_price > 0 else None
    )

    total_volume = _number(price, "qTotTran5J")
    total_value = _number(price, "qTotCap")
    symbol = str(symbol or "").strip()[:64] or str(ins_code)
    name = str(name or "").strip()[:256]

    def amount_line(value: float) -> str:
        # TSETMC monetary values are in Rials; report in billion Rials.
        return _isolated(_format_number(value / 1_000_000_000, 1, signed=True) + " میلیارد ریال")

    def pct_text(value: float | None, *, signed: bool = True) -> str:
        return (
            _isolated(_format_number(value, 2, signed=signed) + "%")
            if value is not None else "ناموجود"
        )

    def volume_text(value: float | None) -> str:
        return _isolated(_format_number(value, 0)) if value is not None else "ناموجود"

    lines = [
        "📊 گزارش ورود و خروج پول حقیقی و حقوقی",
        f"🏢 نماد: {symbol}",
    ]
    if name:
        lines.append(f"شرکت: {name}")
    lines.extend([
        f"📅 تاریخ معاملاتی: {_jalali_date(trading_day)}",
        "━━━━━━━━━━━━━━",
        "🟢 خالص پول حقیقی",
        amount_line(net_i),
        _net_direction(net_i, "حقیقی"),
        "🔵 خالص پول حقوقی",
        amount_line(net_n),
        _net_direction(net_n, "حقوقی"),
        "━━━━━━━━━━━━━━",
        "💰 ترکیب ارزش معاملات",
        f"سهم حقیقی از خرید: {pct_text(buy_i_pct, signed=False)}",
        f"سهم حقوقی از خرید: {pct_text(buy_n_pct, signed=False)}",
        f"سهم حقیقی از فروش: {pct_text(sell_i_pct, signed=False)}",
        f"سهم حقوقی از فروش: {pct_text(sell_n_pct, signed=False)}",
        "━━━━━━━━━━━━━━",
        "👥 میانگین حجم معاملات",
        f"میانگین حجم خرید حقیقی: {volume_text(avg_buy_i_volume)}",
        f"میانگین حجم خرید حقوقی: {volume_text(avg_buy_n_volume)}",
        f"میانگین حجم فروش حقیقی: {volume_text(avg_sell_i_volume)}",
        f"میانگین حجم فروش حقوقی: {volume_text(avg_sell_n_volume)}",
        "📊 قدرت خرید حقیقی بر اساس ارزش سرانه: "
        + (_isolated(_format_number(power, 2)) if power is not None else "ناموجود"),
        "━━━━━━━━━━━━━━",
        "📈 وضعیت قیمت",
        f"آخرین معامله: {volume_text(last_price)} ریال",
        f"درصد تغییر آخرین معامله: {pct_text(last_change)}",
        f"قیمت پایانی: {volume_text(close_price)} ریال",
        f"درصد تغییر پایانی: {pct_text(close_change)}",
        "━━━━━━━━━━━━━━",
        "📦 آمار کل معاملات",
        f"حجم معاملات: {volume_text(total_volume)} سهم",
        f"ارزش معاملات: {_isolated(_format_number(total_value / 1_000_000_000, 1) + ' میلیارد ریال')}",
    ])
    report = "\n".join(lines)
    if len(report) > 3900:
        raise RuntimeError("Daily symbol report exceeded Telegram message length.")
    return report


class DailySymbolReportWorker:
    """A dedicated on-demand report queue and worker thread."""

    def __init__(
        self,
        database,
        telegram_api,
        *,
        request_gate=None,
        required_channel: str = "",
        session=None,
        route_adapter=None,
        max_queue_size: int = 100,
        cooldown_seconds: float = 10.0,
    ):
        self.db = database
        self.api = telegram_api
        self.request_gate = request_gate
        self.required_channel = str(required_channel or "").strip()
        self.session = session or requests.Session()
        self.session.headers.update(_REQUEST_HEADERS)
        self.route_adapter = route_adapter
        if self.route_adapter is None and isinstance(self.session, requests.Session):
            self.route_adapter = TSETMCStateRoutingAdapter()
            self.session.mount("https://cdn.tsetmc.com/", self.route_adapter)
        self._queue = queue.Queue(maxsize=max(1, int(max_queue_size)))
        self._pending = set()
        self._lock = threading.Lock()
        self.cooldown_seconds = max(0.0, float(cooldown_seconds))
        self._last_enqueued_at = {}

    def cooldown_remaining(self, user_id: int) -> float:
        """Return the per-user delay remaining before another report can queue."""
        with self._lock:
            last_enqueued = self._last_enqueued_at.get(int(user_id))
            if last_enqueued is None or self.cooldown_seconds <= 0:
                return 0.0
            return max(
                0.0,
                self.cooldown_seconds - (time.monotonic() - last_enqueued),
            )

    def enqueue(self, *, user_id: int, chat_id: int, instrument: dict) -> str:
        ins_code = str(instrument.get("ins_code") or "").strip()
        symbol = str(instrument.get("symbol") or "").strip()
        name = str(instrument.get("name") or "").strip()
        if not ins_code or not symbol:
            return "invalid"

        user_id = int(user_id)
        key = (user_id, ins_code)
        now = time.monotonic()
        with self._lock:
            if key in self._pending:
                return "duplicate"
            last_enqueued = self._last_enqueued_at.get(user_id)
            if (
                last_enqueued is not None
                and self.cooldown_seconds > 0
                and now - last_enqueued < self.cooldown_seconds
            ):
                return "cooldown"
            try:
                self._queue.put_nowait({
                    "user_id": user_id,
                    "chat_id": int(chat_id),
                    "ins_code": ins_code,
                    "symbol": symbol,
                    "name": name,
                    "queued_at_monotonic": now,
                })
            except queue.Full:
                return "full"
            self._pending.add(key)
            self._last_enqueued_at[user_id] = now

        self._log(
            "INFO", "daily_report_queued", "queued",
            user_id=user_id, symbol=symbol,
        )
        return "queued"

    def _log(
        self, level: str, event: str, result: str, *,
        user_id: int, symbol: str, details: dict | None = None,
    ):
        try:
            self.db.log(
                level=level,
                component="daily_report",
                event=event,
                result=result,
                user_id=user_id,
                details={"symbol": symbol, **(details or {})},
            )
        except Exception:
            pass

    def run(self, stop_event):
        try:
            while not stop_event.is_set():
                try:
                    task = self._queue.get(timeout=0.5)
                except queue.Empty:
                    continue
                try:
                    self._process(task)
                finally:
                    with self._lock:
                        self._pending.discard((task["user_id"], task["ins_code"]))
                    self._queue.task_done()
        finally:
            # Queued but unprocessed requests are intentionally dropped on
            # shutdown; users can request them again after the bot restarts.
            while True:
                try:
                    task = self._queue.get_nowait()
                except queue.Empty:
                    break
                with self._lock:
                    self._pending.discard((task["user_id"], task["ins_code"]))
                self._log(
                    "WARNING", "daily_report_cancelled", "service_stopping",
                    user_id=task["user_id"], symbol=task["symbol"],
                )
                self._queue.task_done()
            close = getattr(self.session, "close", None)
            if callable(close):
                close()

    @staticmethod
    def _is_blocked_error(exc) -> bool:
        return bool(
            isinstance(exc, TelegramAPIError)
            and exc.error_code == 403
            and "bot was blocked by the user"
            in str(exc.description or "").casefold()
        )

    def _handle_blocked_user(self, task: dict, exc) -> None:
        if not self._is_blocked_error(exc):
            return
        try:
            self.db.mark_user_blocked(
                task["user_id"],
                reason="Telegram 403: bot was blocked by the user.",
            )
        except Exception:
            pass

    def _process(self, task: dict):
        process_started = time.monotonic()
        queue_wait_ms = round(
            max(0.0, process_started - task.get("queued_at_monotonic", process_started))
            * 1000
        )
        report_build_ms = None
        report_started = None
        try:
            # Re-check both subscription and channel access when the queued job
            # is actually executed, not only when the inline button was pressed.
            still_selected = any(
                str(item.get("ins_code") or "") == task["ins_code"]
                for item in self.db.get_user_symbols(task["user_id"])
            )
            if not still_selected:
                self._log(
                    "INFO", "daily_report_skipped", "symbol_no_longer_selected",
                    user_id=task["user_id"], symbol=task["symbol"],
                )
                return
            if self.required_channel and not self.db.has_valid_membership(
                task["user_id"], self.required_channel, time.time()
            ):
                self._log(
                    "WARNING", "daily_report_skipped", "membership_not_valid",
                    user_id=task["user_id"], symbol=task["symbol"],
                )
                return

            report_started = time.monotonic()
            report = build_daily_symbol_report(
                self.session,
                self.request_gate,
                ins_code=task["ins_code"],
                symbol=task["symbol"],
                name=task["name"],
                route_adapter=self.route_adapter,
            )
            report_build_ms = round((time.monotonic() - report_started) * 1000)
        except Exception as exc:
            if report_started is not None:
                report_build_ms = round((time.monotonic() - report_started) * 1000)
            error_details = {
                "error_type": type(exc).__name__,
                "queue_wait_ms": queue_wait_ms,
                "report_build_ms": report_build_ms,
            }
            response = getattr(exc, "response", None)
            if getattr(response, "status_code", None) is not None:
                error_details["http_status"] = response.status_code
            route_failures = getattr(exc, "tsetmc_routes_tried", None)
            if route_failures:
                error_details["tsetmc_routes_tried"] = route_failures
            self._log(
                "WARNING", "daily_report_failed", type(exc).__name__,
                user_id=task["user_id"], symbol=task["symbol"],
                details=error_details,
            )
            try:
                self.api.send_message(
                    task["chat_id"],
                    f"تهیه گزارش روزانه {task['symbol']} ناموفق بود. کمی بعد دوباره تلاش کن.",
                )
            except Exception as send_exc:
                self._handle_blocked_user(task, send_exc)
            return

        send_started = time.monotonic()
        try:
            self.api.send_message(task["chat_id"], report)
        except Exception as exc:
            telegram_send_ms = round((time.monotonic() - send_started) * 1000)
            self._handle_blocked_user(task, exc)
            self._log(
                "ERROR", "daily_report_send_failed", type(exc).__name__,
                user_id=task["user_id"], symbol=task["symbol"],
                details={
                    "queue_wait_ms": queue_wait_ms,
                    "report_build_ms": report_build_ms,
                    "telegram_send_ms": telegram_send_ms,
                },
            )
            return

        telegram_send_ms = round((time.monotonic() - send_started) * 1000)
        self._log(
            "INFO", "daily_report_sent", "ok",
            user_id=task["user_id"], symbol=task["symbol"],
            details={
                "queue_wait_ms": queue_wait_ms,
                "report_build_ms": report_build_ms,
                "telegram_send_ms": telegram_send_ms,
            },
        )
