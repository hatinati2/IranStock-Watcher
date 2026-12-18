"""Independent long-polling bot with membership gate and per-user symbol lists.

Market collection and user delivery are implemented in later stages. This
process never opens or changes the manager's existing watcher database.
"""
from __future__ import annotations

import logging
import os
import signal
import time
from dataclasses import dataclass
from urllib.parse import urlparse

from user_bot.database import UserBotDatabase
from user_bot.telegram_api import TelegramAPIError, TelegramBotAPI
from user_bot.tsetmc import search_symbols as search_tsetmc_symbols

LOGGER = logging.getLogger("iranstock_user_bot")
MEMBERSHIP_CACHE_SECONDS = 300
POLL_TIMEOUT_SECONDS = 25


@dataclass(frozen=True)
class BotConfig:
    token: str
    required_channel: str
    join_url: str
    database_path: str
    membership_cache_seconds: int = MEMBERSHIP_CACHE_SECONDS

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
        return cls(token, channel, join_url, database_path)


class UserBot:
    def __init__(
        self,
        config: BotConfig,
        database: UserBotDatabase,
        api: TelegramBotAPI,
        *,
        symbol_search=None,
    ):
        self.config = config
        self.db = database
        self.api = api
        self.symbol_search = symbol_search or search_tsetmc_symbols
        self._running = False

    def _log(self, level, component, event, result, *, user_id=None, correlation_id="", details=None):
        self.db.log(
            level=level,
            component=component,
            event=event,
            result=result,
            user_id=user_id,
            correlation_id=correlation_id,
            details=details or {},
        )
        getattr(LOGGER, level.lower(), LOGGER.info)(
            "%s %s result=%s user=%s correlation=%s",
            component,
            event,
            result,
            self.db.mask_user_id(user_id),
            correlation_id,
        )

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
        self.api.send_message(
            chat_id,
            "برای استفاده از ربات، ابتدا در کانال اطلاع‌رسانی عضو شو و سپس دکمه «بررسی عضویت» را بزن.",
            self._membership_keyboard(),
        )

    def check_membership(self, user_id: int, chat_id: int, correlation_id: str = "") -> bool:
        try:
            member = self.api.get_chat_member(self.config.required_channel, user_id)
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
                details={"status": status},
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
                "denied",
                user_id=user_id,
                correlation_id=correlation_id,
                details={"telegram_error_code": error_code, "error_type": type(exc).__name__},
            )
            return False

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
            self._log(
                "ERROR",
                "bot_updates",
                "update_processing_failed",
                "retrying",
                correlation_id=correlation_id,
                details={"error_type": type(exc).__name__},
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

    def _send_main_menu(self, chat_id: int):
        self.api.send_message(
            chat_id,
            "عضویت شما تأیید شده است. از منوی زیر نمادهای موردعلاقه‌ات را مدیریت کن.",
            {
                "inline_keyboard": [
                    [{"text": "🔎 جست‌وجو و افزودن نماد", "callback_data": "symbols:search"}],
                    [{"text": "📋 نمادهای من", "callback_data": "symbols:list"}],
                ]
            },
        )

    def _send_symbol_list(self, user_id: int, chat_id: int):
        symbols = self.db.get_user_symbols(user_id)
        if not symbols:
            self.api.send_message(chat_id, "هنوز نمادی انتخاب نکرده‌ای.")
            self._send_main_menu(chat_id)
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
        keyboard.append([{"text": "بازگشت به منو", "callback_data": "menu:main"}])
        self.api.send_message(chat_id, text[:3900], {"inline_keyboard": keyboard})

    def _begin_symbol_search(self, user_id: int, chat_id: int):
        self.db.set_user_state(user_id, "pending_action", "search_symbol")
        self.api.send_message(
            chat_id,
            "نام یا نماد شرکت را برای جست‌وجو بفرست. (حداقل ۲ و حداکثر ۴۰ نویسه)",
        )
        self._log("INFO", "symbol_search", "search_prompt_shown", "ok", user_id=user_id)

    def _search_and_send_results(self, user_id: int, chat_id: int, query: str, correlation_id: str):
        query = " ".join(query.split()).strip()
        self.db.clear_user_state(user_id, "pending_action")
        if not 2 <= len(query) <= 40:
            self._log(
                "WARNING", "symbol_search", "search_query_rejected", "invalid_length",
                user_id=user_id, correlation_id=correlation_id,
                details={"query_length": len(query)},
            )
            self.api.send_message(chat_id, "عبارت جست‌وجو باید بین ۲ تا ۴۰ نویسه باشد. دوباره تلاش کن.")
            self._begin_symbol_search(user_id, chat_id)
            return
        try:
            results = self.symbol_search(query)
        except Exception as exc:
            self._log(
                "ERROR", "symbol_search", "symbol_search_failed", "error",
                user_id=user_id, correlation_id=correlation_id,
                details={"error_type": type(exc).__name__},
            )
            self.api.send_message(chat_id, "جست‌وجوی نماد در حال حاضر با خطا روبه‌رو شد. کمی بعد دوباره تلاش کن.")
            self._send_main_menu(chat_id)
            return

        self._log(
            "INFO", "symbol_search", "symbol_search_completed",
            "results_found" if results else "no_results",
            user_id=user_id, correlation_id=correlation_id,
            details={"query_length": len(query), "result_count": len(results)},
        )
        if not results:
            self.api.send_message(chat_id, "نمادی مطابق جست‌وجو پیدا نشد.")
            self._send_main_menu(chat_id)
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
        keyboard.append([{"text": "بازگشت به منو", "callback_data": "menu:main"}])
        self.api.send_message(
            chat_id,
            "نتیجه جست‌وجو را انتخاب کن تا به فهرست شخصی تو اضافه شود:",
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

        if text.startswith("/start"):
            self.db.clear_user_state(user_id, "pending_action")
            self._log("INFO", "bot_updates", "start_received", "accepted", user_id=user_id, correlation_id=correlation_id)
            if self._has_access(user_id):
                self._send_main_menu(chat_id)
            else:
                self._send_membership_prompt(chat_id)
            return

        if not self._has_access(user_id):
            self._send_membership_prompt(chat_id)
            return

        if text in {"/menu", "/symbols"}:
            self.db.clear_user_state(user_id, "pending_action")
            self._send_main_menu(chat_id)
            return
        if text == "/search":
            self._begin_symbol_search(user_id, chat_id)
            return
        if self.db.get_user_state(user_id, "pending_action") == "search_symbol" and text:
            self._search_and_send_results(user_id, chat_id, text, correlation_id)
            return

        self.api.send_message(chat_id, "از منوی ربات استفاده کن یا دستور /menu را بفرست.")

    def _handle_callback(self, callback: dict, correlation_id: str):
        callback_id = str(callback.get("id") or "")
        sender = callback.get("from") or {}
        user_id = sender.get("id")
        message = callback.get("message") or {}
        chat = message.get("chat") or {}
        chat_id = chat.get("id")
        data = str(callback.get("data") or "")
        if callback_id:
            try:
                self.api.answer_callback_query(callback_id)
            except Exception as exc:
                self._log(
                    "WARNING", "bot_updates", "callback_answer_failed", "ignored",
                    user_id=user_id, correlation_id=correlation_id,
                    details={
                        "telegram_error_code": exc.error_code if isinstance(exc, TelegramAPIError) else None,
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

        if data == "menu:main":
            self.db.clear_user_state(user_id, "pending_action")
            self._send_main_menu(chat_id)
            return
        if data == "symbols:search":
            self._begin_symbol_search(user_id, chat_id)
            return
        if data == "symbols:list":
            self._send_symbol_list(user_id, chat_id)
            return

        if data.startswith("symbol:add:"):
            ins_code = data[len("symbol:add:"):]
            candidate = self.db.get_symbol_candidate(
                user_id=user_id, ins_code=ins_code, now=time.time()
            )
            if not candidate:
                self.api.send_message(chat_id, "نتیجه جست‌وجو منقضی شده است؛ دوباره نماد را جست‌وجو کن.")
                self._send_main_menu(chat_id)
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
            self.api.send_message(
                chat_id,
                f"نماد {candidate['symbol']} " + ("به فهرست شخصی تو اضافه شد." if added else "از قبل در فهرست تو وجود دارد."),
            )
            self._send_main_menu(chat_id)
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
            self.api.send_message(chat_id, "نماد از فهرست تو حذف شد." if removed else "این نماد در فهرست تو نبود.")
            self._send_symbol_list(user_id, chat_id)
            return

    def run(self, stop_event=None):
        stop_event = stop_event or _STOP_EVENT
        self.db.initialize()
        try:
            self.api.get_me()
        except Exception as exc:
            self._log(
                "CRITICAL", "worker_health", "bot_startup_failed", "error",
                details={
                    "telegram_error_code": exc.error_code if isinstance(exc, TelegramAPIError) else None,
                    "error_type": type(exc).__name__,
                },
            )
            raise
        self._log("INFO", "worker_health", "bot_started", "ok")
        offset = self.db.next_update_offset()
        self._running = True
        try:
            while not stop_event.is_set():
                try:
                    updates = self.api.get_updates(offset=offset, timeout=POLL_TIMEOUT_SECONDS) or []
                    for update in updates:
                        if not self.process_update(update):
                            stop_event.wait(3)
                            break
                        offset = max(offset, int(update.get("update_id", 0)) + 1)
                except TelegramAPIError as exc:
                    self._log(
                        "ERROR",
                        "bot_updates",
                        "poll_failed",
                        "retrying",
                        details={"telegram_error_code": exc.error_code},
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
    api = TelegramBotAPI(config.token)
    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)
    UserBot(config, db, api).run(_STOP_EVENT)


if __name__ == "__main__":
    main()
