import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

from user_bot.configuration import (
    decode_telegram_proxy_b64,
    read_user_bot_configuration,
    save_user_bot_configuration,
    UserBotConfigurationError,
)
from user_bot.proxy import (
    TelegramProxyError,
    TelegramProxyManager,
    TelegramProxyPoolManager,
    parse_telegram_proxy,
    parse_telegram_proxy_pool,
)
from user_bot.telegram_api import TelegramBotAPI


class FakeResponse:
    status_code = 200

    def json(self):
        return {"ok": True, "result": {"id": 123, "is_bot": True}}


class FakeSession:
    def __init__(self):
        self.calls = []
        self.trust_env = True
        self.closed = False

    def post(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return FakeResponse()

    def close(self):
        self.closed = True


class UserBotProxyTests(unittest.TestCase):
    def test_bot_api_uses_explicit_proxy_for_every_method(self):
        session = FakeSession()
        proxy_url = "socks5h://127.0.0.1:1080"
        api = TelegramBotAPI("123456:TEST_TOKEN", session=session, proxy_url=proxy_url)

        api.get_me()
        api.get_chat_member("@channel", 123)
        api.get_updates(offset=0)

        self.assertFalse(session.trust_env)
        self.assertEqual(len(session.calls), 3)
        for _url, kwargs in session.calls:
            self.assertEqual(
                kwargs["proxies"],
                {"http": proxy_url, "https": proxy_url},
            )
        api.close()
        self.assertTrue(session.closed)

    def test_interactive_telegram_calls_have_short_timeout_and_polling_keeps_long_timeout(self):
        session = FakeSession()
        api = TelegramBotAPI("123456:TEST_TOKEN", session=session)

        api.answer_callback_query("callback-1", text="در حال بررسی...")
        api.get_chat_member("@channel", 123)
        api.send_message(123, "test")
        api.get_updates(offset=0)

        self.assertEqual(
            [call[1]["timeout"] for call in session.calls],
            [(3, 6), (3, 6), (3, 6), (10, 35)],
        )

    def test_interactive_calls_log_duration_without_exposing_request_data(self):
        session = FakeSession()
        api = TelegramBotAPI("123456:TEST_TOKEN", session=session)

        with self.assertLogs("iranstock_user_bot.telegram_api", level="INFO") as captured:
            api.send_message(123, "private user text")

        self.assertIn("telegram_api_call_completed", captured.output[0])
        self.assertIn("method=sendMessage", captured.output[0])
        self.assertIn("duration_ms=", captured.output[0])
        self.assertNotIn("private user text", captured.output[0])
        self.assertNotIn("TEST_TOKEN", captured.output[0])

    def test_long_poll_logs_duration_and_update_count(self):
        class PollResponse:
            def json(self):
                return {"ok": True, "result": [{"update_id": 1}, {"update_id": 2}]}

        class PollSession(FakeSession):
            def post(self, url, **kwargs):
                self.calls.append((url, kwargs))
                return PollResponse()

        session = PollSession()
        api = TelegramBotAPI("123456:TEST_TOKEN", session=session)

        with self.assertLogs("iranstock_user_bot.telegram_api", level="INFO") as captured:
            updates = api.get_updates(offset=0)

        self.assertEqual(len(updates), 2)
        self.assertIn("telegram_api_poll_completed", captured.output[0])
        self.assertIn("method=getUpdates", captured.output[0])
        self.assertIn("offset=0", captured.output[0])
        self.assertIn("update_count=2", captured.output[0])
        self.assertIn("first_update_id=1", captured.output[0])
        self.assertIn("last_update_id=2", captured.output[0])
        self.assertIn("duration_ms=", captured.output[0])
        self.assertNotIn("TEST_TOKEN", captured.output[0])

    def test_proxy_parser_supports_common_shared_proxy_types(self):
        direct = parse_telegram_proxy("")
        self.assertEqual(direct["kind"], "direct")

        socks = parse_telegram_proxy("socks5h://127.0.0.1:1080")
        self.assertEqual(socks["kind"], "http")
        self.assertEqual(socks["url"], "socks5h://127.0.0.1:1080")

        vless = parse_telegram_proxy(
            "vless://11111111-1111-4111-8111-111111111111@example.com:443"
            "?security=tls&sni=example.com&type=ws&path=%2Fedge"
        )
        self.assertEqual(vless["kind"], "singbox")
        self.assertEqual(vless["outbound"]["type"], "vless")

        xhttp = parse_telegram_proxy(
            "vless://11111111-1111-4111-8111-111111111111@example.com:443"
            "?security=tls&sni=example.com&type=xhttp"
        )
        self.assertEqual(xhttp["kind"], "xray")

    def test_proxy_pool_parser_preserves_priority_and_accepts_direct_fallback(self):
        raw = (
            "socks5h://127.0.0.1:1080\\n"
            "# fallback\\n"
            "vless://11111111-1111-4111-8111-111111111111@example.com:443?security=tls\\n"
            "direct"
        )
        entries = parse_telegram_proxy_pool(raw)
        self.assertEqual(len(entries), 3)
        self.assertEqual(entries[0], "socks5h://127.0.0.1:1080")
        self.assertEqual(entries[2], "direct")
        self.assertEqual(parse_telegram_proxy_pool(""), [""])

    def test_proxy_pool_parser_rejects_duplicates_too_many_and_mixed_mtproto(self):
        with self.assertRaisesRegex(ValueError, "تکراری"):
            parse_telegram_proxy_pool(
                "socks5h://127.0.0.1:1080\\nsocks5h://127.0.0.1:1080"
            )
        with self.assertRaisesRegex(ValueError, "حداکثر"):
            parse_telegram_proxy_pool(
                "\\n".join(f"http://proxy{i}.example:8080" for i in range(9))
            )
        mtproto = "https://t.me/proxy?server=proxy.example.com&port=443&secret=abcdef"
        with self.assertRaisesRegex(ValueError, "MTProxy"):
            parse_telegram_proxy_pool(mtproto + "\\nsocks5h://127.0.0.1:1080")

    def test_proxy_pool_retries_safe_api_calls_on_next_route(self):
        class SequenceSession(FakeSession):
            def __init__(self):
                super().__init__()
                self.attempt = 0

            def post(self, url, **kwargs):
                self.calls.append((url, kwargs))
                self.attempt += 1
                if self.attempt == 1:
                    import requests
                    raise requests.ConnectionError("route unavailable")
                return FakeResponse()

        session = SequenceSession()
        pool = TelegramProxyPoolManager(
            "socks5h://first.example:1080\\nhttp://second.example:8080"
        )
        with patch(
            "user_bot.proxy.TelegramProxyManager.start",
            side_effect=["socks5h://127.0.0.1:12001", "socks5h://127.0.0.1:12002"],
        ):
            pool.start()
            api = TelegramBotAPI("123456:TEST_TOKEN", session=session, proxy_pool=pool)
            api.get_me()
            self.assertEqual(len(session.calls), 2)
            self.assertEqual(
                session.calls[0][1]["proxies"]["https"],
                "socks5h://127.0.0.1:12001",
            )
            self.assertEqual(
                session.calls[1][1]["proxies"]["https"],
                "socks5h://127.0.0.1:12002",
            )
            self.assertEqual(pool.status()[0]["failures"], 1)
            self.assertTrue(pool.status()[1]["active"])
            api.close()
            pool.close()

    def test_proxy_pool_rotates_after_send_failure_without_replaying_message(self):
        class FailedSendSession(FakeSession):
            def post(self, url, **kwargs):
                self.calls.append((url, kwargs))
                import requests
                raise requests.ConnectionError("response state unknown")

        session = FailedSendSession()
        pool = TelegramProxyPoolManager(
            "socks5h://first.example:1080\\nhttp://second.example:8080"
        )
        with patch(
            "user_bot.proxy.TelegramProxyManager.start",
            side_effect=["socks5h://127.0.0.1:12001", "socks5h://127.0.0.1:12002"],
        ):
            pool.start()
            api = TelegramBotAPI("123456:TEST_TOKEN", session=session, proxy_pool=pool)
            with self.assertRaises(Exception):
                api.send_message(123, "do not duplicate")
            self.assertEqual(len(session.calls), 1)
            self.assertEqual(
                session.calls[0][1]["proxies"]["https"],
                "socks5h://127.0.0.1:12001",
            )
            self.assertEqual(pool.current()[0], 1)
            api.close()
            pool.close()

    def test_multiline_proxy_snapshot_is_private_and_round_trips(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "user-bot.env"
            shared = (
                "socks5h://user:pass@example.com:1080\\n"
                "vless://11111111-1111-4111-8111-111111111111@example.net:443?security=tls"
            )
            save_user_bot_configuration(
                path,
                token="123456:TEST_TOKEN",
                required_channel="@required_channel",
                join_url="https://t.me/required_channel",
                tsetmc_interval="45",
                codal_interval="180",
                telegram_proxy=shared,
            )
            stored = path.read_text(encoding="utf-8")
            self.assertNotIn("socks5h://", stored)
            values = read_user_bot_configuration(path)
            self.assertEqual(values["telegram_proxy"], shared)

    def test_bot_api_rejects_mtproto_proxy_with_clear_reason(self):
        manager = TelegramProxyManager(
            "https://t.me/proxy?server=proxy.example.com&port=443&secret=abcdef"
        )
        with self.assertRaisesRegex(TelegramProxyError, "MTProxy"):
            manager.start()

    def test_shared_proxy_snapshot_is_private_and_round_trips(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "user-bot.env"
            shared = "vless://11111111-1111-4111-8111-111111111111@example.com:443?security=tls&type=ws"
            save_user_bot_configuration(
                path,
                token="123456:TEST_TOKEN",
                required_channel="@required_channel",
                join_url="https://t.me/required_channel",
                tsetmc_interval="45",
                codal_interval="180",
                telegram_proxy=shared,
            )
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            text = path.read_text(encoding="utf-8")
            self.assertNotIn(shared, text)
            self.assertIn("USER_BOT_TELEGRAM_PROXY_B64=", text)
            values = read_user_bot_configuration(path)
            self.assertEqual(values["telegram_proxy"], shared)

    def test_bad_shared_proxy_snapshot_fails_closed(self):
        with self.assertRaises(UserBotConfigurationError):
            decode_telegram_proxy_b64("not-valid-base64-%%%")

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "user-bot.env"
            path.write_text(
                "USER_BOT_TELEGRAM_PROXY_B64=not-valid-base64-%%%\n",
                encoding="utf-8",
            )
            with self.assertRaises(UserBotConfigurationError):
                read_user_bot_configuration(path)


if __name__ == "__main__":
    unittest.main()
