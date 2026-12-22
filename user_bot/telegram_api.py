"""Small Telegram Bot API client; never logs the bot token or request URL."""
from __future__ import annotations

import io
import logging
import time

import requests

LOGGER = logging.getLogger("iranstock_user_bot.telegram_api")


class TelegramAPIError(RuntimeError):
    def __init__(
        self,
        error_code: int | None,
        description: str,
        *,
        retry_after: int | None = None,
        method: str | None = None,
    ):
        super().__init__(description)
        self.error_code = error_code
        self.description = description
        self.retry_after = retry_after
        self.method = method


class TelegramBotAPI:
    def __init__(
        self,
        token: str,
        *,
        session=None,
        timeout: tuple[float, float] = (3, 6),
        poll_timeout: tuple[float, float] = (10, 35),
        proxy_url: str | None = None,
        proxy_pool=None,
    ):
        token = (token or "").strip()
        if not token or ":" not in token:
            raise ValueError("A valid Telegram bot token is required.")
        self._token = token
        self._session = session or requests.Session()
        # Do not silently inherit ambient proxy variables from another service.
        self._session.trust_env = False
        self._proxies = {"http": proxy_url, "https": proxy_url} if proxy_url else None
        self._proxy_pool = proxy_pool
        # Interactive calls (sendMessage, getChatMember, callback ACK, ...)
        # must fail quickly instead of blocking the single update worker.
        # Long polling keeps a separate read timeout for Telegram's 25s wait.
        self._timeout = timeout
        self._poll_timeout = poll_timeout

    def _post(self, url: str, *, retry_safe: bool, **request_options):
        if self._proxy_pool is not None:
            return self._proxy_pool.request(
                self._session, url, retry_safe=retry_safe, **request_options
            )
        if self._proxies is not None:
            request_options["proxies"] = self._proxies
        return self._session.post(url, **request_options)

    def call(self, method: str, payload: dict | None = None):
        started_at = time.monotonic()
        request_options = {
            "json": payload or {},
            "timeout": self._poll_timeout if method == "getUpdates" else self._timeout,
        }
        if self._proxies:
            request_options["proxies"] = self._proxies
        try:
            response = self._post(
                f"https://api.telegram.org/bot{self._token}/{method}",
                retry_safe=method in {
                    "getUpdates", "getMe", "getChatMember",
                    "setMyCommands", "setChatMenuButton",
                    "answerCallbackQuery",
                },
                **request_options,
            )
            try:
                body = response.json()
            except ValueError as exc:
                raise TelegramAPIError(
                    response.status_code,
                    "Telegram returned a non-JSON response.",
                    method=method,
                ) from exc
            if not isinstance(body, dict) or not body.get("ok"):
                error_code = body.get("error_code") if isinstance(body, dict) else response.status_code
                description = body.get("description", "Telegram API request failed.") if isinstance(body, dict) else "Telegram API request failed."
                parameters = body.get("parameters") if isinstance(body, dict) else {}
                retry_after = (parameters or {}).get("retry_after")
                try:
                    retry_after = int(retry_after) if retry_after is not None else None
                except (TypeError, ValueError):
                    retry_after = None
                raise TelegramAPIError(
                    error_code,
                    str(description)[:300],
                    retry_after=retry_after,
                    method=method,
                )
            result = body.get("result")
        except Exception as exc:
            # Include long-poll failures: repeated reconnects can delay callback
            # handling even when ordinary Bot API calls are fast.
            event_name = "telegram_api_poll_failed" if method == "getUpdates" else "telegram_api_call_failed"
            LOGGER.warning(
                "%s method=%s error_type=%s duration_ms=%s",
                event_name,
                method,
                type(exc).__name__,
                round((time.monotonic() - started_at) * 1000),
            )
            raise
        duration_ms = round((time.monotonic() - started_at) * 1000)
        if method == "getUpdates":
            update_count = len(result) if isinstance(result, list) else -1
            update_ids = [
                item.get("update_id")
                for item in (result if isinstance(result, list) else [])
                if isinstance(item, dict) and isinstance(item.get("update_id"), int)
            ]
            request_offset = (payload or {}).get("offset")
            first_update_id = min(update_ids) if update_ids else None
            last_update_id = max(update_ids) if update_ids else None
            # IDs and offset are safe diagnostics; never log update contents or user data.
            LOGGER.info(
                "telegram_api_poll_completed method=getUpdates duration_ms=%s "
                "offset=%s update_count=%s first_update_id=%s last_update_id=%s",
                duration_ms,
                request_offset,
                update_count,
                first_update_id,
                last_update_id,
            )
        else:
            LOGGER.info(
                "telegram_api_call_completed method=%s duration_ms=%s",
                method,
                duration_ms,
            )
        return result

    def close(self):
        close = getattr(self._session, "close", None)
        if callable(close):
            close()

    def get_me(self):
        return self.call("getMe")

    def set_my_commands(self, commands: list[dict]):
        return self.call("setMyCommands", {"commands": commands})

    def set_chat_menu_button(self, menu_button: dict):
        return self.call("setChatMenuButton", {"menu_button": menu_button})

    def get_updates(self, *, offset: int, timeout: int = 25):
        return self.call(
            "getUpdates",
            {
                "offset": int(offset),
                "timeout": int(timeout),
                "allowed_updates": ["message", "callback_query"],
            },
        )

    def send_message(self, chat_id: int, text: str, reply_markup: dict | None = None):
        payload = {"chat_id": int(chat_id), "text": text}
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        return self.call("sendMessage", payload)

    def edit_message_text(
        self, chat_id: int, message_id: int, text: str,
        reply_markup: dict | None = None,
    ):
        payload = {
            "chat_id": int(chat_id),
            "message_id": int(message_id),
            "text": str(text),
        }
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        return self.call("editMessageText", payload)

    def edit_message_reply_markup(
        self, chat_id: int, message_id: int,
        reply_markup: dict | None = None,
    ):
        payload = {
            "chat_id": int(chat_id),
            "message_id": int(message_id),
        }
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        return self.call("editMessageReplyMarkup", payload)

    def send_document(
        self,
        chat_id: int | str,
        filename: str,
        content: bytes,
        *,
        caption: str = "",
        timeout: tuple[float, float] = (10, 300),
    ):
        """Upload a document through the configured Bot API proxy."""
        if not isinstance(content, bytes):
            raise TypeError("Document content must be bytes.")
        started_at = time.monotonic()
        document_stream = io.BytesIO(content)
        request_options = {
            "data": {"chat_id": str(chat_id), "caption": str(caption)[:1024]},
            "files": {
                "document": (
                    str(filename),
                    document_stream,
                    "application/zip",
                )
            },
            "timeout": timeout,
        }
        try:
            response = self._post(
                f"https://api.telegram.org/bot{self._token}/sendDocument",
                retry_safe=False,
                **request_options,
            )
            try:
                body = response.json()
            except ValueError as exc:
                raise TelegramAPIError(
                    response.status_code,
                    "Telegram returned a non-JSON response.",
                    method="sendDocument",
                ) from exc
            if not isinstance(body, dict) or not body.get("ok"):
                error_code = body.get("error_code") if isinstance(body, dict) else response.status_code
                description = (
                    body.get("description", "Telegram API request failed.")
                    if isinstance(body, dict)
                    else "Telegram API request failed."
                )
                parameters = body.get("parameters") if isinstance(body, dict) else {}
                retry_after = (parameters or {}).get("retry_after")
                try:
                    retry_after = int(retry_after) if retry_after is not None else None
                except (TypeError, ValueError):
                    retry_after = None
                raise TelegramAPIError(
                    error_code,
                    str(description)[:300],
                    retry_after=retry_after,
                    method="sendDocument",
                )
            return body.get("result")
        except Exception as exc:
            LOGGER.warning(
                "telegram_api_call_failed method=sendDocument error_type=%s duration_ms=%s",
                type(exc).__name__,
                round((time.monotonic() - started_at) * 1000),
            )
            raise
        finally:
            document_stream.close()

    def get_chat_member(self, chat_id: str, user_id: int):
        return self.call(
            "getChatMember",
            {"chat_id": str(chat_id), "user_id": int(user_id)},
        )

    def answer_callback_query(self, callback_query_id: str, text: str = ""):
        payload = {"callback_query_id": str(callback_query_id)}
        if text:
            payload["text"] = text[:180]
        return self.call("answerCallbackQuery", payload)
