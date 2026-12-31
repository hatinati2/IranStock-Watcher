"""Independent long-polling bot with membership gate and per-user symbol lists.

Market collection and user delivery are implemented in later stages. This
process never opens or changes the manager's existing watcher database.
"""
from __future__ import annotations

import logging
import os
import re
import signal
import threading
import time
from dataclasses import dataclass
from urllib.parse import urlparse

from user_bot.database import UserBotDatabase
from user_bot.configuration import decode_telegram_proxy_b64
from user_bot.proxy import TelegramProxyPoolManager
from user_bot.telegram_api import TelegramAPIError, TelegramBotAPI
from user_bot.tsetmc import search_symbols as search_tsetmc_symbols
from user_bot.market_data import TSETMCRequestGate, UserMarketCollector
from user_bot.daily_report import DailySymbolReportWorker

LOGGER = logging.getLogger("iranstock_user_bot")
MEMBERSHIP_CACHE_SECONDS = 300
POLL_TIMEOUT_SECONDS = 25
DAILY_REPORT_COOLDOWN_SECONDS = 10.0


@dataclass(frozen=True)
class BotConfig:
    token: str
    required_channel: str
    join_url: str
    database_path: str
    telegram_proxy: str = ""
    membership_cache_seconds: int = MEMBERSHIP_CACHE_SECONDS
    tsetmc_interval_seconds: int = 45
    tsetmc_state_interval_seconds: int = 60
    codal_interval_seconds: int = 180

    @classmethod
    def from_env(cls):
        token = os.environ.get("USER_BOT_TOKEN", "").strip()
        channel = os.environ.get("USER_BOT_REQUIRED_CHANNEL", "").strip()
        join_url = os.environ.get("USER_BOT_JOIN_URL", "").strip()
        database_path = os.environ.get(
            "USER_BOT_DB_PATH",
            "/opt/iranstock-watcher/data/user-bot.sqlite3",
        ).strip()
        if not token or ":" not in token:
            raise RuntimeError("USER_BOT_TOKEN is missing or invalid.")
        if not channel:
            raise RuntimeError("USER_BOT_REQUIRED_CHANNEL is missing.")
        parsed = urlparse(join_url)
        if parsed.scheme != "https" or parsed.netloc not in {"t.me", "www.t.me"}:
            raise RuntimeError("USER_BOT_JOIN_URL must be an HTTPS t.me link.")
        if not database_path:
            raise RuntimeError("USER_BOT_DB_PATH must not be empty.")
        telegram_proxy = decode_telegram_proxy_b64(
            os.environ.get("USER_BOT_TELEGRAM_PROXY_B64", "")
        )
        try:
            tsetmc_interval = max(20, min(600, int(os.environ.get("USER_BOT_TSETMC_INTERVAL", "45"))))
            tsetmc_state_interval = max(
                20, min(600, int(os.environ.get("USER_BOT_TSETMC_STATE_INTERVAL", "60")))
            )
            codal_interval = max(120, min(3600, int(os.environ.get("USER_BOT_CODAL_INTERVAL", "180"))))
        except (TypeError, ValueError) as exc:
            raise RuntimeError("User-bot collector intervals must be integers.") from exc
        return cls(
            token, channel, join_url, database_path, telegram_proxy=telegram_proxy,
            tsetmc_interval_seconds=tsetmc_interval,
            tsetmc_state_interval_seconds=tsetmc_state_interval,
            codal_interval_seconds=codal_interval,
        )


class UserBot:
    def __init__(
        self,
        config: BotConfig,
        database: UserBotDatabase,
        api: TelegramBotAPI,
        *,
        symbol_search=None,
        delivery_api=None,
        report_api=None,
    ):
        self.config = config
        self.db = database
        self.api = api
        # The long-polling client remains on the update thread. A separate
        # client/session handles delivery-worker requests in production.
        self.delivery_api = delivery_api or api
        self.report_api = report_api or self.delivery_api
        self.symbol_search = symbol_search or search_tsetmc_symbols
        self.market_collector = None
        self.tsetmc_collector = None
        self.tsetmc_state_collector = None
        self.codal_collector = None
        self.tsetmc_request_gate = None
        self.daily_report_worker = None
        self._running = False
        self._stop_event = None
        self._daily_report_ui_lock = threading.Lock()
        self._daily_report_ui_tokens = {}

    def _initialize_market_collectors(self):
        # Each collector owns its requests.Session. All TSETMC requests share
        # one gate so the separate workers cannot overload the CDN concurrently.
        self.tsetmc_request_gate = TSETMCRequestGate(
            minimum_interval_seconds=0.35
        )
        self.daily_report_worker = DailySymbolReportWorker(
            self.db,
            self.report_api,
            request_gate=self.tsetmc_request_gate,
            required_channel=self.config.required_channel,
            cooldown_seconds=DAILY_REPORT_COOLDOWN_SECONDS,
        )
        self.tsetmc_collector = UserMarketCollector(
            self.db, tsetmc_request_gate=self.tsetmc_request_gate
        )
        self.tsetmc_state_collector = UserMarketCollector(
            self.db, tsetmc_request_gate=self.tsetmc_request_gate
        )
        # Only the state-change collector rotates across the TSETMC host/IP
        # routes. The observer-message and Codal collectors remain unchanged.
        self.tsetmc_state_collector.enable_tsetmc_state_route_rotation()
        self.codal_collector = UserMarketCollector(
            self.db, tsetmc_request_gate=self.tsetmc_request_gate
        )
        # Keep the old attribute as a compatibility alias for integrations
        # that inspect the primary market collector.
        self.market_collector = self.tsetmc_collector

    def _log(self, level, component, event, result, *, user_id=None, correlation_id="", details=None):
        log_details = details or {}
        self.db.log(
            level=level,
            component=component,
            event=event,
            result=result,
            user_id=user_id,
            correlation_id=correlation_id,
            details=log_details,
        )
        log_message = "%s %s result=%s user=%s correlation=%s"
        log_values = (
            component,
            event,
            result,
            self.db.mask_user_id(user_id),
            correlation_id,
        )
        # Keep Telegram's actionable error text visible in journalctl as well
        # as in user_bot_logs.details_json. The description is sanitized before
        # it reaches this method.
        if log_details.get("telegram_error_description"):
            log_message += " telegram_error_code=%s telegram_method=%s telegram_error_description=%r"
            log_values += (
                log_details.get("telegram_error_code"),
                log_details.get("telegram_method"),
                log_details["telegram_error_description"],
            )
            retry_after = log_details.get("telegram_retry_after_seconds")
            if retry_after is not None:
                log_message += " telegram_retry_after_seconds=%s"
                log_values += (retry_after,)
        if log_details.get("http_status") is not None:
            log_message += " http_status=%s request_url=%s"
            log_values += (
                log_details.get("http_status"),
                log_details.get("request_url", ""),
            )
            if log_details.get("http_reason"):
                log_message += " http_reason=%r"
                log_values += (log_details["http_reason"],)
            if log_details.get("retry_after"):
                log_message += " retry_after=%s"
                log_values += (log_details["retry_after"],)
            if log_details.get("response_time_ms") is not None:
                log_message += " response_time_ms=%s"
                log_values += (log_details["response_time_ms"],)
        getattr(LOGGER, level.lower(), LOGGER.info)(log_message, *log_values)

    def _telegram_error_details(self, exc):
        """Return safe, structured details for a Telegram Bot API error."""
        if not isinstance(exc, TelegramAPIError):
            return {}

        description = str(exc.description or "Telegram API request failed.")
        token = str(self.config.token or "").strip()
        if token:
            description = description.replace(token, "[REDACTED]")
        # Defend against a token echoed in a URL or error body even if it is
        # not exactly the token currently configured on this bot instance.
        description = re.sub(
            r"(?i)(https?://api\.telegram\.org/bot)[^/\s]+",
            r"\1[REDACTED]",
            description,
        )
        description = re.sub(
            r"\b[0-9]{5,}:[A-Za-z0-9_-]{6,}\b",
            "[REDACTED]",
            description,
        )

        details = {
            "telegram_error_code": exc.error_code,
            "telegram_error_description": description[:300],
            "telegram_method": exc.method,
        }
        if exc.retry_after is not None:
            details["telegram_retry_after_seconds"] = exc.retry_after
        return details

    @staticmethod
    def _is_user_blocked_error(exc) -> bool:
        """Return true only for Telegram's explicit user-blocked-bot response."""
        return bool(
            isinstance(exc, TelegramAPIError)
            and exc.error_code == 403
            and "bot was blocked by the user"
            in str(exc.description or "").casefold()
        )

    def _mark_user_blocked(self, user_id: int, correlation_id: str = "") -> dict:
        result = self.db.mark_user_blocked(
            user_id,
            reason="Telegram 403: bot was blocked by the user.",
        )
        self._log(
            "WARNING",
            "telegram_delivery",
            "recipient_blocked",
            "blocked",
            user_id=user_id,
            correlation_id=correlation_id,
            details=result,
        )
        return result

    @staticmethod
    def _is_member(member: dict) -> bool:
        status = str(member.get("status", "")).lower()
        if status in {"creator", "administrator", "member"}:
            return True
        if status == "restricted":
            return bool(member.get("is_member"))
        return False

    def _membership_keyboard(self):
        return {
            "inline_keyboard": [
                [{"text": "عضویت در کانال", "url": self.config.join_url}],
                [{"text": "بررسی عضویت", "callback_data": "membership:check"}],
            ]
        }

    def _send_membership_prompt(self, chat_id: int):
        self._send_bot_message(
            chat_id,
            "برای استفاده از ربات، ابتدا در کانال اطلاع‌رسانی عضو شو و سپس دکمه «بررسی عضویت» را بزن.",
            self._membership_keyboard(),
        )

    def refresh_membership(
        self,
        user_id: int,
        chat_id: int,
        correlation_id: str = "",
        *,
        api=None,
    ) -> bool | None:
        started_at = time.monotonic()
        active_api = api or self.api
        try:
            member = active_api.get_chat_member(self.config.required_channel, user_id)
            if not isinstance(member, dict):
                raise TelegramAPIError(None, "Telegram returned an invalid membership response.")
            is_member = self._is_member(member)
            status = str(member.get("status", "unknown"))
            valid_until = time.time() + self.config.membership_cache_seconds if is_member else 0
            self.db.record_membership(
                user_id=user_id,
                channel_id=self.config.required_channel,
                member_status=status,
                is_member=is_member,
                valid_until=valid_until,
            )
            self._log(
                "INFO" if is_member else "WARNING",
                "membership",
                "membership_checked",
                "member" if is_member else "not_member",
                user_id=user_id,
                correlation_id=correlation_id,
                details={
                    "status": status,
                    "duration_ms": round((time.monotonic() - started_at) * 1000),
                },
            )
            return is_member
        except Exception as exc:
            error_code = exc.error_code if isinstance(exc, TelegramAPIError) else None
            self.db.record_membership(
                user_id=user_id,
                channel_id=self.config.required_channel,
                member_status="error",
                is_member=False,
                valid_until=0,
                error_code=error_code,
            )
            self._log(
                "ERROR",
                "membership",
                "membership_check_failed",
                "temporary_error",
                user_id=user_id,
                correlation_id=correlation_id,
                details={
                    **self._telegram_error_details(exc),
                    "error_type": type(exc).__name__,
                    "duration_ms": round((time.monotonic() - started_at) * 1000),
                },
            )
            return None

    def check_membership(self, user_id: int, chat_id: int, correlation_id: str = "") -> bool:
        # A recently verified member should not incur another Telegram round
        # trip when they tap the membership button repeatedly.
        if self._has_access(user_id):
            self._log(
                "INFO",
                "membership",
                "membership_check_reused_cache",
                "member",
                user_id=user_id,
                correlation_id=correlation_id,
            )
            return True
        return self.refresh_membership(user_id, chat_id, correlation_id) is True

    def _record_bot_send_status(self, status: str, error_type: str = "") -> None:
        # Statistics must never change the delivery outcome: a metrics write
        # failure must not trigger a duplicate Telegram send.
        try:
            self.db.record_bot_send(status=status, error_type=error_type)
        except Exception:
            LOGGER.exception("Unable to record user-bot outbound message statistics")

    def _send_bot_message(
        self, chat_id: int, text: str, reply_markup: dict | None = None
    ):
        """Send and count one ordinary bot reply (not a market notification)."""
        try:
            result = self.api.send_message(chat_id, text, reply_markup)
        except Exception as exc:
            self._record_bot_send_status("failed", type(exc).__name__)
            raise
        self._record_bot_send_status("sent")
        return result

    @staticmethod
    def _notification_text(message: dict) -> str:
        if message["source"] == "codal":
            text = (
                "📊 اطلاعیه جدید کدال\n"
                f"نماد: {message['symbol']}\n"
                f"زمان: {message['published_at']}\n"
                f"عنوان: {message['title']}\n"
                f"لینک: {message['url']}"
            )
        else:
            text = (
                "🔔 پیام جدید ناظر TSETMC\n"
                f"نماد: {message['symbol']}\n"
                f"زمان: {message['published_at']}\n"
                f"عنوان: {message['title']}\n\n"
                f"{message['body']}"
            )
        return text[:3900]

    def dispatch_pending(self, *, limit: int = 10) -> dict:
        expired = self.db.expire_stale_deliveries()
        if expired:
            self._log(
                "WARNING", "delivery_queue", "stale_deliveries_suppressed",
                "skipped", details={"count": expired},
            )
        deliveries = self.db.get_pending_deliveries(limit=limit)
        summary = {"checked": 0, "sent": 0, "skipped": 0, "retrying": 0, "failed": 0}
        for item in deliveries:
            summary["checked"] += 1
            user_id = int(item["telegram_user_id"])
            correlation_id = f"delivery-{item['delivery_id']}"

            # A previous delivery in this same batch may have just blocked
            # this recipient and suppressed all of their queued rows.
            if self.db.is_user_blocked(user_id):
                summary["skipped"] += 1
                continue

            if not self._has_access(user_id):
                membership = self.refresh_membership(
                    user_id,
                    int(item["chat_id"]),
                    correlation_id,
                    api=self.delivery_api,
                )
                if membership is None:
                    delay = 60
                    status = self.db.retry_delivery(
                        delivery_id=item["delivery_id"],
                        error="Membership verification temporarily unavailable.",
                        delay_seconds=delay,
                    )
                    summary["retrying" if status == "pending" else "failed"] += 1
                    self._log(
                        "WARNING", "telegram_delivery", "membership_check_deferred",
                        status, user_id=user_id, correlation_id=correlation_id,
                        details={"retry_delay_seconds": delay},
                    )
                    continue
                if not membership:
                    self.db.mark_delivery_skipped(
                        item["delivery_id"], "Required channel membership not verified."
                    )
                    summary["skipped"] += 1
                    self._log(
                        "WARNING", "telegram_delivery", "delivery_skipped",
                        "membership_required", user_id=user_id,
                        correlation_id=correlation_id,
                    )
                    continue

            try:
                self.delivery_api.send_message(
                    int(item["chat_id"]),
                    self._notification_text(item),
                )
                # Prevent a recovered queue from becoming a Telegram burst.
                time.sleep(0.7)
            except Exception as exc:
                if self._is_user_blocked_error(exc):
                    self._mark_user_blocked(user_id, correlation_id)
                    summary["skipped"] += 1
                    continue
                error_code = exc.error_code if isinstance(exc, TelegramAPIError) else None
                retry_after = exc.retry_after if isinstance(exc, TelegramAPIError) else None
                transient = (
                    error_code == 429
                    or (error_code is not None and 500 <= error_code <= 599)
                    or error_code is None
                )
                attempts = int(item.get("attempts", 0)) + 1
                delay = max(
                    1,
                    int(retry_after or min(900, 2 ** min(attempts, 9))),
                )
                status = self.db.retry_delivery(
                    delivery_id=item["delivery_id"],
                    error=f"Telegram delivery error ({error_code or type(exc).__name__}).",
                    delay_seconds=delay,
                    max_attempts=8 if transient else 1,
                )
                key = "retrying" if status == "pending" else "failed"
                summary[key] += 1
                self._log(
                    "ERROR", "telegram_delivery", "delivery_failed",
                    status, user_id=user_id, correlation_id=correlation_id,
                    details={
                        **self._telegram_error_details(exc),
                        "error_type": type(exc).__name__,
                        "retry_delay_seconds": delay if status == "pending" else 0,
                        "attempt": attempts,
                    },
                )
            else:
                self.db.mark_delivery_sent(item["delivery_id"])
                summary["sent"] += 1
                self._log(
                    "INFO", "telegram_delivery", "delivery_sent", "ok",
                    user_id=user_id, correlation_id=correlation_id,
                    details={
                        "source": item["source"],
                        "symbol": item["symbol"],
                    },
                )

        if any(summary.values()):
            self._log(
                "INFO" if summary["failed"] == 0 else "WARNING",
                "delivery_queue", "dispatch_cycle_completed",
                "partial" if summary["failed"] else "ok",
                details=summary,
            )
        return summary

    def dispatch_manual_broadcasts(self, *, limit: int = 5) -> dict:
        """Deliver queued admin messages to users without verified membership."""
        deliveries = self.db.get_pending_manual_broadcast_deliveries(limit=limit)
        summary = {"checked": 0, "sent": 0, "retrying": 0, "failed": 0}
        for item in deliveries:
            summary["checked"] += 1
            delivery_id = int(item["delivery_id"])
            user_id = int(item["telegram_user_id"])
            broadcast_id = int(item["broadcast_id"])
            correlation_id = f"manual-broadcast-{broadcast_id}-{delivery_id}"
            if self.db.is_user_blocked(user_id):
                summary["failed"] += 1
                continue
            try:
                self.delivery_api.send_message(
                    int(item["chat_id"]),
                    str(item["message"]),
                )
            except Exception as exc:
                if self._is_user_blocked_error(exc):
                    self._mark_user_blocked(user_id, correlation_id)
                    summary["failed"] += 1
                    continue
                error_code = exc.error_code if isinstance(exc, TelegramAPIError) else None
                retry_after = exc.retry_after if isinstance(exc, TelegramAPIError) else None
                transient = (
                    error_code == 429
                    or (error_code is not None and 500 <= error_code <= 599)
                    or error_code is None
                )
                attempts = int(item.get("attempts", 0)) + 1
                delay = max(
                    1,
                    int(retry_after or min(900, 2 ** min(attempts, 9))),
                )
                status = self.db.retry_manual_broadcast_delivery(
                    delivery_id=delivery_id,
                    error=f"Telegram manual broadcast error ({error_code or type(exc).__name__}).",
                    delay_seconds=delay,
                    max_attempts=8 if transient else 1,
                )
                summary["retrying" if status == "pending" else "failed"] += 1
                self._log(
                    "ERROR" if status == "failed" else "WARNING",
                    "manual_broadcast",
                    "manual_broadcast_delivery_failed",
                    status,
                    user_id=user_id,
                    correlation_id=correlation_id,
                    details={
                        **self._telegram_error_details(exc),
                        "error_type": type(exc).__name__,
                        "retry_delay_seconds": delay if status == "pending" else 0,
                        "attempt": attempts,
                    },
                )
            else:
                marked = self.db.mark_manual_broadcast_delivery_sent(delivery_id)
                if marked:
                    summary["sent"] += 1
                    self._log(
                        "INFO",
                        "manual_broadcast",
                        "manual_broadcast_delivery_sent",
                        "ok",
                        user_id=user_id,
                        correlation_id=correlation_id,
                    )
                # Keep admin reminders well below Telegram's broadcast limits.
                time.sleep(0.7)

        if any(summary.values()):
            self._log(
                "INFO" if summary["failed"] == 0 else "WARNING",
                "manual_broadcast",
                "manual_broadcast_dispatch_completed",
                "partial" if summary["failed"] else "ok",
                details=summary,
            )
        return summary

    @staticmethod
    def _http_error_details(exc):
        """Extract bounded, credential-safe diagnostics from an HTTP failure."""
        response = getattr(exc, "response", None)
        request = getattr(response, "request", None) or getattr(exc, "request", None)
        details = {}

        request_url = getattr(response, "url", None) or getattr(request, "url", None)
        if request_url:
            try:
                parsed_url = urlparse(str(request_url))
                # Query strings and fragments are omitted to avoid recording tokens
                # or other caller-provided values in logs.
                details["request_url"] = parsed_url._replace(
                    query="", fragment=""
                ).geturl()[:500]
            except Exception:
                details["request_url"] = str(request_url).split("?", 1)[0][:500]

        request_method = getattr(request, "method", None)
        if request_method:
            details["request_method"] = str(request_method)[:16].upper()

        for attr, detail_name in (
            ("tsetmc_route", "tsetmc_route"),
            ("tsetmc_route_ip", "tsetmc_route_ip"),
            ("tsetmc_route_attempts", "tsetmc_route_attempts"),
        ):
            value = getattr(exc, attr, None)
            if value is not None:
                details[detail_name] = value
        routes_tried = getattr(exc, "tsetmc_routes_tried", None)
        if routes_tried:
            details["tsetmc_routes_tried"] = routes_tried

        if response is None:
            return details

        status_code = getattr(response, "status_code", None)
        if status_code is not None:
            details["http_status"] = status_code

        reason = getattr(response, "reason", None)
        if reason:
            details["http_reason"] = str(reason)[:120]

        headers = getattr(response, "headers", {}) or {}
        for header_name, detail_name in (
            ("Retry-After", "retry_after"),
            ("Content-Type", "response_content_type"),
            ("Server", "response_server"),
            ("Via", "response_via"),
            ("X-Cache", "response_cache"),
        ):
            value = headers.get(header_name) or headers.get(header_name.lower())
            if value:
                details[detail_name] = str(value)[:160]

        elapsed = getattr(response, "elapsed", None)
        if elapsed is not None:
            try:
                details["response_time_ms"] = round(
                    elapsed.total_seconds() * 1000
                )
            except (AttributeError, TypeError, ValueError, OverflowError):
                pass

        body = getattr(response, "text", None)
        if not body:
            raw_body = getattr(response, "content", b"")
            if isinstance(raw_body, bytes):
                body = raw_body.decode("utf-8", errors="replace")
            elif raw_body:
                body = str(raw_body)
        if body:
            details["response_body_excerpt"] = re.sub(
                r"\s+", " ", str(body)
            ).strip()[:240]

        return details

    def _run_periodic_collector(
        self,
        stop_event,
        *,
        poll_method,
        interval_seconds: int,
        component: str,
        error_backoff_initial_seconds: int = 0,
        error_backoff_max_seconds: int = 0,
    ):
        # Poll immediately, then wait from completion. Selected collectors can
        # opt into bounded exponential backoff so a failing upstream endpoint
        # is not hammered on every ordinary polling interval.
        interval = max(1, int(interval_seconds))
        backoff_initial = max(0, int(error_backoff_initial_seconds))
        backoff_max = max(backoff_initial, int(error_backoff_max_seconds))
        consecutive_failures = 0

        while not stop_event.is_set():
            try:
                poll_method()
            except Exception as exc:
                consecutive_failures += 1
                details = {"error_type": type(exc).__name__}
                details.update(self._http_error_details(exc))
                if backoff_initial:
                    exponent = min(consecutive_failures - 1, 10)
                    delay = min(backoff_max, backoff_initial * (2 ** exponent))
                    details["retry_in_seconds"] = delay
                else:
                    delay = interval
                self._log(
                    "ERROR", component, "poll_cycle_crashed", "error",
                    details=details,
                )
            else:
                consecutive_failures = 0
                delay = interval

            if stop_event.wait(delay):
                break

    def _tsetmc_worker_loop(self, stop_event):
        collector = self.tsetmc_collector
        self._log("INFO", "worker_health", "tsetmc_worker_started", "ok")
        try:
            self._run_periodic_collector(
                stop_event,
                poll_method=collector.poll_tsetmc,
                interval_seconds=self.config.tsetmc_interval_seconds,
                component="tsetmc_collector",
            )
        finally:
            collector.close()
            self._log("INFO", "worker_health", "tsetmc_worker_stopped", "ok")

    def _tsetmc_state_worker_loop(self, stop_event):
        collector = self.tsetmc_state_collector
        self._log("INFO", "worker_health", "tsetmc_state_worker_started", "ok")

        def poll_state_changes():
            summary = collector.poll_tsetmc_state_changes()
            self._log(
                "INFO",
                "tsetmc_state_collector",
                "poll_cycle_completed",
                "baseline" if summary.get("state_baseline") else "ok",
                details=summary,
            )

        try:
            self._run_periodic_collector(
                stop_event,
                poll_method=poll_state_changes,
                interval_seconds=self.config.tsetmc_state_interval_seconds,
                component="tsetmc_state_collector",
                error_backoff_initial_seconds=120,
                error_backoff_max_seconds=600,
            )
        finally:
            collector.close()
            self._log("INFO", "worker_health", "tsetmc_state_worker_stopped", "ok")

    def _codal_worker_loop(self, stop_event):
        collector = self.codal_collector
        self._log("INFO", "worker_health", "codal_worker_started", "ok")
        try:
            self._run_periodic_collector(
                stop_event,
                poll_method=collector.poll_codal_with_fallback,
                interval_seconds=self.config.codal_interval_seconds,
                component="codal_collector",
            )
        finally:
            collector.close()
            self._log("INFO", "worker_health", "codal_worker_stopped", "ok")

    def _delivery_worker_loop(self, stop_event):
        self._log("INFO", "worker_health", "delivery_worker_started", "ok")
        try:
            while not stop_event.is_set():
                try:
                    self.dispatch_pending(limit=10)
                    self.dispatch_manual_broadcasts(limit=5)
                except Exception as exc:
                    self._log(
                        "ERROR", "delivery_queue", "dispatch_cycle_crashed", "error",
                        details={"error_type": type(exc).__name__},
                    )
                if stop_event.wait(3):
                    break
        finally:
            self._log("INFO", "worker_health", "delivery_worker_stopped", "ok")

    def process_update(self, update: dict) -> bool:
        update_id = update.get("update_id")
        if update_id is None:
            return True
        update_id = int(update_id)
        if self.db.is_update_processed(update_id):
            return True

        correlation_id = str(update_id)
        try:
            message = update.get("message")
            if isinstance(message, dict):
                self._handle_message(message, correlation_id)
            callback = update.get("callback_query")
            if isinstance(callback, dict):
                self._handle_callback(callback, correlation_id)
        except Exception as exc:
            # Permanent Telegram client errors must not pin the long-polling
            # offset. One user who blocked the bot (403), or one malformed
            # request (400), would otherwise be retried forever and prevent
            # every later user's update from being processed.
            if isinstance(exc, TelegramAPIError) and exc.error_code in {400, 403}:
                sender = {}
                failed_message = update.get("message")
                if isinstance(failed_message, dict):
                    sender = failed_message.get("from") or {}
                failed_callback = update.get("callback_query")
                if isinstance(failed_callback, dict) and not sender:
                    sender = failed_callback.get("from") or {}
                failed_user_id = sender.get("id")
                if self._is_user_blocked_error(exc) and failed_user_id is not None:
                    self._mark_user_blocked(int(failed_user_id), correlation_id)

                # Acknowledge this specific update in the local offset store;
                # a later /start from the same user gets a new update_id.
                self.db.record_update(update_id)
                self._log(
                    "WARNING",
                    "bot_updates",
                    "update_skipped_permanent_telegram_error",
                    "skipped",
                    user_id=failed_user_id,
                    correlation_id=correlation_id,
                    details={
                        **self._telegram_error_details(exc),
                        "error_type": type(exc).__name__,
                        "permanent": True,
                    },
                )
                return True

            self._log(
                "ERROR",
                "bot_updates",
                "update_processing_failed",
                "retrying",
                correlation_id=correlation_id,
                details={
                    **self._telegram_error_details(exc),
                    "error_type": type(exc).__name__,
                },
            )
            return False

        self.db.record_update(update_id)
        return True

    def _has_access(self, user_id: int) -> bool:
        return self.db.has_valid_membership(
            user_id,
            self.config.required_channel,
            time.time(),
        )

    def _send_or_edit_message(
        self, chat_id: int, text: str, reply_markup: dict | None = None,
        *, message_id: int | None = None,
    ):
        """Edit an existing bot UI message when possible, otherwise send one."""
        if message_id is not None:
            try:
                return self.api.edit_message_text(
                    chat_id, int(message_id), text, reply_markup
                )
            except TelegramAPIError as exc:
                description = str(exc.description or "").casefold()
                if exc.error_code == 400 and "message is not modified" in description:
                    return {"message_id": int(message_id)}
                recoverable = (
                    "message to edit not found",
                    "message can't be edited",
                    "message can not be edited",
                    "message_id_invalid",
                )
                if exc.error_code != 400 or not any(
                    marker in description for marker in recoverable
                ):
                    raise
        return self._send_bot_message(chat_id, text, reply_markup)

    def _send_new_symbol_flow(
        self, user_id: int, chat_id: int, text: str,
        reply_markup: dict | None = None,
    ) -> int | None:
        """Reply with a fresh message below the user's latest symbol query.

        Retire the previous flow message's inline keyboard first so old search
        results cannot be selected after a newer query has been submitted.
        """
        previous_id = self._symbol_flow_message_id(user_id)
        if previous_id is not None:
            try:
                self.api.edit_message_reply_markup(
                    chat_id, previous_id, {"inline_keyboard": []}
                )
            except TelegramAPIError as exc:
                description = str(exc.description or "").casefold()
                recoverable = (
                    "message is not modified",
                    "message to edit not found",
                    "message can't be edited",
                    "message can not be edited",
                    "message_id_invalid",
                )
                if exc.error_code != 400 or not any(
                    marker in description for marker in recoverable
                ):
                    raise

        result = self._send_bot_message(chat_id, text, reply_markup)
        saved_id = result.get("message_id") if isinstance(result, dict) else None
        if saved_id is None:
            self.db.clear_user_state(user_id, "symbol_flow_message_id")
            return None
        self.db.set_user_state(user_id, "symbol_flow_message_id", str(saved_id))
        return int(saved_id)

    def _symbol_flow_message_id(self, user_id: int) -> int | None:
        raw = self.db.get_user_state(user_id, "symbol_flow_message_id")
        try:
            value = int(raw)
        except (TypeError, ValueError):
            return None
        return value if value > 0 else None

    def _show_symbol_flow(
        self, user_id: int, chat_id: int, text: str,
        reply_markup: dict | None = None, *, message_id: int | None = None,
    ) -> int | None:
        target_id = message_id or self._symbol_flow_message_id(user_id)
        result = self._send_or_edit_message(
            chat_id, text, reply_markup, message_id=target_id
        )
        saved_id = result.get("message_id") if isinstance(result, dict) else None
        if saved_id is None:
            saved_id = target_id
        if saved_id is not None:
            self.db.set_user_state(user_id, "symbol_flow_message_id", str(saved_id))
            return int(saved_id)
        return None

    def _clear_symbol_flow(self, user_id: int):
        self.db.clear_user_state(user_id, "pending_action")
        self.db.clear_user_state(user_id, "symbol_flow_message_id")

    @staticmethod
    def _symbol_flow_keyboard():
        return {
            "inline_keyboard": [
                [{"text": "➕ جست‌وجوی نماد بعدی", "callback_data": "symbol:next"}],
                [{"text": "✅ اتمام و مشاهده فهرست", "callback_data": "symbol:finish"}],
            ]
        }

    def _send_main_menu(self, chat_id: int, message_id: int | None = None):
        self._send_or_edit_message(
            chat_id,
            "عضویت شما تأیید شده است. از منوی زیر نمادهای موردعلاقه‌ات را مدیریت کن.",
            {
                "inline_keyboard": [
                    [{"text": "🔎 جست‌وجو و افزودن نماد", "callback_data": "symbols:search"}],
                    [{"text": "📋 نمادهای من", "callback_data": "symbols:list"}],
                    [{"text": "📊 گزارش روزانه نماد", "callback_data": "dr:list"}],
                ]
            },
            message_id=message_id,
        )

    def _daily_report_timer_is_current(self, user_id: int, token: int) -> bool:
        with self._daily_report_ui_lock:
            return self._daily_report_ui_tokens.get(int(user_id)) == token

    def _cancel_daily_report_timer(self, user_id: int) -> None:
        with self._daily_report_ui_lock:
            user_id = int(user_id)
            self._daily_report_ui_tokens[user_id] = (
                self._daily_report_ui_tokens.get(user_id, 0) + 1
            )

    def _start_daily_report_countdown(
        self, user_id: int, chat_id: int, message_id: int | None, symbol: str
    ) -> None:
        seconds = float(
            getattr(
                self.daily_report_worker,
                "cooldown_seconds",
                DAILY_REPORT_COOLDOWN_SECONDS,
            )
        )
        if seconds <= 0:
            return
        with self._daily_report_ui_lock:
            token = self._daily_report_ui_tokens.get(int(user_id), 0) + 1
            self._daily_report_ui_tokens[int(user_id)] = token

        try:
            result = self._send_or_edit_message(
                chat_id,
                (
                    f"✅ گزارش روزانه {symbol} ثبت شد.\n\n"
                    f"⏳ تا انتخاب نماد بعدی: {int(seconds)} ثانیه"
                ),
                {"inline_keyboard": []},
                message_id=message_id,
            )
        except Exception:
            LOGGER.warning("Could not display daily-report cooldown timer", exc_info=True)
            return
        timer_message_id = (
            result.get("message_id") if isinstance(result, dict) else None
        )
        if timer_message_id is None:
            timer_message_id = message_id

        thread = threading.Thread(
            target=self._daily_report_countdown_worker,
            args=(
                int(user_id), int(chat_id), timer_message_id,
                str(symbol), seconds, token,
            ),
            name=f"iranstock-daily-report-timer-{int(user_id)}",
            daemon=True,
        )
        thread.start()

    def _daily_report_countdown_worker(
        self,
        user_id: int,
        chat_id: int,
        message_id: int | None,
        symbol: str,
        seconds: float,
        token: int,
    ) -> None:
        stop_event = self._stop_event
        first_wait = min(5.0, seconds / 2.0)
        if stop_event is not None:
            if stop_event.wait(first_wait):
                return
        else:
            time.sleep(first_wait)
        if not self._daily_report_timer_is_current(user_id, token):
            return

        remaining = max(1, int(round(seconds - first_wait)))
        try:
            self._send_or_edit_message(
                chat_id,
                (
                    f"✅ گزارش روزانه {symbol} ثبت شد.\n\n"
                    f"⏳ تا انتخاب نماد بعدی: {remaining} ثانیه"
                ),
                {"inline_keyboard": []},
                message_id=message_id,
            )
        except Exception:
            LOGGER.warning("Could not update daily-report countdown", exc_info=True)

        second_wait = max(0.0, seconds - first_wait)
        if stop_event is not None:
            if stop_event.wait(second_wait):
                return
        elif second_wait:
            time.sleep(second_wait)
        if not self._daily_report_timer_is_current(user_id, token):
            return

        try:
            self._send_daily_report_symbol_list(
                user_id, chat_id, message_id=message_id, ready=True
            )
        except Exception:
            LOGGER.warning("Could not restore daily-report symbol list", exc_info=True)

    def _send_daily_report_symbol_list(
        self,
        user_id: int,
        chat_id: int,
        message_id: int | None = None,
        *,
        ready: bool = False,
    ):
        """Show only symbols already selected by this Telegram user."""
        symbols = self.db.get_user_symbols(user_id)
        if not symbols:
            self._send_or_edit_message(
                chat_id,
                "هنوز نمادی انتخاب نکرده‌ای. ابتدا نماد موردنظرت را به فهرست شخصی اضافه کن.",
                {
                    "inline_keyboard": [
                        [{"text": "➕ افزودن نماد", "callback_data": "symbols:search"}],
                        [{"text": "بازگشت به منو", "callback_data": "menu:main"}],
                    ]
                },
                message_id=message_id,
            )
            return

        keyboard = []
        for item in symbols:
            ins_code = str(item.get("ins_code") or "").strip()
            symbol = str(item.get("symbol") or "").strip()
            callback_data = "dr:s:" + ins_code
            if not ins_code or not symbol or len(callback_data.encode("utf-8")) > 64:
                continue
            keyboard.append([{
                "text": f"📊 {symbol}"[:60],
                "callback_data": callback_data,
            }])

        keyboard.append([{
            "text": "بازگشت به منو",
            "callback_data": "menu:main",
        }])
        text = (
            ("✅ زمان انتظار تمام شد؛ حالا می‌تونی نماد بعدی رو انتخاب کنی.\n\n" if ready else "")
            + "📊 گزارش روزانه نماد\n"
            + "یکی از نمادهای فهرست شخصی‌ات را انتخاب کن:"
        )
        self._send_or_edit_message(
            chat_id, text, {"inline_keyboard": keyboard}, message_id=message_id
        )

    def _send_symbol_list(
        self, user_id: int, chat_id: int, message_id: int | None = None
    ):
        symbols = self.db.get_user_symbols(user_id)
        if not symbols:
            self._send_or_edit_message(
                chat_id,
                "هنوز نمادی انتخاب نکرده‌ای.",
                {
                    "inline_keyboard": [
                        [{"text": "🔎 جست‌وجو و افزودن نماد", "callback_data": "symbols:search"}],
                        [{"text": "بازگشت به منو", "callback_data": "menu:main"}],
                    ]
                },
                message_id=message_id,
            )
            return
        lines = [f"• {item['symbol']} — {item['name']}" for item in symbols[:30]]
        text = "نمادهای انتخابی شما:\n" + "\n".join(lines)
        if len(symbols) > 30:
            text += f"\nو {len(symbols) - 30} نماد دیگر."
        keyboard = [
            [{"text": f"حذف {item['symbol']}"[:60], "callback_data": f"symbol:remove:{item['ins_code']}"}]
            for item in symbols[:30]
            if len(item["ins_code"]) <= 48
        ]
        keyboard.append([{"text": "➕ افزودن نماد", "callback_data": "symbols:search"}])
        keyboard.append([{"text": "بازگشت به منو", "callback_data": "menu:main"}])
        self._send_or_edit_message(
            chat_id, text[:3900], {"inline_keyboard": keyboard},
            message_id=message_id,
        )

    def _begin_symbol_search(
        self, user_id: int, chat_id: int, message_id: int | None = None
    ):
        self.db.set_user_state(user_id, "pending_action", "search_symbol")
        self._show_symbol_flow(
            user_id,
            chat_id,
            "نام یا نماد شرکت را برای جست‌وجو بفرست. "
            "بعد از هر انتخاب می‌توانی نماد بعدی را هم همین‌جا جست‌وجو کنی. "
            "برای پایان، «اتمام و مشاهده فهرست» را بزن. "
            "(حداقل ۲ و حداکثر ۴۰ نویسه)",
            self._symbol_flow_keyboard(),
            message_id=message_id,
        )
        self._log("INFO", "symbol_search", "search_prompt_shown", "ok", user_id=user_id)

    def _search_and_send_results(self, user_id: int, chat_id: int, query: str, correlation_id: str):
        started_at = time.monotonic()
        query = " ".join(query.split()).strip()
        if not 2 <= len(query) <= 40:
            self._log(
                "WARNING", "symbol_search", "search_query_rejected", "invalid_length",
                user_id=user_id, correlation_id=correlation_id,
                details={"query_length": len(query)},
            )
            self._send_new_symbol_flow(
                user_id,
                chat_id,
                "عبارت جست‌وجو باید بین ۲ تا ۴۰ نویسه باشد. "
                "لطفاً نام نماد را دوباره بفرست یا فرایند را تمام کن.",
                self._symbol_flow_keyboard(),
            )
            return
        try:
            results = self.symbol_search(query)
        except Exception as exc:
            self._log(
                "ERROR", "symbol_search", "symbol_search_failed", "error",
                user_id=user_id, correlation_id=correlation_id,
                details={
                    "error_type": type(exc).__name__,
                    "duration_ms": round((time.monotonic() - started_at) * 1000),
                },
            )
            self._send_new_symbol_flow(
                user_id,
                chat_id,
                "جست‌وجوی نماد فعلاً با خطا روبه‌رو شد. "
                "کمی بعد نام نماد را دوباره بفرست یا فرایند را تمام کن.",
                self._symbol_flow_keyboard(),
            )
            return

        self._log(
            "INFO", "symbol_search", "symbol_search_completed",
            "results_found" if results else "no_results",
            user_id=user_id, correlation_id=correlation_id,
            details={
                "query_length": len(query),
                "result_count": len(results),
                "duration_ms": round((time.monotonic() - started_at) * 1000),
            },
        )
        if not results:
            self._send_new_symbol_flow(
                user_id,
                chat_id,
                "نمادی مطابق جست‌وجو پیدا نشد. نام نماد دیگری را بفرست.",
                self._symbol_flow_keyboard(),
            )
            return

        self.db.cache_symbol_candidates(
            user_id=user_id,
            candidates=results,
            expires_at=time.time() + 1800,
        )
        keyboard = []
        for item in results[:10]:
            label = f"{item['symbol']} — {item.get('name', '')}".strip()[:60]
            keyboard.append([{
                "text": label or item["symbol"],
                "callback_data": f"symbol:add:{item['ins_code']}",
            }])
        keyboard.append([{"text": "✅ اتمام و مشاهده فهرست", "callback_data": "symbol:finish"}])
        keyboard.append([{"text": "📋 فهرست نمادهای من", "callback_data": "symbols:list"}])
        self._send_new_symbol_flow(
            user_id,
            chat_id,
            "نتیجه جست‌وجو را انتخاب کن. بعد از انتخاب، می‌توانی نماد بعدی را بدون شروع دوباره جست‌وجو اضافه کنی:",
            {"inline_keyboard": keyboard},
        )

    def _handle_message(self, message: dict, correlation_id: str):
        chat = message.get("chat") or {}
        sender = message.get("from") or {}
        if chat.get("type") != "private" or not sender.get("id") or chat.get("id") != sender.get("id"):
            return
        user_id = int(sender["id"])
        chat_id = int(chat["id"])
        username = str(sender.get("username") or "")
        first_name = str(sender.get("first_name") or "")
        self.db.upsert_user(
            user_id=user_id,
            chat_id=chat_id,
            username=username,
            first_name=first_name,
        )
        text = str(message.get("text") or "").strip()

        if text.startswith(("/start", "/menu", "/symbols", "/dailyreport", "/search")):
            self._cancel_daily_report_timer(user_id)

        if text.startswith("/start"):
            self.db.restore_user_from_blocked(user_id)
            self._clear_symbol_flow(user_id)
            self._log("INFO", "bot_updates", "start_received", "accepted", user_id=user_id, correlation_id=correlation_id)
            if self._has_access(user_id):
                self._send_main_menu(chat_id)
            else:
                self._send_membership_prompt(chat_id)
            return

        if not self._has_access(user_id):
            self._send_membership_prompt(chat_id)
            return

        if text == "/menu":
            message_id = self._symbol_flow_message_id(user_id)
            self._clear_symbol_flow(user_id)
            self._send_main_menu(chat_id, message_id=message_id)
            return
        if text == "/symbols":
            message_id = self._symbol_flow_message_id(user_id)
            self._clear_symbol_flow(user_id)
            self._send_symbol_list(user_id, chat_id, message_id=message_id)
            return
        if text == "/dailyreport":
            message_id = self._symbol_flow_message_id(user_id)
            self._clear_symbol_flow(user_id)
            self._send_daily_report_symbol_list(
                user_id, chat_id, message_id=message_id
            )
            return
        if text == "/search":
            self._begin_symbol_search(
                user_id, chat_id, message_id=self._symbol_flow_message_id(user_id)
            )
            return
        if self.db.get_user_state(user_id, "pending_action") == "search_symbol" and text:
            self._search_and_send_results(user_id, chat_id, text, correlation_id)
            return

        self._send_bot_message(chat_id, "از منوی ربات استفاده کن یا دستور /menu را بفرست.")

    def _handle_callback(self, callback: dict, correlation_id: str):
        callback_id = str(callback.get("id") or "")
        sender = callback.get("from") or {}
        user_id = sender.get("id")
        message = callback.get("message") or {}
        chat = message.get("chat") or {}
        chat_id = chat.get("id")
        message_id = message.get("message_id")
        try:
            message_id = int(message_id) if message_id is not None else None
        except (TypeError, ValueError):
            message_id = None
        data = str(callback.get("data") or "")
        if callback_id:
            try:
                callback_hint = (
                    "در حال بررسی عضویت..."
                    if data == "membership:check"
                    else "در حال آماده‌سازی گزارش..."
                    if data.startswith("dr:s:")
                    else "در حال پردازش..."
                )
                self.api.answer_callback_query(callback_id, text=callback_hint)
            except Exception as exc:
                self._log(
                    "WARNING", "bot_updates", "callback_answer_failed", "ignored",
                    user_id=user_id, correlation_id=correlation_id,
                    details={
                        **self._telegram_error_details(exc),
                        "error_type": type(exc).__name__,
                    },
                )
        if (not user_id or not chat_id or chat.get("type") != "private"
                or int(chat_id) != int(user_id)):
            return
        user_id = int(user_id)
        chat_id = int(chat_id)
        self.db.upsert_user(user_id=user_id, chat_id=chat_id)

        if data == "membership:check":
            if self.check_membership(user_id, chat_id, correlation_id):
                self._send_main_menu(chat_id)
            else:
                self._send_membership_prompt(chat_id)
            return

        if not self._has_access(user_id):
            self._send_membership_prompt(chat_id)
            return

        if data == "dr:list":
            self._send_daily_report_symbol_list(
                user_id, chat_id, message_id=message_id
            )
            return
        if data.startswith("dr:s:"):
            ins_code = data[len("dr:s:"):]
            instrument = next(
                (
                    item for item in self.db.get_user_symbols(user_id)
                    if str(item.get("ins_code") or "") == ins_code
                ),
                None,
            )
            if instrument is None:
                self._send_daily_report_symbol_list(
                    user_id, chat_id, message_id=message_id
                )
                return
            if self.daily_report_worker is None:
                self._send_bot_message(
                    chat_id, "سرویس گزارش در دسترس نیست. کمی بعد دوباره تلاش کن."
                )
                return
            result = self.daily_report_worker.enqueue(
                user_id=user_id, chat_id=chat_id, instrument=instrument
            )
            if result == "full":
                self._send_bot_message(
                    chat_id, "صف گزارش‌ها موقتاً شلوغ است. کمی بعد دوباره تلاش کن."
                )
            elif result == "invalid":
                self._send_daily_report_symbol_list(
                    user_id, chat_id, message_id=message_id
                )
            elif result == "cooldown":
                remaining = 0.0
                remaining_getter = getattr(
                    self.daily_report_worker, "cooldown_remaining", None
                )
                if callable(remaining_getter):
                    remaining = float(remaining_getter(user_id) or 0.0)
                wait_seconds = max(1, int(remaining + 0.999))
                self._send_bot_message(
                    chat_id,
                    f"⏳ برای انتخاب نماد بعدی، {wait_seconds} ثانیه دیگر صبر کن.",
                )
            elif result == "queued":
                self._start_daily_report_countdown(
                    user_id, chat_id, message_id, instrument.get("symbol") or ins_code
                )
            return
        if data == "menu:main":
            self._clear_symbol_flow(user_id)
            self._send_main_menu(chat_id, message_id=message_id)
            return
        if data == "symbols:search":
            self._begin_symbol_search(user_id, chat_id, message_id=message_id)
            return
        if data == "symbols:list":
            self._clear_symbol_flow(user_id)
            self._send_symbol_list(user_id, chat_id, message_id=message_id)
            return
        if data == "symbol:next":
            self._begin_symbol_search(user_id, chat_id, message_id=message_id)
            return
        if data == "symbol:finish":
            # Keep the final list as the newest chat message, after the user's
            # last typed symbol. Close the older interactive flow message first.
            flow_message_id = message_id or self._symbol_flow_message_id(user_id)
            self._clear_symbol_flow(user_id)
            if flow_message_id is not None:
                self._send_or_edit_message(
                    chat_id,
                    "✅ فرایند افزودن نمادها پایان یافت.",
                    {"inline_keyboard": []},
                    message_id=flow_message_id,
                )
            self._send_symbol_list(user_id, chat_id)
            return

        if data.startswith("symbol:add:"):
            ins_code = data[len("symbol:add:"):]
            candidate = self.db.get_symbol_candidate(
                user_id=user_id, ins_code=ins_code, now=time.time()
            )
            if not candidate:
                self.db.set_user_state(user_id, "pending_action", "search_symbol")
                self._show_symbol_flow(
                    user_id,
                    chat_id,
                    "نتیجه جست‌وجو منقضی شده است. نام نماد را دوباره بفرست.",
                    self._symbol_flow_keyboard(),
                    message_id=message_id,
                )
                return
            added = self.db.add_symbol(
                user_id=user_id,
                ins_code=candidate["ins_code"],
                symbol=candidate["symbol"],
                name=candidate["name"],
                flow=candidate["flow"],
            )
            self._log(
                "INFO", "subscriptions", "symbol_added",
                "added" if added else "already_selected",
                user_id=user_id, correlation_id=correlation_id,
                details={"symbol": candidate["symbol"], "ins_code": candidate["ins_code"]},
            )
            self.db.set_user_state(user_id, "pending_action", "search_symbol")
            self._show_symbol_flow(
                user_id,
                chat_id,
                f"✅ نماد {candidate['symbol']} "
                + ("به فهرست شخصی تو اضافه شد." if added else "از قبل در فهرست تو وجود دارد.")
                + "\n\nبرای افزودن نماد بعدی، نام یا نماد آن را همین‌جا بفرست.",
                self._symbol_flow_keyboard(),
                message_id=message_id,
            )
            return

        if data.startswith("symbol:remove:"):
            ins_code = data[len("symbol:remove:"):]
            removed = self.db.remove_symbol(user_id=user_id, ins_code=ins_code)
            self._log(
                "INFO", "subscriptions", "symbol_removed",
                "removed" if removed else "not_found",
                user_id=user_id, correlation_id=correlation_id,
                details={"ins_code": ins_code},
            )
            self._clear_symbol_flow(user_id)
            self._send_symbol_list(user_id, chat_id, message_id=message_id)
            return

    def run(self, stop_event=None):
        stop_event = stop_event or _STOP_EVENT
        self._stop_event = stop_event
        self.db.initialize()
        recovered = self.db.recover_blocked_users_from_logs()
        if recovered["users_recovered"]:
            self._log(
                "WARNING",
                "telegram_delivery",
                "blocked_users_recovered_from_history",
                "blocked",
                details=recovered,
            )
        try:
            self.api.get_me()
        except Exception as exc:
            self._log(
                "CRITICAL", "worker_health", "bot_startup_failed", "error",
                details={
                    **self._telegram_error_details(exc),
                    "error_type": type(exc).__name__,
                },
            )
            raise
        try:
            self.api.set_my_commands([
                {"command": "start", "description": "شروع و منوی اصلی"},
                {"command": "search", "description": "جستجو و افزودن نماد"},
                {"command": "symbols", "description": "نمایش نمادهای من"},
                {"command": "dailyreport", "description": "گزارش روزانه نماد"},
            ])
            self.api.set_chat_menu_button({"type": "commands"})
            self._log(
                "INFO", "telegram_menu", "commands_registered", "ok",
                details={"commands": ["start", "search", "symbols", "dailyreport"]},
            )
        except Exception as exc:
            # Menu setup must not prevent the polling worker from starting.
            self._log(
                "WARNING", "telegram_menu", "menu_configuration_failed", "ignored",
                details={
                    **self._telegram_error_details(exc),
                    "error_type": type(exc).__name__,
                },
            )
        self._log("INFO", "worker_health", "bot_started", "ok")
        self._initialize_market_collectors()
        # Preserve compatibility with tests/integrations that replace the
        # collector initializer while still keeping the report worker isolated.
        if self.daily_report_worker is None:
            self.daily_report_worker = DailySymbolReportWorker(
                self.db,
                self.report_api,
                request_gate=self.tsetmc_request_gate,
                required_channel=self.config.required_channel,
                cooldown_seconds=DAILY_REPORT_COOLDOWN_SECONDS,
            )
        workers = [
            threading.Thread(
                target=self._tsetmc_worker_loop,
                args=(stop_event,),
                name="iranstock-userbot-tsetmc-worker",
                daemon=True,
            ),
            threading.Thread(
                target=self._tsetmc_state_worker_loop,
                args=(stop_event,),
                name="iranstock-userbot-tsetmc-state-worker",
                daemon=True,
            ),
            threading.Thread(
                target=self._codal_worker_loop,
                args=(stop_event,),
                name="iranstock-userbot-codal-worker",
                daemon=True,
            ),
            threading.Thread(
                target=self._delivery_worker_loop,
                args=(stop_event,),
                name="iranstock-userbot-delivery-worker",
                daemon=True,
            ),
            threading.Thread(
                target=self.daily_report_worker.run,
                args=(stop_event,),
                name="iranstock-userbot-daily-report-worker",
                daemon=True,
            ),
        ]
        started_workers = []
        # Let Telegram's pending-update queue be the source of truth.
        # A persistent local MAX(update_id) is unsafe when old bot-token epochs
        # or Telegram's one-week random-ID reset share the same SQLite history.
        offset = 0
        last_update_received_at = time.monotonic()
        try:
            for worker in workers:
                worker.start()
                started_workers.append(worker)
            self._log(
                "INFO", "bot_updates", "poll_cursor_loaded", "ok",
                details={"offset": offset, "source": "telegram_unconfirmed_queue"},
            )
            self._running = True
            while not stop_event.is_set():
                try:
                    # Telegram may choose a random update_id after a week without
                    # updates. Reset the in-memory offset before polling again.
                    if time.monotonic() - last_update_received_at >= 7 * 24 * 60 * 60:
                        offset = 0
                        last_update_received_at = time.monotonic()
                        self._log(
                            "INFO", "bot_updates", "poll_cursor_reset", "ok",
                            details={"reason": "one_week_without_updates", "offset": 0},
                        )
                    updates = self.api.get_updates(offset=offset, timeout=POLL_TIMEOUT_SECONDS) or []
                    for update in updates:
                        if not self.process_update(update):
                            stop_event.wait(3)
                            break
                        update_id = update.get("update_id")
                        if update_id is not None:
                            update_id = int(update_id)
                            offset = max(offset, update_id + 1)
                            last_update_received_at = time.monotonic()
                except TelegramAPIError as exc:
                    self._log(
                        "ERROR",
                        "bot_updates",
                        "poll_failed",
                        "retrying",
                        details={
                            **self._telegram_error_details(exc),
                        },
                    )
                    stop_event.wait(3)
                except Exception as exc:
                    self._log(
                        "ERROR",
                        "bot_updates",
                        "poll_failed",
                        "retrying",
                        details={"error_type": type(exc).__name__},
                    )
                    stop_event.wait(3)
        finally:
            stop_event.set()
            shutdown_deadline = time.monotonic() + 45
            for worker in started_workers:
                remaining = max(0.0, shutdown_deadline - time.monotonic())
                if remaining > 0:
                    worker.join(timeout=remaining)
                if worker.is_alive():
                    self._log(
                        "WARNING", "worker_health", "worker_stop_timeout", "warning",
                        details={"worker": worker.name},
                    )
            self._running = False
            self._log("INFO", "worker_health", "bot_stopped", "ok")


_STOP_EVENT = __import__("threading").Event()


def _handle_signal(_signum, _frame):
    _STOP_EVENT.set()


def main():
    logging.basicConfig(
        level=os.environ.get("USER_BOT_LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    config = BotConfig.from_env()
    db = UserBotDatabase(config.database_path)
    proxy = TelegramProxyPoolManager(config.telegram_proxy)
    api = None
    delivery_api = None
    report_api = None
    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)
    try:
        proxy.start()
        api = TelegramBotAPI(config.token, proxy_pool=proxy)
        delivery_api = TelegramBotAPI(config.token, proxy_pool=proxy)
        report_api = TelegramBotAPI(config.token, proxy_pool=proxy)
        UserBot(
            config, db, api, delivery_api=delivery_api, report_api=report_api
        ).run(_STOP_EVENT)
    finally:
        if api is not None:
            api.close()
        if delivery_api is not None:
            delivery_api.close()
        if report_api is not None:
            report_api.close()
        proxy.close()


if __name__ == "__main__":
    main()
