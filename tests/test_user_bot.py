import tempfile
import unittest
import time
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from user_bot.bot import BotConfig, UserBot
from user_bot.database import UserBotDatabase
from user_bot.telegram_api import TelegramAPIError, TelegramBotAPI
from user_bot.market_data import (
    CodalRateLimitError,
    UserMarketCollector,
    parse_tsetmc_date,
    tsetmc_published_epoch,
    codal_date,
    codal_published_epoch,
    codal_datetime_text,
    jalali_datetime_text,
    TSETMCRequestGate,
    TSETMCStateRoutingAdapter,
)
from user_bot.api_providers import (
    BRsAPI_OBSERVER_URL,
    CODAL_PROVIDER_IDS,
    save_api_provider_settings,
)

TEHRAN_TZ = timezone(timedelta(hours=3, minutes=30))


def future_market_time(seconds=90):
    return datetime.now(TEHRAN_TZ) + timedelta(seconds=seconds)


def jalali_market_time(value):
    import jdatetime
    day = jdatetime.date.fromgregorian(date=value.date()).strftime("%Y/%m/%d")
    return day + " " + value.strftime("%H:%M:%S")


class FakeTelegramAPI:
    def __init__(self, member=None, member_error=None):
        self.member = member or {"status": "member"}
        self.member_error = member_error
        self.messages = []
        self.edits = []
        self.markup_edits = []
        self.callbacks = []
        self.member_calls = []
        self.send_error = None
        self.menu_commands = None
        self.menu_button = None

    def get_me(self):
        return {"id": 123, "is_bot": True}

    def set_my_commands(self, commands):
        self.menu_commands = commands
        return True

    def set_chat_menu_button(self, menu_button):
        self.menu_button = menu_button
        return True

    def get_chat_member(self, channel_id, user_id):
        self.member_calls.append((channel_id, user_id))
        if self.member_error:
            raise self.member_error
        return self.member

    def send_message(self, chat_id, text, reply_markup=None):
        if self.send_error:
            raise self.send_error
        self.messages.append((chat_id, text, reply_markup))
        return {"message_id": len(self.messages)}

    def edit_message_text(self, chat_id, message_id, text, reply_markup=None):
        self.edits.append((chat_id, int(message_id), text, reply_markup))
        return {"message_id": int(message_id)}

    def edit_message_reply_markup(self, chat_id, message_id, reply_markup=None):
        self.markup_edits.append((chat_id, int(message_id), reply_markup))
        return {"message_id": int(message_id)}

    def answer_callback_query(self, callback_query_id, text=""):
        self.callbacks.append((callback_query_id, text))
        return True

    def get_updates(self, *, offset, timeout=25):
        return []


class FakeResponse:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code
        self.headers = {}
        import json
        self.content = json.dumps(payload).encode("utf-8")

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class FakeTelegramSession:
    def __init__(self, payload):
        self.payload = payload
        self.trust_env = True
        self.calls = []

    def post(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return FakeResponse(self.payload, status_code=400)


class FakeMarketSession:
    def __init__(self):
        self.tsetmc_messages = []
        self.tsetmc_flow_messages = None
        self.tsetmc_state_changes = []
        self.codal_reports = []
        self.prepared_by_ins_code = {}
        self.prepared_global_reports = []
        self.prepared_fail_ins_codes = set()
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if "/MarketData/GetInstrumentStateTop/" in url:
            return FakeResponse({"instrumentState": list(self.tsetmc_state_changes)})
        if "/Msg/GetMsgByFlow/" in url:
            rows = self.tsetmc_messages if self.tsetmc_flow_messages is None else self.tsetmc_flow_messages
            return FakeResponse({"msg": list(rows)})
        if "/Msg/GetMsgByInsCode/" in url:
            return FakeResponse({"msg": list(self.tsetmc_messages)})
        if "GetPreparedDataByInsCode/" in url:
            ins_code = url.rstrip("/").split("/")[-1]
            if ins_code in self.prepared_fail_ins_codes:
                return FakeResponse({"error": "unavailable"}, status_code=503)
            return FakeResponse({
                "preparedData": list(self.prepared_by_ins_code.get(ins_code, []))
            })
        if "GetPreparedData/" in url:
            return FakeResponse({"preparedData": list(self.prepared_global_reports)})
        if "search.codal.ir" in url:
            params = kwargs.get("params", {})
            page = int(params.get("PageNumber", 1))
            start = (page - 1) * 20
            reports = self.codal_reports[start:start + 20]
            return FakeResponse({"Letters": list(reports), "Total": str(len(self.codal_reports))})
        raise AssertionError(f"Unexpected market-data URL: {url}")


class UserBotIsolationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="iranstock-userbot-test-")
        self.root = Path(self.temp.name)
        self.manager_db_path = self.root / "iranstock.db"
        self.user_db_path = self.root / "user-bot.sqlite3"

        # Simulate the existing manager database and its private watchlist.
        import sqlite3
        with sqlite3.connect(self.manager_db_path) as con:
            con.execute(
                "CREATE TABLE watchlist (ins_code TEXT PRIMARY KEY, symbol TEXT NOT NULL)"
            )
            con.execute(
                "INSERT INTO watchlist(ins_code,symbol) VALUES('manager-1','مدیر-نماد')"
            )

        self.db = UserBotDatabase(self.user_db_path)
        self.db.initialize()
        self.api = FakeTelegramAPI()
        self.config = BotConfig(
            token="123456:TEST_TOKEN",
            required_channel="@required_channel",
            join_url="https://t.me/required_channel",
            database_path=str(self.user_db_path),
        )
        self.bot = UserBot(self.config, self.db, self.api)

    def tearDown(self):
        self.temp.cleanup()

    def test_manual_broadcast_targets_unverified_users_and_dispatches_durably(self):
        # A user without any membership check and one explicitly not a member
        # are both shown as unverified. Confirmed and administratively blocked
        # users must never be included.
        self.db.upsert_user(user_id=81101, chat_id=81101, first_name="بدون بررسی")
        self.db.upsert_user(user_id=81102, chat_id=81102, first_name="تأییدنشده")
        self.db.record_membership(
            user_id=81102,
            channel_id="@required_channel",
            member_status="left",
            is_member=False,
            valid_until=0,
        )
        self.db.upsert_user(user_id=81103, chat_id=81103, first_name="عضو")
        self.db.record_membership(
            user_id=81103,
            channel_id="@required_channel",
            member_status="member",
            is_member=True,
            valid_until=time.time() + 300,
        )
        self.db.upsert_user(user_id=81104, chat_id=81104, first_name="مسدود")
        self.db.set_access_state(81104, "blocked")

        self.assertEqual(self.db.count_unverified_users(), 2)
        broadcast_id, target_count = self.db.create_manual_unverified_broadcast(
            "سلام؛ عضویت کانال را بررسی و سپس ادامه بده."
        )
        self.assertIsNotNone(broadcast_id)
        self.assertEqual(target_count, 2)
        pending = self.db.get_pending_manual_broadcast_deliveries(limit=10)
        self.assertEqual(
            {item["telegram_user_id"] for item in pending},
            {81101, 81102},
        )
        with self.assertRaisesRegex(ValueError, "یک ارسال دستی هنوز"):
            self.db.create_manual_unverified_broadcast("ارسال تکراری")

        with patch("user_bot.bot.time.sleep"):
            summary = self.bot.dispatch_manual_broadcasts(limit=10)
        self.assertEqual(summary, {"checked": 2, "sent": 2, "retrying": 0, "failed": 0})
        self.assertEqual(
            {chat_id for chat_id, text, markup in self.api.messages},
            {81101, 81102},
        )
        self.assertTrue(
            all(text == "سلام؛ عضویت کانال را بررسی و سپس ادامه بده."
                for chat_id, text, markup in self.api.messages)
        )
        overview = self.db.get_manual_broadcast_overview()
        self.assertEqual(overview["unverified_count"], 2)
        self.assertFalse(overview["active"])
        self.assertEqual(overview["broadcasts"][0]["id"], broadcast_id)
        self.assertEqual(overview["broadcasts"][0]["status"], "completed")
        self.assertEqual(overview["broadcasts"][0]["sent_count"], 2)
        self.assertEqual(overview["broadcasts"][0]["failed_count"], 0)
        self.assertEqual(overview["broadcasts"][0]["pending_count"], 0)

    def test_manual_broadcast_marks_blocked_user_and_suppresses_future_campaigns(self):
        self.db.upsert_user(user_id=81201, chat_id=81201)
        broadcast_id, target_count = self.db.create_manual_unverified_broadcast(
            "پیام آزمایشی"
        )
        self.assertEqual(target_count, 1)
        self.api.send_error = TelegramAPIError(
            403, "Forbidden: bot was blocked by the user", method="sendMessage"
        )

        summary = self.bot.dispatch_manual_broadcasts(limit=10)
        self.assertEqual(summary["failed"], 1)
        self.assertTrue(self.db.is_user_blocked(81201))
        self.assertEqual(self.db.get_pending_manual_broadcast_deliveries(limit=10), [])
        overview = self.db.get_manual_broadcast_overview()
        self.assertFalse(overview["active"])
        self.assertEqual(overview["broadcasts"][0]["id"], broadcast_id)
        self.assertEqual(overview["broadcasts"][0]["status"], "completed_with_errors")
        self.assertEqual(overview["broadcasts"][0]["failed_count"], 1)

    def test_blocked_user_is_suppressed_until_start_then_delivery_resumes(self):
        user_id = 81211
        self.db.upsert_user(user_id=user_id, chat_id=user_id, username="blocked-user")
        self.db.add_symbol(
            user_id=user_id, ins_code="ins-blocked", symbol="فولاد", name="فولاد مبارکه"
        )
        self.db.record_membership(
            user_id=user_id,
            channel_id="@required_channel",
            member_status="member",
            is_member=True,
            valid_until=time.time() + 600,
        )

        inserted, queued = self.db.enqueue_market_message(
            source="codal",
            external_id="codal-before-block",
            ins_code="ins-blocked",
            symbol="فولاد",
            title="اطلاعیه پیش از بلاک",
            published_epoch=time.time() + 30,
        )
        self.assertTrue(inserted)
        self.assertEqual(queued, 1)

        self.api.send_error = TelegramAPIError(
            403, "Forbidden: bot was blocked by the user", method="sendMessage"
        )
        with self.assertLogs("iranstock_user_bot", level="WARNING") as captured:
            summary = self.bot.dispatch_pending(limit=10)

        self.assertEqual(summary["skipped"], 1)
        self.assertEqual(summary["failed"], 0)
        self.assertIn("recipient_blocked", "\\n".join(captured.output))
        self.assertTrue(self.db.is_user_blocked(user_id))
        self.assertEqual(self.db.get_pending_deliveries(limit=10), [])
        self.assertEqual(
            [item["symbol"] for item in self.db.get_user_symbols(user_id)],
            ["فولاد"],
        )
        with self.db.connect() as con:
            status = con.execute(
                "SELECT status FROM user_bot_deliveries WHERE telegram_user_id=?",
                (user_id,),
            ).fetchone()["status"]
        self.assertEqual(status, "skipped")

        # Both symbol-specific Codal and multi-symbol TSETMC notices must
        # ignore the blocked account while retaining its subscription.
        _, codal_queued = self.db.enqueue_market_message(
            source="codal",
            external_id="codal-while-blocked",
            ins_code="ins-blocked",
            symbol="فولاد",
            title="اطلاعیه هنگام بلاک",
            published_epoch=time.time() + 60,
        )
        self.assertEqual(codal_queued, 0)
        _, global_queued = self.db.enqueue_market_message_for_symbols(
            external_id="tsetmc-global-while-blocked",
            symbols=["فولاد"],
            ins_codes=["ins-blocked"],
            title="پیام ناظر هنگام بلاک",
            body="متن پیام",
            published_epoch=time.time() + 90,
        )
        self.assertEqual(global_queued, 0)

        # A fresh /start after the user unblocks the bot restores normal access.
        self.api.send_error = None
        self.assertTrue(self.bot.process_update({
            "update_id": 90001,
            "message": {
                "text": "/start",
                "chat": {"id": user_id, "type": "private"},
                "from": {"id": user_id, "username": "blocked-user", "first_name": "Test"},
            },
        }))
        self.assertFalse(self.db.is_user_blocked(user_id))
        with self.db.connect() as con:
            access_state = con.execute(
                "SELECT access_state FROM user_bot_users WHERE telegram_user_id=?",
                (user_id,),
            ).fetchone()["access_state"]
        self.assertEqual(access_state, "active")
        self.assertEqual(
            [item["symbol"] for item in self.db.get_user_symbols(user_id)],
            ["فولاد"],
        )

        _, resumed_queued = self.db.enqueue_market_message(
            source="codal",
            external_id="codal-after-start",
            ins_code="ins-blocked",
            symbol="فولاد",
            title="اطلاعیه پس از شروع مجدد",
            published_epoch=time.time() + 120,
        )
        self.assertEqual(resumed_queued, 1)
        with patch("user_bot.bot.time.sleep"):
            resumed = self.bot.dispatch_pending(limit=10)
        self.assertEqual(resumed["sent"], 1)
        self.assertEqual(self.api.messages[-1][0], user_id)

    def test_recovers_pre_upgrade_blocked_users_from_delivery_logs(self):
        user_id = 81221
        self.db.upsert_user(user_id=user_id, chat_id=user_id)
        self.db.add_symbol(
            user_id=user_id, ins_code="ins-legacy-blocked", symbol="خودرو"
        )
        inserted, queued = self.db.enqueue_market_message(
            source="codal",
            external_id="codal-legacy-blocked",
            ins_code="ins-legacy-blocked",
            symbol="خودرو",
            title="اطلاعیه پیش از ارتقا",
            published_epoch=time.time() + 30,
        )
        self.assertTrue(inserted)
        self.assertEqual(queued, 1)
        delivery = self.db.get_pending_deliveries(limit=1)[0]

        self.db.log(
            level="ERROR",
            component="telegram_delivery",
            event="delivery_failed",
            result="failed",
            correlation_id=f"delivery-{delivery['delivery_id']}",
            user_id=user_id,
            details={
                "attempt": 1,
                "error_type": "TelegramAPIError",
                "retry_delay_seconds": 0,
                "telegram_error_code": 403,
                "telegram_error_description": "Forbidden: bot was blocked by the user",
                "telegram_method": "sendMessage",
            },
        )

        recovered = self.db.recover_blocked_users_from_logs()
        self.assertEqual(recovered["users_recovered"], 1)
        self.assertTrue(self.db.is_user_blocked(user_id))
        self.assertEqual(self.db.get_pending_deliveries(limit=10), [])
        with self.db.connect() as con:
            status = con.execute(
                "SELECT status FROM user_bot_deliveries WHERE telegram_user_id=?",
                (user_id,),
            ).fetchone()["status"]
        self.assertEqual(status, "skipped")

        # Historical evidence is applied only once; later starts do not
        # repeatedly report the same blocked account as newly recovered.
        self.assertEqual(
            self.db.recover_blocked_users_from_logs()["users_recovered"], 0
        )

    def test_start_does_not_clear_administrative_access_block(self):
        user_id = 81231
        self.db.upsert_user(user_id=user_id, chat_id=user_id)
        self.db.add_symbol(
            user_id=user_id, ins_code="ins-admin-block", symbol="فملی"
        )
        self.db.record_membership(
            user_id=user_id,
            channel_id="@required_channel",
            member_status="member",
            is_member=True,
            valid_until=time.time() + 600,
        )
        self.db.set_access_state(user_id, "blocked")

        self.assertTrue(self.bot.process_update({
            "update_id": 90002,
            "message": {
                "text": "/start",
                "chat": {"id": user_id, "type": "private"},
                "from": {"id": user_id, "username": "admin-blocked"},
            },
        }))

        with self.db.connect() as con:
            access_state = con.execute(
                "SELECT access_state FROM user_bot_users WHERE telegram_user_id=?",
                (user_id,),
            ).fetchone()["access_state"]
        self.assertEqual(access_state, "blocked")
        self.assertFalse(self.db.is_user_blocked(user_id))

        inserted, queued = self.db.enqueue_market_message(
            source="codal",
            external_id="codal-admin-blocked",
            ins_code="ins-admin-block",
            symbol="فملی",
            title="نباید برای کاربر مسدود مدیریتی صف شود",
            published_epoch=time.time() + 30,
        )
        self.assertTrue(inserted)
        self.assertEqual(queued, 0)

    def test_user_database_uses_wal_for_concurrent_workers(self):
        with self.db.connect() as con:
            self.assertEqual(
                str(con.execute("PRAGMA journal_mode").fetchone()[0]).lower(),
                "wal",
            )

    def test_user_database_is_physically_separate_from_manager_database(self):
        self.assertNotEqual(self.manager_db_path.resolve(), self.user_db_path.resolve())
        import sqlite3
        with sqlite3.connect(self.manager_db_path) as manager:
            self.assertEqual(
                manager.execute("SELECT symbol FROM watchlist").fetchone()[0],
                "مدیر-نماد",
            )
            self.assertIsNone(
                manager.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name='user_bot_symbols'"
                ).fetchone()
            )
        with self.db.connect() as user_db:
            self.assertIsNone(
                user_db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name='watchlist'"
                ).fetchone()
            )

    def test_user_symbol_lists_are_independent(self):
        self.db.upsert_user(user_id=10101, chat_id=10101, username="first")
        self.db.upsert_user(user_id=20202, chat_id=20202, username="second")

        self.assertTrue(self.db.add_symbol(
            user_id=10101, ins_code="ins-a", symbol="فولاد", name="فولاد مبارکه"
        ))
        self.assertTrue(self.db.add_symbol(
            user_id=20202, ins_code="ins-b", symbol="خودرو", name="ایران خودرو"
        ))
        self.assertEqual(
            [x["symbol"] for x in self.db.get_user_symbols(10101)],
            ["فولاد"],
        )
        self.assertEqual(
            [x["symbol"] for x in self.db.get_user_symbols(20202)],
            ["خودرو"],
        )
        self.assertEqual(self.db.get_subscribed_ins_codes(), ["ins-a", "ins-b"])

        self.assertTrue(self.db.remove_symbol(user_id=10101, ins_code="ins-a"))
        self.assertEqual(self.db.get_user_symbols(10101), [])
        self.assertEqual(
            [x["symbol"] for x in self.db.get_user_symbols(20202)],
            ["خودرو"],
        )

    def test_tsetmc_worker_runs_while_codal_worker_is_blocked(self):
        codal_started = threading.Event()
        release_codal = threading.Event()
        tsetmc_polled = threading.Event()

        class FakeCollector:
            def __init__(self, poll):
                self.poll = poll
                self.closed = False

            def poll_tsetmc(self):
                return self.poll()

            def poll_codal_with_fallback(self):
                return self.poll()

            def close(self):
                self.closed = True

        def blocked_codal_poll():
            codal_started.set()
            release_codal.wait(2)

        self.bot.tsetmc_collector = FakeCollector(
            lambda: tsetmc_polled.set()
        )
        self.bot.codal_collector = FakeCollector(blocked_codal_poll)
        stop_event = threading.Event()

        codal_thread = threading.Thread(
            target=self.bot._codal_worker_loop, args=(stop_event,)
        )
        tsetmc_thread = threading.Thread(
            target=self.bot._tsetmc_worker_loop, args=(stop_event,)
        )
        codal_thread.start()
        self.assertTrue(codal_started.wait(1))
        tsetmc_thread.start()

        self.assertTrue(
            tsetmc_polled.wait(1),
            "TSETMC must poll while the independent Codal worker is blocked",
        )
        release_codal.set()
        stop_event.set()
        codal_thread.join(2)
        tsetmc_thread.join(2)

        self.assertFalse(codal_thread.is_alive())
        self.assertFalse(tsetmc_thread.is_alive())
        self.assertTrue(self.bot.tsetmc_collector.closed)
        self.assertTrue(self.bot.codal_collector.closed)

    def test_periodic_collector_logs_http_response_diagnostics(self):
        import json
        from types import SimpleNamespace
        from requests import HTTPError

        request_url = (
            "https://cdn.tsetmc.com/api/MarketData/GetInstrumentStateTop/500"
            "?private_parameter=must-not-be-logged"
        )
        request = SimpleNamespace(method="GET", url=request_url)
        response = SimpleNamespace(
            status_code=429,
            reason="Too Many Requests",
            url=request_url,
            request=request,
            headers={
                "Retry-After": "60",
                "Content-Type": "text/html",
                "Server": "cloudflare",
                "Via": "edge-cache",
            },
            elapsed=timedelta(milliseconds=237),
            text="rate limit\nplease retry later",
        )
        error = HTTPError("429 Client Error")
        error.response = response
        error.request = request

        stop_event = threading.Event()

        def fail_poll():
            stop_event.set()
            raise error

        with self.assertLogs("iranstock_user_bot", level="ERROR") as captured:
            self.bot._run_periodic_collector(
                stop_event,
                poll_method=fail_poll,
                interval_seconds=60,
                component="tsetmc_state_collector",
            )
        journal_entry = "\\n".join(captured.output)
        self.assertIn("http_status=429", journal_entry)
        self.assertIn(
            "https://cdn.tsetmc.com/api/MarketData/GetInstrumentStateTop/500",
            journal_entry,
        )

        with self.db.connect() as con:
            row = con.execute(
                """SELECT details_json FROM user_bot_logs
                   WHERE component='tsetmc_state_collector'
                     AND event='poll_cycle_crashed'
                   ORDER BY id DESC LIMIT 1"""
            ).fetchone()

        self.assertIsNotNone(row)
        details = json.loads(row["details_json"])
        self.assertEqual(details["error_type"], "HTTPError")
        self.assertEqual(details["http_status"], 429)
        self.assertEqual(details["http_reason"], "Too Many Requests")
        self.assertEqual(
            details["request_url"],
            "https://cdn.tsetmc.com/api/MarketData/GetInstrumentStateTop/500",
        )
        self.assertNotIn("must-not-be-logged", details["request_url"])
        self.assertEqual(details["request_method"], "GET")
        self.assertEqual(details["retry_after"], "60")
        self.assertEqual(details["response_time_ms"], 237)
        self.assertEqual(
            details["response_body_excerpt"], "rate limit please retry later"
        )

    def test_periodic_collector_backs_off_after_errors_and_resets_on_success(self):
        delays = []

        class StopAfterThreeWaits:
            def is_set(self):
                return False

            def wait(self, timeout):
                delays.append(timeout)
                return len(delays) >= 3

        stop_event = StopAfterThreeWaits()
        calls = 0

        def poll():
            nonlocal calls
            calls += 1
            if calls <= 2:
                raise RuntimeError("temporary upstream failure")

        with self.assertLogs("iranstock_user_bot", level="ERROR"):
            self.bot._run_periodic_collector(
                stop_event,
                poll_method=poll,
                interval_seconds=60,
                component="tsetmc_state_collector",
                error_backoff_initial_seconds=120,
                error_backoff_max_seconds=600,
            )

        self.assertEqual(calls, 3)
        self.assertEqual(delays, [120, 240, 60])

    def test_tsetmc_state_request_uses_a_bounded_extended_read_timeout(self):
        session = FakeMarketSession()
        collector = UserMarketCollector(
            self.db, session=session, tsetmc_pause_seconds=0
        )

        payload = collector._get_json(
            "https://cdn.tsetmc.com/api/MarketData/GetInstrumentStateTop/500"
        )

        self.assertEqual(payload, {"instrumentState": []})
        self.assertEqual(session.calls[-1][1]["timeout"], (3.05, 12.0))
        collector.close()


    def test_tsetmc_state_route_adapter_pins_ip_and_preserves_host_and_sni(self):
        import requests

        host = "cdn.tsetmc.com"
        ip = "86.104.39.108"
        adapter = TSETMCStateRoutingAdapter()
        adapter.set_route(("IP-" + ip, ip))
        prepared = requests.Request(
            "GET",
            "https://cdn.tsetmc.com/api/MarketData/GetInstrumentStateTop/500",
        ).prepare()
        sentinel = object()

        try:
            with patch.object(
                adapter.poolmanager,
                "connection_from_host",
                return_value=sentinel,
            ) as connection_from_host:
                connection = adapter.get_connection_with_tls_context(
                    prepared, verify=True, proxies=None, cert=None
                )

            self.assertIs(connection, sentinel)
            kwargs = connection_from_host.call_args.kwargs
            self.assertEqual(kwargs["host"], ip)
            self.assertEqual(
                kwargs["pool_kwargs"]["server_hostname"], host
            )
            self.assertEqual(
                kwargs["pool_kwargs"]["assert_hostname"], host
            )
            self.assertEqual(prepared.headers["Host"], host)
            self.assertEqual(
                adapter.last_route(), ("IP-" + ip, ip)
            )
        finally:
            adapter.close()

    def test_tsetmc_state_route_adapter_offers_domain_and_all_three_ips(self):
        routes = TSETMCStateRoutingAdapter.routes_in_random_order()
        self.assertEqual(len(routes), 4)
        self.assertEqual(set(routes), set(TSETMCStateRoutingAdapter.ROUTES))
        self.assertEqual(
            sum(1 for _name, ip in routes if ip is None), 1
        )

    def test_tsetmc_state_request_retries_once_on_a_different_route(self):
        import requests

        class RetrySession(FakeMarketSession):
            def get(self, url, **kwargs):
                self.calls.append((url, kwargs))
                if len(self.calls) == 1:
                    raise requests.ReadTimeout("temporary read timeout")
                return FakeResponse({"instrumentState": []})

        class FakeRouteAdapter:
            def __init__(self):
                self.routes = [
                    ("IP-212.16.75.245", "212.16.75.245"),
                    ("DOMAIN-DNS", None),
                ]
                self.forced = None
                self.last = None

            def routes_in_random_order(self):
                return list(self.routes)

            def set_route(self, route):
                self.forced = tuple(route)
                self.last = tuple(route)

            def clear_route(self):
                self.forced = None

            def last_route(self):
                return self.last

        session = RetrySession()
        collector = UserMarketCollector(
            self.db, session=session, tsetmc_pause_seconds=0
        )
        adapter = FakeRouteAdapter()
        collector._tsetmc_state_route_adapter = adapter

        try:
            payload = collector._get_state_top_json(
                "https://cdn.tsetmc.com/api/MarketData/GetInstrumentStateTop/500"
            )
            self.assertEqual(payload, {"instrumentState": []})
            self.assertEqual(len(session.calls), 2)
            self.assertEqual(
                collector._last_tsetmc_state_request_info,
                {
                    "state_request_route": "DOMAIN-DNS",
                    "state_request_ip": "dns",
                    "state_request_attempts": 2,
                    "state_request_fallback_errors": [{
                        "route": "IP-212.16.75.245",
                        "ip": "212.16.75.245",
                        "error_type": "ReadTimeout",
                    }],
                },
            )
        finally:
            collector.close()

    def test_tsetmc_state_request_does_not_retry_non_transient_http_error(self):
        import requests

        class FailSession(FakeMarketSession):
            def get(self, url, **kwargs):
                self.calls.append((url, kwargs))
                response = requests.Response()
                response.status_code = 404
                response.url = url
                response.request = requests.Request("GET", url).prepare()
                raise requests.HTTPError("not found", response=response)

        class FakeRouteAdapter:
            def __init__(self):
                self.routes = [
                    ("DOMAIN-DNS", None),
                    ("IP-212.16.75.245", "212.16.75.245"),
                ]
                self.forced = None
                self.last = None

            def routes_in_random_order(self):
                return list(self.routes)

            def set_route(self, route):
                self.forced = tuple(route)
                self.last = tuple(route)

            def clear_route(self):
                self.forced = None

            def last_route(self):
                return self.last

        session = FailSession()
        collector = UserMarketCollector(
            self.db, session=session, tsetmc_pause_seconds=0
        )
        collector._tsetmc_state_route_adapter = FakeRouteAdapter()

        try:
            with self.assertRaises(requests.HTTPError):
                collector._get_state_top_json(
                    "https://cdn.tsetmc.com/api/MarketData/GetInstrumentStateTop/500"
                )
            self.assertEqual(len(session.calls), 1)
        finally:
            collector.close()

    def test_tsetmc_state_worker_runs_independently_and_closes_its_collector(self):
        stop_event = threading.Event()
        polled = threading.Event()

        class FakeStateCollector:
            closed = False

            def poll_tsetmc_state_changes(self):
                polled.set()
                stop_event.set()
                return {"state_baseline": True, "state_rows_seen": 1}

            def close(self):
                self.closed = True

        collector = FakeStateCollector()
        self.bot.tsetmc_state_collector = collector
        worker = threading.Thread(
            target=self.bot._tsetmc_state_worker_loop,
            args=(stop_event,),
        )
        worker.start()
        worker.join(2)

        self.assertTrue(polled.wait(0.1))
        self.assertFalse(worker.is_alive())
        self.assertTrue(collector.closed)
        with self.db.connect() as con:
            completed = con.execute(
                """SELECT COUNT(*) FROM user_bot_logs
                   WHERE component='tsetmc_state_collector'
                     AND event='poll_cycle_completed' AND result='baseline'"""
            ).fetchone()[0]
        self.assertEqual(completed, 1)

    def test_shared_tsetmc_request_gate_serializes_concurrent_sessions(self):
        gate = TSETMCRequestGate(minimum_interval_seconds=0)
        state_lock = threading.Lock()
        active = 0
        max_active = 0

        class FakeSession:
            def get(self, url, **kwargs):
                nonlocal active, max_active
                with state_lock:
                    active += 1
                    max_active = max(max_active, active)
                time.sleep(0.03)
                with state_lock:
                    active -= 1
                return {"url": url}

        session = FakeSession()
        threads = [
            threading.Thread(
                target=gate.get,
                args=(session, f"https://tsetmc.test/{index}"),
            )
            for index in range(4)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(2)

        self.assertTrue(all(not thread.is_alive() for thread in threads))
        self.assertEqual(max_active, 1)

    def test_tsetmc_request_gate_prioritizes_observer_over_codal_fallback(self):
        gate = TSETMCRequestGate(minimum_interval_seconds=0)
        first_started = threading.Event()
        release_first = threading.Event()
        order = []

        class FakeSession:
            def get(self, url, **kwargs):
                name = url.rsplit("/", 1)[-1]
                order.append(name)
                if name == "first":
                    first_started.set()
                    release_first.wait(2)
                return {"name": name}

        session = FakeSession()
        first = threading.Thread(
            target=gate.get,
            args=(session, "https://tsetmc.test/first"),
        )
        fallback = threading.Thread(
            target=gate.get,
            args=(session, "https://tsetmc.test/fallback"),
        )
        observer = threading.Thread(
            target=gate.get,
            kwargs={
                "session": session,
                "url": "https://tsetmc.test/observer",
                "priority": "high",
            },
        )

        first.start()
        self.assertTrue(first_started.wait(1))
        fallback.start()
        time.sleep(0.03)
        observer.start()
        deadline = time.monotonic() + 1
        while gate._high_priority_waiters == 0 and time.monotonic() < deadline:
            time.sleep(0.001)
        self.assertEqual(gate._high_priority_waiters, 1)
        release_first.set()

        for thread in (first, fallback, observer):
            thread.join(2)

        self.assertTrue(
            all(not thread.is_alive() for thread in (first, fallback, observer))
        )
        self.assertEqual(order, ["first", "observer", "fallback"])

    def test_startup_registers_persistent_telegram_command_menu(self):
        stop_event = threading.Event()
        stop_event.set()
        self.bot.run(stop_event)

        self.assertEqual(
            self.api.menu_commands,
            [
                {"command": "start", "description": "شروع و منوی اصلی"},
                {"command": "search", "description": "جستجو و افزودن نماد"},
                {"command": "symbols", "description": "نمایش نمادهای من"},
                {"command": "dailyreport", "description": "گزارش روزانه نماد"},
            ],
        )
        self.assertEqual(self.api.menu_button, {"type": "commands"})

    def test_daily_report_menu_only_lists_current_users_selected_symbols(self):
        user_id = 10104
        other_user_id = 20204
        self.activate_user(user_id, 70)
        self.db.add_symbol(
            user_id=user_id, ins_code="ins-own", symbol="فولاد",
            name="فولاد مبارکه",
        )
        self.db.upsert_user(user_id=other_user_id, chat_id=other_user_id)
        self.db.add_symbol(
            user_id=other_user_id, ins_code="ins-other", symbol="شستا",
            name="سرمایه‌گذاری تأمین اجتماعی",
        )

        self.api.messages.clear()
        self.api.edits.clear()
        self.bot._send_main_menu(user_id)
        menu_markup = self.api.messages[-1][2]
        menu_callbacks = [
            button["callback_data"]
            for row in menu_markup["inline_keyboard"]
            for button in row
            if "callback_data" in button
        ]
        self.assertIn("dr:list", menu_callbacks)

        class FakeReportWorker:
            def __init__(self):
                self.calls = []

            def enqueue(self, **kwargs):
                self.calls.append(kwargs)
                return "queued"

        report_worker = FakeReportWorker()
        self.bot.daily_report_worker = report_worker

        self.press_callback(user_id, 71, "dr:list", message_id=1)
        report_markup = self.api.edits[-1][3]
        report_callbacks = [
            button["callback_data"]
            for row in report_markup["inline_keyboard"]
            for button in row
            if "callback_data" in button
        ]
        self.assertIn("dr:s:ins-own", report_callbacks)
        self.assertNotIn("dr:s:ins-other", report_callbacks)
        self.assertFalse(any(value.startswith("dr:p:") for value in report_callbacks))

        self.press_callback(user_id, 72, "dr:s:ins-own", message_id=1)
        self.assertEqual(len(report_worker.calls), 1)
        self.assertEqual(report_worker.calls[0]["user_id"], user_id)
        self.assertEqual(report_worker.calls[0]["instrument"]["ins_code"], "ins-own")
        self.assertIn("درخواست گزارش فولاد ثبت شد", self.api.edits[-1][2])
        self.assertIn("10 ثانیه", self.api.edits[-1][2])
        next_callbacks = [
            button.get("callback_data")
            for row in self.api.edits[-1][3]["inline_keyboard"]
            for button in row
        ]
        self.assertIn("dr:s:ins-own", next_callbacks)

        # A guessed callback for a symbol outside this user's own list is rejected.
        self.press_callback(user_id, 73, "dr:s:ins-other", message_id=1)
        self.assertEqual(len(report_worker.calls), 1)

    def test_daily_report_cooldown_notice_keeps_picker_available_without_timer_thread(self):
        user_id = 10112
        self.activate_user(user_id, 80)
        self.db.add_symbol(
            user_id=user_id,
            ins_code="ins-countdown",
            symbol="خودرو",
            name="ایران خودرو",
        )

        self.bot._send_daily_report_symbol_list(
            user_id,
            user_id,
            notice="درخواست گزارش خودرو ثبت شد. برای انتخاب نماد بعدی 10 ثانیه صبر کن.",
        )

        text = self.api.messages[-1][1]
        self.assertIn("10 ثانیه", text)
        callbacks = [
            button.get("callback_data")
            for row in self.api.messages[-1][2]["inline_keyboard"]
            for button in row
        ]
        self.assertIn("dr:s:ins-countdown", callbacks)

    def test_daily_report_cooldown_response_shows_remaining_seconds(self):
        user_id = 10113
        self.activate_user(user_id, 82)
        self.db.add_symbol(
            user_id=user_id,
            ins_code="ins-wait",
            symbol="خودرو",
            name="ایران خودرو",
        )

        class CooldownReportWorker:
            cooldown_seconds = 10

            def enqueue(self, **kwargs):
                return "cooldown"

            def cooldown_remaining(self, _user_id):
                return 4.2

        self.bot.daily_report_worker = CooldownReportWorker()
        self.api.messages.clear()
        self.press_callback(user_id, 83, "dr:s:ins-wait", message_id=1)

        self.assertIn("5 ثانیه", self.api.messages[-1][1])

    def test_daily_report_list_offers_symbol_addition_only_when_user_has_no_symbols(self):
        user_id = 10105
        self.activate_user(user_id, 74)
        self.api.messages.clear()

        self.bot._send_daily_report_symbol_list(user_id, user_id)

        markup = self.api.messages[-1][2]
        callbacks = [
            button.get("callback_data")
            for row in markup["inline_keyboard"]
            for button in row
        ]
        self.assertIn("symbols:search", callbacks)
        self.assertIn("menu:main", callbacks)
        self.assertEqual(len(callbacks), 2)

    def test_symbols_command_shows_saved_user_symbols(self):
        self.activate_user(10101, 21)
        self.db.add_symbol(
            user_id=10101,
            ins_code="ins-101",
            symbol="فولاد",
            name="فولاد مبارکه",
        )
        self.api.messages.clear()

        self.send_private_text(10101, 22, "/symbols")

        self.assertTrue(
            any("نمادهای انتخابی شما" in item[1] for item in self.api.messages)
        )
        self.assertTrue(any("فولاد" in item[1] for item in self.api.messages))

    def test_daily_report_command_opens_personal_symbol_picker(self):
        user_id = 10106
        self.activate_user(user_id, 25)
        self.db.add_symbol(
            user_id=user_id,
            ins_code="ins-daily-command",
            symbol="فولاد",
            name="فولاد مبارکه",
        )
        self.api.messages.clear()

        self.send_private_text(user_id, 26, "/dailyreport")

        self.assertIn("📊 گزارش روزانه نماد", self.api.messages[-1][1])
        callbacks = [
            button.get("callback_data")
            for row in self.api.messages[-1][2]["inline_keyboard"]
            for button in row
        ]
        self.assertIn("dr:s:ins-daily-command", callbacks)

    def test_membership_gate_accepts_only_verified_member_states(self):
        self.assertTrue(self.bot._is_member({"status": "creator"}))
        self.assertTrue(self.bot._is_member({"status": "administrator"}))
        self.assertTrue(self.bot._is_member({"status": "member"}))
        self.assertTrue(self.bot._is_member({"status": "restricted", "is_member": True}))
        self.assertFalse(self.bot._is_member({"status": "restricted", "is_member": False}))
        self.assertFalse(self.bot._is_member({"status": "left"}))
        self.assertFalse(self.bot._is_member({"status": "kicked"}))
        self.assertFalse(self.bot._is_member({"status": "unknown"}))

    def test_start_registers_user_and_shows_membership_gate(self):
        self.bot.process_update({
            "update_id": 10,
            "message": {
                "text": "/start",
                "chat": {"id": 10101, "type": "private"},
                "from": {"id": 10101, "username": "first", "first_name": "First"},
            },
        })

        with self.db.connect() as con:
            user = con.execute(
                "SELECT telegram_user_id,access_state FROM user_bot_users WHERE telegram_user_id=10101"
            ).fetchone()
        self.assertIsNotNone(user)
        self.assertEqual(user["access_state"], "pending")
        self.assertEqual(len(self.api.messages), 1)
        markup = self.api.messages[0][2]
        self.assertEqual(markup["inline_keyboard"][0][0]["url"], self.config.join_url)
        self.assertEqual(markup["inline_keyboard"][1][0]["callback_data"], "membership:check")
        self.assertEqual(self.db.next_update_offset(), 11)

    def test_member_callback_grants_access_only_after_telegram_verification(self):
        self.bot.process_update({
            "update_id": 11,
            "callback_query": {
                "id": "callback-1",
                "data": "membership:check",
                "from": {"id": 10101},
                "message": {"chat": {"id": 10101, "type": "private"}},
            },
        })

        self.assertEqual(self.api.member_calls, [("@required_channel", 10101)])
        self.assertEqual(self.api.callbacks, [("callback-1", "در حال بررسی عضویت...")])
        self.assertTrue(self.db.has_valid_membership(
            10101, "@required_channel", __import__("time").time()
        ))
        with self.db.connect() as con:
            user = con.execute(
                "SELECT access_state FROM user_bot_users WHERE telegram_user_id=10101"
            ).fetchone()
        self.assertEqual(user["access_state"], "active")
        self.assertIn("تأیید شد", self.api.messages[-1][1])

    def test_membership_check_reuses_recent_verified_result(self):
        self.db.upsert_user(user_id=91919, chat_id=91919)
        self.assertTrue(self.bot.refresh_membership(91919, 91919, "initial-check"))
        self.assertEqual(self.api.member_calls, [("@required_channel", 91919)])

        self.api.member_calls.clear()
        self.assertTrue(self.bot.check_membership(91919, 91919, "cached-check"))
        self.assertEqual(self.api.member_calls, [])

    def test_non_member_is_denied_and_kept_pending(self):
        self.api.member = {"status": "left"}
        self.bot.process_update({
            "update_id": 12,
            "callback_query": {
                "id": "callback-2",
                "data": "membership:check",
                "from": {"id": 20202},
                "message": {"chat": {"id": 20202, "type": "private"}},
            },
        })

        self.assertFalse(self.db.has_valid_membership(
            20202, "@required_channel", __import__("time").time()
        ))
        with self.db.connect() as con:
            user = con.execute(
                "SELECT access_state FROM user_bot_users WHERE telegram_user_id=20202"
            ).fetchone()
        self.assertEqual(user["access_state"], "pending")
        self.assertIn("عضو", self.api.messages[-1][1])

    def test_membership_api_error_fails_closed(self):
        self.api.member_error = TelegramAPIError(400, "Bad Request")
        self.bot.process_update({
            "update_id": 13,
            "callback_query": {
                "id": "callback-3",
                "data": "membership:check",
                "from": {"id": 30303},
                "message": {"chat": {"id": 30303, "type": "private"}},
            },
        })

        self.assertFalse(self.db.has_valid_membership(
            30303, "@required_channel", __import__("time").time()
        ))
        with self.db.connect() as con:
            membership = con.execute(
                "SELECT member_status,is_member,last_error_code FROM user_bot_memberships WHERE telegram_user_id=30303"
            ).fetchone()
        self.assertEqual(membership["member_status"], "error")
        self.assertEqual(membership["is_member"], 0)
        self.assertEqual(membership["last_error_code"], 400)

    def test_membership_failure_logs_telegram_description_method_and_retry_after_safely(self):
        self.db.upsert_user(user_id=31313, chat_id=31313)
        secret_token = self.config.token
        description = f"Bad Request: invalid bot token {secret_token}"
        self.api.member_error = TelegramAPIError(
            400,
            description,
            retry_after=17,
            method="getChatMember",
        )

        with self.assertLogs("iranstock_user_bot", level="ERROR") as captured:
            result = self.bot.refresh_membership(31313, 31313, "membership-test")

        self.assertIsNone(result)
        journal_text = "\n".join(captured.output)
        self.assertIn("telegram_error_code=400", journal_text)
        self.assertIn("telegram_method=getChatMember", journal_text)
        self.assertIn("Bad Request", journal_text)
        self.assertNotIn(secret_token, journal_text)
        self.assertIn("telegram_retry_after_seconds=17", journal_text)

        with self.db.connect() as con:
            row = con.execute(
                """SELECT details_json FROM user_bot_logs
                   WHERE component='membership'
                     AND event='membership_check_failed'
                     AND correlation_id='membership-test'"""
            ).fetchone()
        import json
        details = json.loads(row["details_json"])
        self.assertEqual(details["telegram_error_code"], 400)
        self.assertEqual(details["telegram_method"], "getChatMember")
        self.assertEqual(details["telegram_retry_after_seconds"], 17)
        self.assertIn("[REDACTED]", details["telegram_error_description"])
        self.assertNotIn(secret_token, details["telegram_error_description"])

    def test_telegram_api_error_records_the_bot_api_method(self):
        session = FakeTelegramSession({
            "ok": False,
            "error_code": 400,
            "description": "Bad Request: chat not found",
        })
        api = TelegramBotAPI("123456:TEST_TOKEN", session=session)
        with self.assertRaises(TelegramAPIError) as raised:
            api.get_chat_member("@required_channel", 41414)
        self.assertEqual(raised.exception.method, "getChatMember")
        self.assertEqual(raised.exception.description, "Bad Request: chat not found")

    def test_edit_message_text_uses_bot_api_and_inline_keyboard(self):
        session = FakeTelegramSession({
            "ok": False,
            "error_code": 400,
            "description": "Bad Request: test edit request",
        })
        api = TelegramBotAPI("123456:TEST_TOKEN", session=session)
        markup = {"inline_keyboard": [[{"text": "Done", "callback_data": "symbol:finish"}]]}

        with self.assertRaises(TelegramAPIError) as raised:
            api.edit_message_text(10101, 77, "نماد بعدی", markup)

        self.assertEqual(raised.exception.method, "editMessageText")
        url, options = session.calls[0]
        self.assertTrue(url.endswith("/editMessageText"))
        self.assertEqual(options["json"], {
            "chat_id": 10101,
            "message_id": 77,
            "text": "نماد بعدی",
            "reply_markup": markup,
        })

    def test_edit_message_reply_markup_disables_old_inline_keyboard(self):
        session = FakeTelegramSession({"ok": False, "error_code": 400, "description": "test"})
        api = TelegramBotAPI("123456:TEST_TOKEN", session=session)
        markup = {"inline_keyboard": []}

        with self.assertRaises(TelegramAPIError) as raised:
            api.edit_message_reply_markup(10101, 77, markup)

        self.assertEqual(raised.exception.method, "editMessageReplyMarkup")
        url, options = session.calls[0]
        self.assertTrue(url.endswith("/editMessageReplyMarkup"))
        self.assertEqual(options["json"], {
            "chat_id": 10101,
            "message_id": 77,
            "reply_markup": markup,
        })

    def test_send_document_uses_configured_proxy_and_multipart_upload(self):
        class DocumentResponse:
            status_code = 200

            @staticmethod
            def json():
                return {"ok": True, "result": {"message_id": 77}}

        class DocumentSession:
            def __init__(self):
                self.trust_env = True
                self.calls = []

            def post(self, url, **kwargs):
                self.calls.append((url, kwargs))
                self.uploaded_bytes = kwargs["files"]["document"][1].getvalue()
                return DocumentResponse()

            def close(self):
                return None

        session = DocumentSession()
        api = TelegramBotAPI(
            "123456:TEST_TOKEN",
            session=session,
            proxy_url="socks5h://127.0.0.1:18080",
        )
        result = api.send_document(
            "@private_backups",
            "backup.zip",
            b"PK\\x03\\x04backup",
            caption="scheduled backup",
        )

        self.assertEqual(result["message_id"], 77)
        self.assertEqual(len(session.calls), 1)
        url, options = session.calls[0]
        self.assertTrue(url.endswith("/sendDocument"))
        self.assertIn("123456:TEST_TOKEN", url)
        self.assertEqual(options["data"]["chat_id"], "@private_backups")
        self.assertEqual(options["data"]["caption"], "scheduled backup")
        self.assertEqual(options["timeout"], (10, 300))
        self.assertEqual(
            options["proxies"],
            {"http": "socks5h://127.0.0.1:18080", "https": "socks5h://127.0.0.1:18080"},
        )
        filename, stream, mime_type = options["files"]["document"]
        self.assertEqual(filename, "backup.zip")
        self.assertEqual(session.uploaded_bytes, b"PK\\x03\\x04backup")
        self.assertTrue(stream.closed)
        self.assertEqual(mime_type, "application/zip")
        self.assertFalse(session.trust_env)

    def test_logs_mask_user_id_and_do_not_store_token(self):
        self.db.log(
            level="INFO",
            component="membership",
            event="membership_checked",
            result="member",
            user_id=123456789,
            details={"status": "member", "bot_token": "123456:VERY_SECRET", "nested": {"api_hash": "hidden"}},
        )
        with self.db.connect() as con:
            row = con.execute("SELECT * FROM user_bot_logs").fetchone()
        self.assertEqual(row["user_ref_masked"], "***6789")
        self.assertNotIn(self.config.token, row["details_json"])
        self.assertNotIn("123456:VERY_SECRET", row["details_json"])
        self.assertIn("[REDACTED]", row["details_json"])
        self.assertNotIn(str(123456789), row["user_ref_masked"])

    def test_update_ids_are_idempotent(self):
        self.assertTrue(self.db.record_update(100))
        self.assertFalse(self.db.record_update(100))
        self.assertEqual(self.db.next_update_offset(), 101)

    def test_live_poller_starts_from_telegram_queue_not_legacy_global_max(self):
        # Historical rows from another bot-token epoch must never become the
        # startup getUpdates offset for the currently configured bot.
        self.db.record_update(968179925)
        self.db.record_update(718387167)

        stop_event = threading.Event()

        class PollingAPI(FakeTelegramAPI):
            def __init__(self):
                super().__init__()
                self.offsets = []

            def get_updates(self, *, offset, timeout=25):
                self.offsets.append(offset)
                if len(self.offsets) == 1:
                    # This update was already handled in a previous process.
                    return [{"update_id": 718387167}]
                stop_event.set()
                return []

        api = PollingAPI()
        bot = UserBot(self.config, self.db, api)
        bot._initialize_market_collectors = lambda: None
        bot._tsetmc_worker_loop = lambda event: event.wait(1)
        bot._codal_worker_loop = lambda event: event.wait(1)
        bot._delivery_worker_loop = lambda event: event.wait(1)

        with self.assertLogs("iranstock_user_bot", level="INFO"):
            bot.run(stop_event)

        self.assertEqual(api.offsets, [0, 718387168])
        self.assertEqual(self.db.next_update_offset(), 968179926)

    def test_duplicate_start_update_is_not_processed_twice(self):
        update = {
            "update_id": 14,
            "message": {
                "text": "/start",
                "chat": {"id": 40404, "type": "private"},
                "from": {"id": 40404, "username": "fourth", "first_name": "Fourth"},
            },
        }
        self.assertTrue(self.bot.process_update(update))
        self.assertTrue(self.bot.process_update(update))
        self.assertEqual(len(self.api.messages), 1)
        self.assertTrue(self.db.is_update_processed(14))

    def test_permanent_telegram_403_does_not_block_later_users(self):
        self.api.send_error = TelegramAPIError(
            403,
            "Forbidden: bot was blocked by the user",
            method="sendMessage",
        )
        blocked_update = {
            "update_id": 15,
            "message": {
                "text": "/start",
                "chat": {"id": 51515, "type": "private"},
                "from": {"id": 51515, "username": "blocked"},
            },
        }

        with self.assertLogs("iranstock_user_bot", level="WARNING") as captured:
            self.assertTrue(self.bot.process_update(blocked_update))

        self.assertTrue(self.db.is_update_processed(15))
        self.assertEqual(self.db.next_update_offset(), 16)
        self.assertIn("update_skipped_permanent_telegram_error", "\\n".join(captured.output))
        self.assertIn("user=***1515", "\\n".join(captured.output))
        self.assertTrue(self.db.is_user_blocked(51515))

        # A later user must be processed even though Telegram rejected the
        # previous user's outgoing message with a permanent 403.
        self.api.send_error = None
        next_update = {
            "update_id": 16,
            "message": {
                "text": "/start",
                "chat": {"id": 61616, "type": "private"},
                "from": {"id": 61616, "username": "next_user"},
            },
        }
        self.assertTrue(self.bot.process_update(next_update))
        self.assertTrue(self.db.is_update_processed(16))
        self.assertEqual(len(self.api.messages), 1)
        self.assertEqual(self.api.messages[0][0], 61616)

    def activate_user(self, user_id: int, update_id: int):
        self.bot.process_update({
            "update_id": update_id,
            "callback_query": {
                "id": f"membership-{user_id}",
                "data": "membership:check",
                "from": {"id": user_id},
                "message": {"chat": {"id": user_id, "type": "private"}},
            },
        })

    def press_callback(
        self, user_id: int, update_id: int, data: str, message_id: int | None = None
    ):
        self.bot.process_update({
            "update_id": update_id,
            "callback_query": {
                "id": f"callback-{update_id}",
                "data": data,
                "from": {"id": user_id},
                "message": {
                    "message_id": message_id,
                    "chat": {"id": user_id, "type": "private"},
                },
            },
        })

    def send_private_text(self, user_id: int, update_id: int, text: str):
        self.bot.process_update({
            "update_id": update_id,
            "message": {
                "text": text,
                "chat": {"id": user_id, "type": "private"},
                "from": {"id": user_id, "username": f"user{user_id}"},
            },
        })

    def test_member_can_search_and_add_symbol_to_private_watchlist(self):
        self.activate_user(10101, 20)
        self.bot.symbol_search = lambda query: [{
            "ins_code": "ins-101",
            "symbol": "فولاد",
            "name": "فولاد مبارکه",
            "flow": "بورس",
        }]
        self.press_callback(10101, 21, "symbols:search")
        self.send_private_text(10101, 22, "فولاد")
        self.assertEqual(self.db.get_user_state(10101, "pending_action"), "search_symbol")
        candidate = self.db.get_symbol_candidate(
            user_id=10101, ins_code="ins-101", now=__import__("time").time()
        )
        self.assertEqual(candidate["symbol"], "فولاد")

        self.press_callback(10101, 23, "symbol:add:ins-101")
        self.assertEqual(
            [x["symbol"] for x in self.db.get_user_symbols(10101)],
            ["فولاد"],
        )
        self.assertTrue(any("به فهرست شخصی تو اضافه شد" in item[2] for item in self.api.edits))
        self.assertEqual(self.db.get_user_state(10101, "pending_action"), "search_symbol")

    def test_symbol_add_flow_supports_multiple_symbols_in_one_message(self):
        self.activate_user(10111, 24)
        results = {
            "فولاد": [{
                "ins_code": "ins-multi-1",
                "symbol": "فولاد",
                "name": "فولاد مبارکه",
                "flow": "بورس",
            }],
            "فملی": [{
                "ins_code": "ins-multi-2",
                "symbol": "فملی",
                "name": "ملی صنایع مس ایران",
                "flow": "بورس",
            }],
        }
        self.bot.symbol_search = lambda query: results.get(query, [])

        # Search responses are fresh bot messages sent after each user query.
        self.press_callback(10111, 25, "symbols:search", message_id=900)
        self.send_private_text(10111, 26, "فولاد")
        first_result_id = self.bot._symbol_flow_message_id(10111)
        self.assertIsNotNone(first_result_id)
        self.assertIn("نتیجه جست‌وجو", self.api.messages[-1][1])
        self.assertEqual(
            self.api.markup_edits[-1],
            (10111, 900, {"inline_keyboard": []}),
        )

        self.press_callback(
            10111, 27, "symbol:add:ins-multi-1", message_id=first_result_id
        )
        self.assertEqual(self.db.get_user_state(10111, "pending_action"), "search_symbol")
        self.assertIn("نماد بعدی", self.api.edits[-1][2])

        # A second query disables the previous result buttons and gets a new
        # response below the newly typed text, rather than editing old text.
        self.send_private_text(10111, 28, "فملی")
        second_result_id = self.bot._symbol_flow_message_id(10111)
        self.assertNotEqual(second_result_id, first_result_id)
        self.assertIn("نتیجه جست‌وجو", self.api.messages[-1][1])
        self.assertEqual(
            self.api.markup_edits[-1],
            (10111, first_result_id, {"inline_keyboard": []}),
        )
        self.press_callback(
            10111, 29, "symbol:add:ins-multi-2", message_id=second_result_id
        )

        self.assertEqual(
            {item["symbol"] for item in self.db.get_user_symbols(10111)},
            {"فولاد", "فملی"},
        )
        self.assertEqual(self.db.get_user_state(10111, "pending_action"), "search_symbol")

        messages_before_finish = len(self.api.messages)
        self.press_callback(10111, 30, "symbol:finish", message_id=second_result_id)
        self.assertEqual(self.db.get_user_state(10111, "pending_action"), "")
        self.assertEqual(self.db.get_user_state(10111, "symbol_flow_message_id"), "")
        # The old inline flow is closed in place, then the final list is sent
        # as a new message so it appears after the user's last typed symbol.
        self.assertEqual(len(self.api.messages), messages_before_finish + 1)
        self.assertEqual(
            self.api.edits[-1],
            (10111, second_result_id, "✅ فرایند افزودن نمادها پایان یافت.", {"inline_keyboard": []}),
        )
        self.assertIn("نمادهای انتخابی شما", self.api.messages[-1][1])
        self.assertIn("فولاد", self.api.messages[-1][1])
        self.assertIn("فملی", self.api.messages[-1][1])
        self.assertTrue(
            all(item[1] in {900, first_result_id, second_result_id} for item in self.api.edits)
        )

    def test_user_cannot_add_another_users_search_candidate(self):
        self.activate_user(10101, 30)
        self.activate_user(20202, 31)
        self.bot.symbol_search = lambda query: [{
            "ins_code": "ins-202",
            "symbol": "خودرو",
            "name": "ایران خودرو",
            "flow": "بورس",
        }]
        self.press_callback(10101, 32, "symbols:search")
        self.send_private_text(10101, 33, "خودرو")
        self.press_callback(20202, 34, "symbol:add:ins-202")

        self.assertEqual(self.db.get_user_symbols(20202), [])
        self.assertEqual(self.db.get_user_symbols(10101), [])
        self.assertTrue(
            any("منقضی شده" in item[1] for item in self.api.messages)
            or any("منقضی شده" in item[2] for item in self.api.edits)
        )

    def test_unverified_user_cannot_open_symbol_search(self):
        self.bot.process_update({
            "update_id": 40,
            "message": {
                "text": "/start",
                "chat": {"id": 30303, "type": "private"},
                "from": {"id": 30303},
            },
        })
        self.press_callback(30303, 41, "symbols:search")
        self.assertNotEqual(
            self.db.get_user_state(30303, "pending_action"),
            "search_symbol",
        )
        self.assertFalse(self.db.get_user_symbols(30303))
        self.assertTrue(any("ابتدا در کانال" in item[1] for item in self.api.messages))

    def test_market_event_is_queued_only_for_users_subscribed_to_that_symbol(self):
        for user_id in (11111, 22222, 33333):
            self.db.upsert_user(user_id=user_id, chat_id=user_id)
        self.db.add_symbol(user_id=11111, ins_code="ins-a", symbol="فولاد")
        self.db.add_symbol(user_id=22222, ins_code="ins-a", symbol="فولاد")
        self.db.add_symbol(user_id=33333, ins_code="ins-b", symbol="خودرو")

        inserted, queued = self.db.enqueue_market_message(
            source="tsetmc",
            external_id="observer-1",
            ins_code="ins-a",
            symbol="فولاد",
            title="پیام ناظر آزمایشی",
            body="متن پیام",
            published_at="۱۴۰۵/۱۰/۰۱",
            published_epoch=time.time() + 10,
        )
        self.assertTrue(inserted)
        self.assertEqual(queued, 2)
        inserted_again, queued_again = self.db.enqueue_market_message(
            source="tsetmc",
            external_id="observer-1",
            ins_code="ins-a",
            symbol="فولاد",
            title="پیام ناظر آزمایشی",
        )
        self.assertFalse(inserted_again)
        self.assertEqual(queued_again, 0)
        pending = self.db.get_pending_deliveries(limit=20)
        self.assertEqual({row["telegram_user_id"] for row in pending}, {11111, 22222})
        self.assertNotIn(33333, {row["telegram_user_id"] for row in pending})

    def test_tsetmc_reissued_external_id_does_not_duplicate_same_notice(self):
        self.db.upsert_user(user_id=18101, chat_id=18101)
        self.db.add_symbol(user_id=18101, ins_code="ins-duplicate", symbol="خودرو")
        published_epoch = time.time() + 10

        inserted, queued = self.db.enqueue_market_message(
            source="tsetmc",
            external_id="tsetmc-original-id",
            ins_code="ins-duplicate",
            symbol="خودرو",
            title="آغاز دوره معاملاتي اختيار خودرو",
            body="متن اطلاعیه شامل جزئيات قراردادها",
            published_at="۱۴۰۵/۱۰/۰۵ ۰۹:۵۴:۰۳",
            published_epoch=published_epoch,
        )
        self.assertTrue(inserted)
        self.assertEqual(queued, 1)

        # TSETMC sometimes returns a different external ID for the same notice.
        # Arabic/Persian character and whitespace differences are not new content.
        duplicate_inserted, duplicate_queued = self.db.enqueue_market_message(
            source="tsetmc",
            external_id="tsetmc-reissued-id",
            ins_code="ins-duplicate",
            symbol="خودرو",
            title="آغاز دوره معاملاتی اختیار خودرو",
            body="متن اطلاعیه شامل   جزئیات قراردادها",
            published_at="۱۴۰۵/۱۰/۰۵ ۰۹:۵۴:۰۴",
            published_epoch=published_epoch + 1,
        )
        self.assertFalse(duplicate_inserted)
        self.assertEqual(duplicate_queued, 0)

        # A real content change must still be accepted as a separate notice.
        changed_inserted, changed_queued = self.db.enqueue_market_message(
            source="tsetmc",
            external_id="tsetmc-updated-content-id",
            ins_code="ins-duplicate",
            symbol="خودرو",
            title="آغاز دوره معاملاتی اختیار خودرو",
            body="متن اصلاح‌شده اطلاعیه شامل جزئیات قراردادها",
            published_at="۱۴۰۵/۱۰/۰۵ ۰۹:۵۴:۰۴",
            published_epoch=published_epoch + 1,
        )
        self.assertTrue(changed_inserted)
        self.assertEqual(changed_queued, 1)

        with self.db.connect() as con:
            message_count = con.execute(
                "SELECT COUNT(*) FROM user_bot_messages WHERE source='tsetmc' AND ins_code='ins-duplicate'"
            ).fetchone()[0]
            delivery_count = con.execute(
                "SELECT COUNT(*) FROM user_bot_deliveries"
            ).fetchone()[0]
        self.assertEqual(message_count, 2)
        self.assertEqual(delivery_count, 2)

    def test_codal_event_routes_to_all_users_with_same_normalized_symbol(self):
        for user_id, code, symbol in (
            (80808, "ins-codal-a", "وسكاب"),
            (90909, "ins-codal-b", "وسکاب"),
        ):
            self.db.upsert_user(user_id=user_id, chat_id=user_id)
            self.db.add_symbol(user_id=user_id, ins_code=code, symbol=symbol)
        inserted, queued = self.db.enqueue_market_message(
            source="codal",
            external_id="codal-normalized-symbol",
            ins_code="ins-codal-a",
            symbol="وسكاب",
            title="اطلاعیه نماد مشترک",
            published_epoch=time.time() + 10,
        )
        self.assertTrue(inserted)
        self.assertEqual(queued, 2)
        pending = self.db.get_pending_deliveries(limit=10)
        self.assertEqual(
            {row["telegram_user_id"] for row in pending},
            {80808, 90909},
        )

    def test_dispatch_sends_only_to_members_with_matching_symbol_subscription(self):
        for user_id in (11111, 22222, 33333):
            self.db.upsert_user(user_id=user_id, chat_id=user_id)
        self.db.add_symbol(user_id=11111, ins_code="ins-a", symbol="فولاد")
        self.db.add_symbol(user_id=22222, ins_code="ins-a", symbol="فولاد")
        self.db.add_symbol(user_id=33333, ins_code="ins-b", symbol="خودرو")
        for user_id in (11111, 22222, 33333):
            self.db.record_membership(
                user_id=user_id,
                channel_id="@required_channel",
                member_status="member",
                is_member=True,
                valid_until=__import__("time").time() + 300,
            )
        self.db.enqueue_market_message(
            source="codal",
            external_id="codal-1",
            ins_code="ins-a",
            symbol="فولاد",
            title="اطلاعیه آزمایشی",
            published_at="۱۴۰۵/۱۰/۰۱",
            url="https://www.codal.ir/example",
            published_epoch=time.time() + 10,
        )

        summary = self.bot.dispatch_pending()
        self.assertEqual(summary["sent"], 2)
        self.assertEqual({row[0] for row in self.api.messages}, {11111, 22222})
        with self.db.connect() as con:
            status = con.execute(
                "SELECT status,COUNT(*) AS count FROM user_bot_deliveries GROUP BY status"
            ).fetchall()
        self.assertEqual({row["status"]: row["count"] for row in status}, {"sent": 2})

    def test_ordinary_bot_messages_are_counted_as_successful_or_failed(self):
        self.bot._send_bot_message(11111, "پیام عادی آزمایشی")
        self.api.send_error = RuntimeError("network unavailable")
        with self.assertRaisesRegex(RuntimeError, "network unavailable"):
            self.bot._send_bot_message(11111, "پیام ناموفق آزمایشی")

        stats = self.db.get_delivery_statistics()
        self.assertEqual(stats["categories"]["bot"]["sent"], 1)
        self.assertEqual(stats["categories"]["bot"]["failed"], 1)
        self.assertEqual(stats["categories"]["bot"]["today_sent"], 1)
        self.assertEqual(stats["categories"]["bot"]["today_failed"], 1)

    def test_delivery_statistics_are_split_by_source_and_tehran_day(self):
        user_ids = (70101, 70102, 70103, 70104, 70105, 70106, 70107, 70108)
        for user_id in user_ids:
            self.db.upsert_user(user_id=user_id, chat_id=user_id)

        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        old = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat(timespec="seconds")
        with self.db.connect() as con:
            codal_sent = con.execute(
                """INSERT INTO user_bot_messages
                   (source,external_id,ins_code,symbol,title,created_at)
                   VALUES('codal','stats-codal-sent','c1','نماد','کدال موفق',?)""",
                (now,),
            ).lastrowid
            codal_failed = con.execute(
                """INSERT INTO user_bot_messages
                   (source,external_id,ins_code,symbol,title,created_at)
                   VALUES('codal','stats-codal-failed','c1','نماد','کدال ناموفق',?)""",
                (now,),
            ).lastrowid
            observer_sent = con.execute(
                """INSERT INTO user_bot_messages
                   (source,external_id,ins_code,symbol,title,created_at)
                   VALUES('tsetmc','stats-observer-sent','t1','نماد','ناظر موفق',?)""",
                (old,),
            ).lastrowid
            observer_failed = con.execute(
                """INSERT INTO user_bot_messages
                   (source,external_id,ins_code,symbol,title,created_at)
                   VALUES('tsetmc','stats-observer-failed','t1','نماد','ناظر ناموفق',?)""",
                (old,),
            ).lastrowid
            observer_pending = con.execute(
                """INSERT INTO user_bot_messages
                   (source,external_id,ins_code,symbol,title,created_at)
                   VALUES('tsetmc','stats-observer-pending','t1','نماد','ناظر در صف',?)""",
                (now,),
            ).lastrowid
            state_sent = con.execute(
                """INSERT INTO user_bot_messages
                   (source,external_id,ins_code,symbol,title,created_at)
                   VALUES('tsetmc','state-change:123456','t1','نماد','تغییر وضعیت موفق',?)""",
                (now,),
            ).lastrowid
            state_failed = con.execute(
                """INSERT INTO user_bot_messages
                   (source,external_id,ins_code,symbol,title,created_at)
                   VALUES('tsetmc','state-change:123457','t1','نماد','تغییر وضعیت ناموفق',?)""",
                (now,),
            ).lastrowid
            state_pending = con.execute(
                """INSERT INTO user_bot_messages
                   (source,external_id,ins_code,symbol,title,created_at)
                   VALUES('tsetmc','state-change:123458','t1','نماد','تغییر وضعیت در صف',?)""",
                (now,),
            ).lastrowid
            con.executemany(
                """INSERT INTO user_bot_deliveries
                   (message_id,telegram_user_id,status,sent_at,failed_at)
                   VALUES(?,?,?,?,?)""",
                [
                    (codal_sent, user_ids[0], "sent", now, ""),
                    (codal_failed, user_ids[1], "failed", "", now),
                    (observer_sent, user_ids[2], "sent", old, ""),
                    (observer_failed, user_ids[3], "failed", "", old),
                    (observer_pending, user_ids[4], "pending", "", ""),
                    (state_sent, user_ids[5], "sent", now, ""),
                    (state_failed, user_ids[6], "failed", "", now),
                    (state_pending, user_ids[7], "pending", "", ""),
                ],
            )

        self.db.record_bot_send(status="sent")
        self.db.record_bot_send(status="failed", error_type="RuntimeError")
        stats = self.db.get_delivery_statistics()

        self.assertEqual(
            stats["categories"]["codal"],
            {
                "sent": 1, "failed": 1, "pending": 0,
                "today_sent": 1, "today_failed": 1,
            },
        )
        self.assertEqual(
            stats["categories"]["tsetmc"],
            {
                "sent": 1, "failed": 1, "pending": 1,
                "today_sent": 0, "today_failed": 0,
            },
        )
        self.assertEqual(
            stats["categories"]["tsetmc_state"],
            {
                "sent": 1, "failed": 1, "pending": 1,
                "today_sent": 1, "today_failed": 1,
            },
        )
        self.assertEqual(
            stats["categories"]["bot"],
            {
                "sent": 1, "failed": 1, "pending": 0,
                "today_sent": 1, "today_failed": 1,
            },
        )
        self.assertEqual(
            stats["total"],
            {
                "sent": 4, "failed": 4, "pending": 2,
                "today_sent": 3, "today_failed": 3,
            },
        )

    def test_final_delivery_failure_records_failure_timestamp(self):
        self.db.upsert_user(user_id=71234, chat_id=71234)
        with self.db.connect() as con:
            message_id = con.execute(
                """INSERT INTO user_bot_messages
                   (source,external_id,ins_code,symbol,title,created_at)
                   VALUES('codal','stats-final-failure','c1','نماد','ناموفق نهایی',?)""",
                (datetime.now(timezone.utc).isoformat(timespec="seconds"),),
            ).lastrowid
            delivery_id = con.execute(
                """INSERT INTO user_bot_deliveries(message_id,telegram_user_id,status)
                   VALUES(?,?,'pending')""",
                (message_id, 71234),
            ).lastrowid

        result = self.db.retry_delivery(
            delivery_id=delivery_id,
            error="permanent Telegram rejection",
            delay_seconds=1,
            max_attempts=1,
        )
        self.assertEqual(result, "failed")
        with self.db.connect() as con:
            row = con.execute(
                "SELECT status,failed_at FROM user_bot_deliveries WHERE id=?",
                (delivery_id,),
            ).fetchone()
        self.assertEqual(row["status"], "failed")
        self.assertTrue(row["failed_at"])

    def test_dispatch_uses_separate_delivery_api_for_membership_and_send(self):
        delivery_api = FakeTelegramAPI()
        bot = UserBot(
            self.config, self.db, self.api, delivery_api=delivery_api
        )
        user_id = 43434
        self.db.upsert_user(user_id=user_id, chat_id=user_id)
        self.db.add_symbol(user_id=user_id, ins_code="ins-delivery", symbol="نماد")
        self.db.enqueue_market_message(
            source="tsetmc",
            external_id="separate-delivery-api",
            ins_code="ins-delivery",
            symbol="نماد",
            title="آزمایش کلاینت مستقل ارسال",
            published_epoch=time.time() + 10,
        )

        summary = bot.dispatch_pending()

        self.assertEqual(summary["sent"], 1)
        self.assertEqual(self.api.member_calls, [])
        self.assertEqual(
            delivery_api.member_calls,
            [("@required_channel", user_id)],
        )
        self.assertEqual(self.api.messages, [])
        self.assertEqual(len(delivery_api.messages), 1)

    def test_dispatch_skips_delivery_when_channel_membership_is_not_valid(self):
        self.api.member = {"status": "left"}
        self.db.upsert_user(user_id=44444, chat_id=44444)
        self.db.add_symbol(user_id=44444, ins_code="ins-c", symbol="شستا")
        self.db.enqueue_market_message(
            source="tsetmc",
            external_id="observer-left",
            ins_code="ins-c",
            symbol="شستا",
            title="پیام برای عضو خارج‌شده",
            published_epoch=time.time() + 10,
        )
        summary = self.bot.dispatch_pending()
        self.assertEqual(summary["skipped"], 1)
        self.assertEqual(self.api.messages, [])
        with self.db.connect() as con:
            status = con.execute("SELECT status FROM user_bot_deliveries").fetchone()["status"]
        self.assertEqual(status, "skipped")

    def test_dispatch_retries_rate_limited_telegram_delivery(self):
        self.db.upsert_user(user_id=55555, chat_id=55555)
        self.db.add_symbol(user_id=55555, ins_code="ins-d", symbol="نماد")
        self.db.record_membership(
            user_id=55555,
            channel_id="@required_channel",
            member_status="member",
            is_member=True,
            valid_until=__import__("time").time() + 300,
        )
        self.db.enqueue_market_message(
            source="codal",
            external_id="codal-429",
            ins_code="ins-d",
            symbol="نماد",
            title="تست محدودیت نرخ",
            published_epoch=time.time() + 10,
        )
        self.api.send_error = TelegramAPIError(429, "Too Many Requests", retry_after=15)
        summary = self.bot.dispatch_pending()
        self.assertEqual(summary["retrying"], 1)
        with self.db.connect() as con:
            row = con.execute("SELECT status,attempts,next_attempt FROM user_bot_deliveries").fetchone()
        self.assertEqual(row["status"], "pending")
        self.assertEqual(row["attempts"], 1)
        self.assertGreaterEqual(row["next_attempt"], __import__("time").time() + 14)

    def test_tsetmc_collector_baselines_then_enqueues_only_new_messages(self):
        self.db.upsert_user(user_id=66666, chat_id=66666)
        self.db.add_symbol(user_id=66666, ins_code="ins-tse", symbol="فولاد")
        session = FakeMarketSession()
        old_time = future_market_time(-4 * 24 * 60 * 60)
        first_time = future_market_time(90)
        second_time = first_time + timedelta(seconds=10)
        session.tsetmc_messages = [
            {
                "tseMsgIdn": "tse-old",
                "dEven": old_time.strftime("%Y%m%d"),
                "hEven": old_time.strftime("%H%M%S"),
                "tseTitle": "پیام تاریخی",
                "tseDesc": "متن تاریخی",
            },
            {
                "tseMsgIdn": "tse-1",
                "dEven": first_time.strftime("%Y%m%d"),
                "hEven": first_time.strftime("%H%M%S"),
                "tseTitle": "پیام تازه در اسکن اولیه",
                "tseDesc": "متن تازه",
            },
        ]
        collector = UserMarketCollector(self.db, session=session, tsetmc_pause_seconds=0)
        baseline = collector.poll_tsetmc_symbol({"ins_code": "ins-tse", "symbol": "فولاد"})
        self.assertTrue(baseline["baseline"])
        self.assertEqual(baseline["new_messages"], 1)
        self.assertEqual(baseline["deliveries_queued"], 1)
        self.assertEqual(
            [item["title"] for item in self.db.get_pending_deliveries()],
            ["پیام تازه در اسکن اولیه"],
        )

        session.tsetmc_messages.append({
            "tseMsgIdn": "tse-2",
            "dEven": second_time.strftime("%Y%m%d"),
            "hEven": second_time.strftime("%H%M%S"),
            "tseTitle": "پیام جدید",
            "tseDesc": "متن جدید",
        })
        result = collector.poll_tsetmc_symbol({"ins_code": "ins-tse", "symbol": "فولاد"})
        self.assertEqual(result["new_messages"], 1)
        self.assertEqual(result["deliveries_queued"], 1)
        self.assertEqual(
            [item["title"] for item in self.db.get_pending_deliveries()],
            ["پیام تازه در اسکن اولیه", "پیام جدید"],
        )

    def test_tsetmc_collector_recovers_recent_notices_already_in_cursor(self):
        user_id = 66669
        ins_code = "ins-tse-recover"
        self.db.upsert_user(user_id=user_id, chat_id=user_id)
        self.db.add_symbol(user_id=user_id, ins_code=ins_code, symbol="خودرو")

        first_time = future_market_time(90)
        missed_time = first_time + timedelta(seconds=10)
        first_notice = {
            "tseMsgIdn": "tse-first-stored",
            "dEven": first_time.strftime("%Y%m%d"),
            "hEven": first_time.strftime("%H%M%S"),
            "tseTitle": "پیام ثبت‌شده",
            "tseDesc": "متن اول",
        }
        missed_notice = {
            "tseMsgIdn": "tse-seen-but-not-stored",
            "dEven": missed_time.strftime("%Y%m%d"),
            "hEven": missed_time.strftime("%H%M%S"),
            "tseTitle": "پیام جاافتاده",
            "tseDesc": "متن دوم",
        }
        session = FakeMarketSession()
        session.tsetmc_messages = [first_notice]
        collector = UserMarketCollector(
            self.db, session=session, tsetmc_pause_seconds=0
        )

        baseline = collector.poll_tsetmc_symbol({
            "ins_code": ins_code, "symbol": "خودرو"
        })
        self.assertTrue(baseline["baseline"])
        self.assertEqual(baseline["deliveries_queued"], 1)

        # Reproduce the old cursor behavior: an ID is marked seen even though
        # no durable message row exists for it.
        session.tsetmc_messages.append(missed_notice)
        self.db.set_state(
            f"tsetmc_seen_{ins_code}",
            ["tse-first-stored", "tse-seen-but-not-stored"],
        )
        recovered = collector.poll_tsetmc_symbol({
            "ins_code": ins_code, "symbol": "خودرو"
        })
        self.assertEqual(recovered["new_messages"], 1)
        self.assertEqual(recovered["deliveries_queued"], 1)
        self.assertEqual(
            {item["title"] for item in self.db.get_pending_deliveries(limit=10)},
            {"پیام ثبت‌شده", "پیام جاافتاده"},
        )

    def test_tsetmc_collector_deduplicates_and_orders_only_new_messages(self):
        self.db.upsert_user(user_id=66667, chat_id=66667)
        self.db.add_symbol(user_id=66667, ins_code="ins-tse-order", symbol="فولاد")

        session = FakeMarketSession()
        baseline_time = future_market_time(-4 * 24 * 60 * 60)
        baseline_message = {
            "tseMsgIdn": "tse-existing",
            "dEven": baseline_time.strftime("%Y%m%d"),
            "hEven": baseline_time.strftime("%H%M%S"),
            "tseTitle": "پیام پایه",
            "tseDesc": "متن",
        }
        session.tsetmc_messages = [baseline_message]
        collector = UserMarketCollector(
            self.db, session=session, tsetmc_pause_seconds=0
        )
        baseline = collector.poll_tsetmc_symbol({
            "ins_code": "ins-tse-order", "symbol": "فولاد"
        })
        self.assertTrue(baseline["baseline"])

        older_new_time = future_market_time(60)
        newer_new_time = older_new_time + timedelta(seconds=5)
        older_new = {
            "tseMsgIdn": "tse-new-older",
            "dEven": older_new_time.strftime("%Y%m%d"),
            "hEven": older_new_time.strftime("%H%M%S"),
            "tseTitle": "پیام جدید قدیمی‌تر",
            "tseDesc": "متن",
        }
        newer_new = {
            "tseMsgIdn": "tse-new-newer",
            "dEven": newer_new_time.strftime("%Y%m%d"),
            "hEven": newer_new_time.strftime("%H%M%S"),
            "tseTitle": "پیام جدید تازه‌تر",
            "tseDesc": "متن",
        }
        # The API response order is deliberately mixed, and one row is repeated.
        session.tsetmc_messages = [
            newer_new,
            baseline_message,
            older_new,
            newer_new,
        ]
        result = collector.poll_tsetmc_symbol({
            "ins_code": "ins-tse-order", "symbol": "فولاد"
        })
        self.assertEqual(result["new_messages"], 2)
        pending = self.db.get_pending_deliveries(limit=10)
        self.assertEqual(
            [item["title"] for item in pending],
            ["پیام جدید قدیمی‌تر", "پیام جدید تازه‌تر"],
        )

    def test_tsetmc_global_flow_uses_one_request_and_routes_multi_symbol_notices(self):
        # One user follows both underlying stocks; delivery must be unique per
        # user even when both symbols occur in one supervisor notice.
        self.db.upsert_user(user_id=66711, chat_id=66711)
        self.db.add_symbol(user_id=66711, ins_code="ins-folad", symbol="فولاد")
        self.db.add_symbol(user_id=66711, ins_code="ins-tasi-a", symbol="تاصیکو")

        self.db.upsert_user(user_id=66712, chat_id=66712)
        self.db.add_symbol(user_id=66712, ins_code="ins-tasi-b", symbol="تاصیکو")

        self.db.upsert_user(user_id=66713, chat_id=66713)
        self.db.add_symbol(user_id=66713, ins_code="ins-folad", symbol="فولاد")

        # غفارس and غفارس07 are different tickers. The optional suffix "1"
        # must not make the base symbol match a two-digit suffix such as 07.
        self.db.upsert_user(user_id=66714, chat_id=66714)
        self.db.add_symbol(user_id=66714, ins_code="ins-ghafars", symbol="غفارس")
        self.db.upsert_user(user_id=66715, chat_id=66715)
        self.db.add_symbol(user_id=66715, ins_code="ins-ghafars07", symbol="غفارس07")

        first_time = future_market_time(60)
        second_time = first_time + timedelta(seconds=5)
        third_time = second_time + timedelta(seconds=5)

        first_notice = {
            "tseMsgIdn": "global-multi",
            "dEven": first_time.strftime("%Y%m%d"),
            "hEven": first_time.strftime("%H%M%S"),
            "tseTitle": "عدم تاييد معاملات قرارداد اختيار معامله (ضفلا1013)",
            "tseDesc": "شرکت فولاد (فولاد) و سرمايه‌گذاری صدر تامين (تاصيكو)",
        }
        second_notice = {
            "tseMsgIdn": "global-suffix-one",
            "dEven": second_time.strftime("%Y%m%d"),
            "hEven": second_time.strftime("%H%M%S"),
            "tseTitle": "توقف نماد معاملاتی (فولاد1)",
            "tseDesc": "",
        }
        third_notice = {
            "tseMsgIdn": "global-suffix-07",
            "dEven": third_time.strftime("%Y%m%d"),
            "hEven": third_time.strftime("%H%M%S"),
            "tseTitle": "مرابحه شيرپگاه فارس (غفارس07)",
            "tseDesc": "",
        }

        # Simulate the old collector having saved the first notice against just
        # فولاد. The global poll must enrich that row with تاصیکو subscribers.
        inserted, initial_deliveries = self.db.enqueue_market_message(
            source="tsetmc",
            external_id="global-multi",
            ins_code="ins-folad",
            symbol="فولاد",
            title=first_notice["tseTitle"],
            body=first_notice["tseDesc"],
            published_at=jalali_market_time(first_time),
            published_epoch=first_time.timestamp(),
        )
        self.assertTrue(inserted)
        self.assertEqual(initial_deliveries, 2)

        session = FakeMarketSession()
        session.tsetmc_flow_messages = [first_notice, second_notice, third_notice]
        collector = UserMarketCollector(
            self.db, session=session, tsetmc_pause_seconds=0
        )

        first = collector.poll_tsetmc()
        self.assertEqual(first["symbols"], 4)
        self.assertEqual(first["messages_seen"], 3)
        self.assertEqual(first["messages_matched"], 3)
        self.assertEqual(first["multi_symbol_messages"], 1)
        self.assertEqual(first["new_messages"], 2)
        self.assertEqual(first["deliveries_queued"], 4)
        self.assertEqual(len(session.calls), 1)
        self.assertTrue(session.calls[0][0].endswith("/Msg/GetMsgByFlow/0/300"))
        self.assertFalse(any("/Msg/GetMsgByInsCode/" in url for url, _ in session.calls))

        pending = self.db.get_pending_deliveries(limit=20)
        self.assertEqual(len(pending), 6)
        recipients_by_title = {}
        for delivery in pending:
            recipients_by_title.setdefault(delivery["title"], set()).add(
                delivery["telegram_user_id"]
            )
        self.assertEqual(
            recipients_by_title[first_notice["tseTitle"]],
            {66711, 66712, 66713},
        )
        self.assertEqual(
            recipients_by_title[second_notice["tseTitle"]],
            {66711, 66713},
        )
        self.assertEqual(
            recipients_by_title[third_notice["tseTitle"]],
            {66715},
        )
        with self.db.connect() as con:
            stored_symbol = con.execute(
                "SELECT symbol FROM user_bot_messages WHERE source='tsetmc' AND symbol='فولاد، تاصیکو'"
            ).fetchone()["symbol"]
        self.assertEqual(set(stored_symbol.split("، ")), {"فولاد", "تاصیکو"})

        # A committed cursor is the successful poll boundary. Existing recent
        # notices must not be rescanned on every 45-second poll: message and
        # recipient rows are committed atomically, and interrupted cycles leave
        # the previous cursor unchanged so new IDs are retried.
        second = collector.poll_tsetmc()
        self.assertEqual(second["messages_seen"], 3)
        self.assertEqual(second["messages_matched"], 0)
        self.assertEqual(second["new_messages"], 0)
        self.assertEqual(second["deliveries_queued"], 0)
        self.assertEqual(len(session.calls), 2)
        self.assertEqual(len(self.db.get_pending_deliveries(limit=20)), 6)

    def test_brsapi_observer_feed_uses_global_ticker_routing_and_jalali_fields(self):
        import jdatetime

        # A subscriber follows two securities named in one notice; another
        # follows only the second. The global feed must enqueue once per user.
        self.db.upsert_user(user_id=66801, chat_id=66801)
        self.db.add_symbol(user_id=66801, ins_code="ins-brs-folad", symbol="فولاد")
        self.db.add_symbol(user_id=66801, ins_code="ins-brs-tasi-a", symbol="تاصیکو")
        self.db.upsert_user(user_id=66802, chat_id=66802)
        self.db.add_symbol(user_id=66802, ins_code="ins-brs-tasi-b", symbol="تاصیکو")
        self.db.upsert_user(user_id=66803, chat_id=66803)
        self.db.add_symbol(user_id=66803, ins_code="ins-brs-folad-b", symbol="فولاد")

        published = future_market_time(60)
        jalali = jdatetime.datetime.fromgregorian(datetime=published)
        notice = {
            "id": 288658,
            "date": jalali.strftime("%Y-%m-%d"),
            "time": jalali.strftime("%H:%M:%S"),
            "title": "توقف نماد معاملاتی (فولاد1)",
            "message": "اطلاعیه مرتبط با شرکت (تاصیکو)",
        }

        class ObserverSession(FakeMarketSession):
            def get(self, url, **kwargs):
                if url == BRsAPI_OBSERVER_URL:
                    self.calls.append((url, kwargs))
                    return FakeResponse([notice])
                return super().get(url, **kwargs)

        config_path = self.root / "brsapi-observer.json"
        save_api_provider_settings(
            config_path,
            codal_order=list(CODAL_PROVIDER_IDS),
            codal_enabled=["codal_search"],
            brsapi_observer_api_key="observer-test-key-123456",
        )
        session = ObserverSession()
        collector = UserMarketCollector(
            self.db,
            session=session,
            api_providers_config_path=str(config_path),
            api_providers_gate_path=str(self.root / "brsapi-observer.lock"),
            tsetmc_pause_seconds=0,
        )

        first = collector.poll_tsetmc()
        self.assertEqual(first["provider"], "brsapi_observer")
        self.assertEqual(first["messages_seen"], 1)
        self.assertEqual(first["messages_matched"], 1)
        self.assertEqual(first["new_messages"], 1)
        self.assertEqual(first["deliveries_queued"], 3)
        self.assertEqual(len(session.calls), 1)
        self.assertEqual(session.calls[0][0], BRsAPI_OBSERVER_URL)
        self.assertEqual(
            session.calls[0][1]["params"], {"key": "observer-test-key-123456"}
        )
        self.assertEqual(session.calls[0][1]["timeout"], (5, 25))
        self.assertFalse(any("/Msg/GetMsgByFlow/" in url for url, _ in session.calls))
        self.assertFalse(any("/Msg/GetMsgByInsCode/" in url for url, _ in session.calls))

        pending = self.db.get_pending_deliveries(limit=10)
        self.assertEqual(
            {row["telegram_user_id"] for row in pending},
            {66801, 66802, 66803},
        )
        self.assertEqual(
            {row["title"] for row in pending},
            {"توقف نماد معاملاتی (فولاد1)"},
        )

        second = collector.poll_tsetmc()
        self.assertEqual(second["new_messages"], 0)
        self.assertEqual(second["deliveries_queued"], 0)
        self.assertEqual(len(self.db.get_pending_deliveries(limit=10)), 3)
        self.assertEqual(len(session.calls), 2)

    def test_global_tsetmc_content_lookup_index_exists(self):
        with self.db.connect() as con:
            indexes = {
                row["name"] for row in con.execute(
                    "PRAGMA index_list(user_bot_messages)"
                )
            }
        self.assertIn("idx_user_bot_tsetmc_global_content_lookup", indexes)

    def test_tsetmc_state_changes_are_incremental_and_deduplicated(self):
        user_id = 66701
        ins_code = "ins-state-change"
        self.db.upsert_user(user_id=user_id, chat_id=user_id)
        self.db.add_symbol(user_id=user_id, ins_code=ins_code, symbol="خساپا")

        session = FakeMarketSession()
        baseline_time = future_market_time(30)
        baseline_row = {
            "idn": 100,
            "dEven": baseline_time.strftime("%Y%m%d"),
            "hEven": int(baseline_time.strftime("%H%M%S")),
            "insCode": ins_code,
            "lVal18AFC": "خساپا",
            "cEtaval": "A ",
            "cEtavalTitle": "مجاز",
            "underSupervision": 0,
        }
        session.tsetmc_state_changes = [baseline_row]
        collector = UserMarketCollector(
            self.db, session=session, tsetmc_pause_seconds=0
        )

        # The observer worker never touches the instrument-state endpoint.
        observer_cycle = collector.poll_tsetmc()
        self.assertEqual(observer_cycle["symbols"], 1)
        self.assertEqual(
            sum("/MarketData/GetInstrumentStateTop/" in url for url, _ in session.calls),
            0,
        )

        # The dedicated state worker's first poll seeds the global cursor only.
        first = collector.poll_tsetmc_state_changes()
        self.assertTrue(first["state_baseline"])
        self.assertEqual(first["state_messages_new"], 0)
        self.assertEqual(self.db.get_pending_deliveries(), [])

        changed_at = future_market_time(90)
        changed_row = {
            "idn": 101,
            "dEven": changed_at.strftime("%Y%m%d"),
            "hEven": int(changed_at.strftime("%H%M%S")),
            "insCode": ins_code,
            "lVal18AFC": "خساپا",
            "cEtaval": "I ",
            "cEtavalTitle": "ممنوع",
            "underSupervision": 1,
        }
        unrelated_row = {
            **changed_row,
            "idn": 102,
            "insCode": "not-subscribed",
            "lVal18AFC": "نماد دیگر",
        }
        session.tsetmc_state_changes = [
            unrelated_row, changed_row, baseline_row
        ]

        second = collector.poll_tsetmc_state_changes()
        self.assertEqual(second["state_rows_new"], 2)
        self.assertEqual(second["state_messages_new"], 1)
        self.assertEqual(second["state_deliveries_queued"], 1)
        pending = self.db.get_pending_deliveries(limit=10)
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["title"], "تغییر وضعیت نماد خساپا")
        self.assertIn("ممنوع", pending[0]["body"])
        self.assertIn("تحت نظارت", pending[0]["body"])

        # Repeated delivery of the same top rows does not enqueue a duplicate.
        third = collector.poll_tsetmc_state_changes()
        self.assertEqual(third["state_messages_new"], 0)
        self.assertEqual(third["state_deliveries_queued"], 0)
        self.assertEqual(len(self.db.get_pending_deliveries(limit=10)), 1)

        state_requests = [
            kwargs for url, kwargs in session.calls
            if "/MarketData/GetInstrumentStateTop/" in url
        ]
        self.assertEqual(len(state_requests), 3)
        self.assertTrue(
            all(kwargs.get("timeout") == (3.05, 12.0) for kwargs in state_requests)
        )

    def test_tsetmc_state_worker_rebaselines_malformed_cursor_without_history(self):
        user_id = 66702
        ins_code = "ins-state-malformed-cursor"
        self.db.upsert_user(user_id=user_id, chat_id=user_id)
        self.db.add_symbol(user_id=user_id, ins_code=ins_code, symbol="خودرو")

        event_time = future_market_time(30)
        row = {
            "idn": 201,
            "dEven": event_time.strftime("%Y%m%d"),
            "hEven": int(event_time.strftime("%H%M%S")),
            "insCode": ins_code,
            "lVal18AFC": "خودرو",
            "cEtavalTitle": "مجاز",
        }
        session = FakeMarketSession()
        session.tsetmc_state_changes = [row]
        self.db.set_state("tsetmc_state_seen_ids", ["not-an-id"])
        collector = UserMarketCollector(
            self.db, session=session, tsetmc_pause_seconds=0
        )

        baseline = collector.poll_tsetmc_state_changes()
        self.assertTrue(baseline["state_baseline"])
        self.assertEqual(baseline["state_messages_new"], 0)
        self.assertEqual(self.db.get_pending_deliveries(), [])

        new_time = event_time + timedelta(seconds=5)
        session.tsetmc_state_changes = [{
            **row,
            "idn": 202,
            "dEven": new_time.strftime("%Y%m%d"),
            "hEven": int(new_time.strftime("%H%M%S")),
            "cEtavalTitle": "ممنوع",
        }]
        fresh = collector.poll_tsetmc_state_changes()
        self.assertEqual(fresh["state_messages_new"], 1)
        self.assertEqual(len(self.db.get_pending_deliveries()), 1)

    def test_tsetmc_large_history_cursor_and_existing_messages_are_batched(self):
        import json
        import sqlite3

        ins_code = "ins-tse-large-history"
        external_ids = [f"large-history-{index}" for index in range(5205)]
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        old_epoch = time.time() - 10 * 24 * 60 * 60

        # Model the deployed state: the old cursor kept only 5,000 IDs, while
        # all 5,205 source notices were already present in the durable message DB.
        with self.db.connect() as con:
            con.executemany(
                """INSERT INTO user_bot_messages
                   (source,external_id,ins_code,symbol,title,body,published_at,url,
                    published_epoch,created_at)
                   VALUES('tsetmc',?,?,?,'old notice','','','',?,?)""",
                [
                    (external_id, ins_code, "سفار", old_epoch, now)
                    for external_id in external_ids
                ],
            )
        self.db.set_state(f"tsetmc_seen_{ins_code}", external_ids[:5000])

        session = FakeMarketSession()
        session.tsetmc_messages = [{"tseMsgIdn": value} for value in external_ids]
        collector = UserMarketCollector(
            self.db, session=session, tsetmc_pause_seconds=0
        )

        first = collector.poll_tsetmc_symbol({
            "ins_code": ins_code, "symbol": "سفار"
        })
        self.assertEqual(first["new_messages"], 0)
        self.assertEqual(first["already_stored_skipped"], 205)
        cursor = self.db.get_state(f"tsetmc_seen_{ins_code}")
        self.assertEqual(len(cursor), 5205)
        self.assertEqual(cursor, external_ids)

        # The next identical full-history response must not be reprocessed.
        second = collector.poll_tsetmc_symbol({
            "ins_code": ins_code, "symbol": "سفار"
        })
        self.assertEqual(second["new_messages"], 0)
        self.assertEqual(second["already_stored_skipped"], 0)
        self.assertEqual(len(self.db.get_state(f"tsetmc_seen_{ins_code}")), 5205)

        with self.db.connect() as con:
            stored = con.execute(
                "SELECT COUNT(*) FROM user_bot_messages WHERE source='tsetmc' AND ins_code=?",
                (ins_code,),
            ).fetchone()[0]
        self.assertEqual(stored, 5205)

    def test_tsetmc_success_logs_are_aggregated_by_cycle(self):
        import json

        self.db.upsert_user(user_id=66668, chat_id=66668)
        self.db.add_symbol(user_id=66668, ins_code="ins-tse-log", symbol="نماد")
        point = future_market_time(60)
        session = FakeMarketSession()
        session.tsetmc_messages = [{
            "tseMsgIdn": "tse-log-baseline",
            "dEven": point.strftime("%Y%m%d"),
            "hEven": point.strftime("%H%M%S"),
            "tseTitle": "پیام پایه",
        }]
        collector = UserMarketCollector(
            self.db, session=session, tsetmc_pause_seconds=0
        )

        result = collector.poll_tsetmc()
        self.assertEqual(result["symbols"], 1)
        with self.db.connect() as con:
            cycle_count = con.execute(
                """SELECT COUNT(*) FROM user_bot_logs
                   WHERE component='tsetmc_collector'
                     AND event='poll_cycle_completed'"""
            ).fetchone()[0]
            symbol_success_count = con.execute(
                """SELECT COUNT(*) FROM user_bot_logs
                   WHERE component='tsetmc_collector'
                     AND event='symbol_poll_completed'"""
            ).fetchone()[0]
            cycle_details = con.execute(
                """SELECT details_json FROM user_bot_logs
                   WHERE component='tsetmc_collector'
                     AND event='poll_cycle_completed'
                   ORDER BY id DESC LIMIT 1"""
            ).fetchone()["details_json"]
        self.assertEqual(cycle_count, 1)
        self.assertEqual(symbol_success_count, 0)
        self.assertNotIn("state_change_errors", json.loads(cycle_details))

    def test_codal_rate_limit_stops_the_cycle_and_records_cooldown(self):
        for user_id, symbol in ((77101, "نماد۱"), (77102, "نماد۲"), (77103, "نماد۳")):
            self.db.upsert_user(user_id=user_id, chat_id=user_id)
            self.db.add_symbol(
                user_id=user_id,
                ins_code=f"ins-{user_id}",
                symbol=symbol,
            )

        class RateLimitedSession:
            def __init__(self):
                self.calls = 0

            def get(self, url, **kwargs):
                self.calls += 1
                response = FakeResponse({"message": "rate limited"}, status_code=429)
                response.headers["Retry-After"] = "300"
                return response

        session = RateLimitedSession()
        collector = UserMarketCollector(
            self.db,
            session=session,
            tsetmc_pause_seconds=0,
            codal_pause_seconds=1,
        )

        result = collector.poll_codal()
        self.assertTrue(result["rate_limited"])
        self.assertEqual(result["cooldown_seconds"], 300)
        self.assertEqual(result["symbols_skipped_rate_limit"], 2)
        self.assertEqual(result["errors"], 0)
        self.assertEqual(session.calls, 1)

        # A following cycle must honor the in-memory cooldown without another
        # HTTP request, and the logs must distinguish it from a new HTTP 429.
        second = collector.poll_codal()
        self.assertTrue(second["rate_limited"])
        self.assertEqual(second["symbols_skipped_rate_limit"], 3)
        self.assertTrue(second["cooldown_seconds"] > 0)
        self.assertEqual(session.calls, 1)

        with self.db.connect() as con:
            events = con.execute(
                """SELECT result,details_json FROM user_bot_logs
                   WHERE component='codal_collector'
                     AND event='rate_limit_cooldown'
                   ORDER BY id"""
            ).fetchall()
        self.assertEqual(len(events), 2)
        import json
        first_details = json.loads(events[0]["details_json"])
        second_details = json.loads(events[1]["details_json"])
        self.assertEqual(first_details["http_status"], 429)
        self.assertEqual(first_details["retry_after_header"], "300")
        self.assertEqual(first_details["retry_after_seconds"], 300)
        self.assertFalse(first_details["cooldown_already_active"])
        self.assertIsNone(second_details["http_status"])
        self.assertTrue(second_details["cooldown_already_active"])

    def test_codal_rate_limit_fallback_only_retries_failed_and_unscanned_symbols(self):
        for user_id, symbol in enumerate(("A", "B", "C", "D"), start=77111):
            self.db.upsert_user(user_id=user_id, chat_id=user_id)
            self.db.add_symbol(
                user_id=user_id,
                ins_code=f"ins-{symbol}",
                symbol=symbol,
            )

        class RateLimitedAfterTwoSession(FakeMarketSession):
            def __init__(self):
                super().__init__()
                self.codal_symbols = []
                self.prepared_ins_codes = []

            def get(self, url, **kwargs):
                import requests

                self.calls.append((url, kwargs))
                if "search.codal.ir" in url:
                    symbol = kwargs["params"]["Symbol"]
                    self.codal_symbols.append(symbol)
                    if symbol == "A":
                        raise requests.ConnectionError("temporary connection failure")
                    if symbol == "C":
                        return FakeResponse({"message": "rate limited"}, status_code=429)
                    return FakeResponse({"Letters": [], "Total": "0"})
                if "GetPreparedDataByInsCode/" in url:
                    ins_code = url.rstrip("/").split("/")[-1]
                    self.prepared_ins_codes.append(ins_code)
                    return FakeResponse({"preparedData": []})
                raise AssertionError(f"Unexpected market-data URL: {url}")

        session = RateLimitedAfterTwoSession()
        collector = UserMarketCollector(
            self.db,
            session=session,
            tsetmc_pause_seconds=0,
            codal_pause_seconds=1,
        )

        result = collector.poll_codal_with_fallback()

        # A had a transient network failure, B completed successfully, C hit
        # HTTP 429, and D was not scanned. Retry A, C, and D, but not B.
        self.assertEqual(session.codal_symbols, ["A", "B", "C"])
        self.assertEqual(session.prepared_ins_codes, ["ins-A", "ins-C", "ins-D"])
        self.assertEqual(result["failed_symbols"], ["A", "C", "D"])
        self.assertEqual(result["fallback_symbols"], 3)
        self.assertEqual(result["fallback_errors"], 0)

    def test_codal_rate_limit_uses_one_hour_fallback_and_persists_across_restart(self):
        class RateLimitedSession:
            def __init__(self):
                self.calls = 0

            def get(self, url, **kwargs):
                self.calls += 1
                return FakeResponse({"message": "rate limited"}, status_code=429)

        first_session = RateLimitedSession()
        collector = UserMarketCollector(
            self.db,
            session=first_session,
            tsetmc_pause_seconds=0,
            codal_pause_seconds=1,
        )

        with self.assertRaises(CodalRateLimitError) as raised:
            collector._codal_search("فولاد")

        error = raised.exception
        self.assertEqual(error.cooldown_seconds, 3600)
        self.assertIsNone(error.retry_after_header)
        self.assertEqual(error.retry_after_seconds, 3600)
        self.assertFalse(error.already_active)
        self.assertEqual(first_session.calls, 1)

        # A newly constructed collector (e.g. after a service restart) must
        # honor the persisted cooldown and must not make another HTTP request.
        second_session = RateLimitedSession()
        restarted_collector = UserMarketCollector(
            self.db,
            session=second_session,
            tsetmc_pause_seconds=0,
            codal_pause_seconds=1,
        )
        with self.assertRaises(CodalRateLimitError) as restarted:
            restarted_collector._codal_search("فولاد")

        self.assertTrue(restarted.exception.already_active)
        self.assertGreaterEqual(restarted.exception.cooldown_seconds, 3598)
        self.assertEqual(second_session.calls, 0)
        state = self.db.get_state("codal_rate_limit_state", {})
        self.assertEqual(state["retry_after_seconds"], 3600)
        self.assertGreater(state["cooldown_until_epoch"], time.time())


    def test_codal_fallback_uses_tsetmc_by_ins_code_after_persisted_codal_cooldown(self):
        self.db.upsert_user(user_id=18181, chat_id=18181)
        self.db.add_symbol(user_id=18181, ins_code="ins-prepared", symbol="فولاد")

        self.db.set_state(
            "codal_rate_limit_state",
            {"cooldown_until_epoch": time.time() + 3600,
             "retry_after_header": None, "retry_after_seconds": 3600},
        )
        session = FakeMarketSession()
        session.prepared_by_ins_code["ins-prepared"] = [{
            "tracingNo": "prepared-old",
            "symbol": "فولاد",
            "title": "گزارش مبنا",
            "name": "شرکت آزمایشی",
            "publishDateTime_Gregorian": future_market_time(60).replace(
                tzinfo=None
            ).isoformat(timespec="seconds"),
        }]
        collector = UserMarketCollector(
            self.db, session=session, tsetmc_pause_seconds=0, codal_pause_seconds=1
        )

        baseline = collector.poll_codal_with_fallback()
        self.assertTrue(baseline["rate_limited"])
        self.assertTrue(baseline["fallback_used"])
        self.assertEqual(baseline["fallback_source"], "tsetmc_by_inscode")
        self.assertEqual(baseline["fallback_errors"], 0)
        self.assertEqual(self.db.get_pending_deliveries(), [])

        session.prepared_by_ins_code["ins-prepared"].insert(0, {
            "tracingNo": "prepared-new",
            "symbol": "فولاد",
            "title": "گزارش تازه",
            "name": "شرکت آزمایشی",
            "publishDateTime_Gregorian": future_market_time(90).replace(
                tzinfo=None
            ).isoformat(timespec="seconds"),
        })
        result = collector.poll_codal_with_fallback()
        self.assertTrue(result["fallback_used"])
        self.assertEqual(result["fallback_new_reports"], 1)
        self.assertEqual(result["fallback_deliveries_queued"], 1)
        pending = self.db.get_pending_deliveries(limit=10)
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["title"], "گزارش تازه")
        self.assertEqual(pending[0]["source"], "codal")
        self.assertIn("TracingNo=prepared-new", pending[0]["url"])

    def test_codal_fallback_uses_global_tsetmc_feed_when_by_ins_code_fails(self):
        self.db.upsert_user(user_id=19191, chat_id=19191)
        self.db.add_symbol(user_id=19191, ins_code="ins-global", symbol="خودرو")
        self.db.set_state(
            "codal_rate_limit_state",
            {"cooldown_until_epoch": time.time() + 3600,
             "retry_after_header": None, "retry_after_seconds": 3600},
        )
        session = FakeMarketSession()
        session.prepared_fail_ins_codes.add("ins-global")
        session.prepared_global_reports = [{
            "tracingNo": "global-old",
            "symbol": "خودرو",
            "title": "گزارش مبنا",
            "name": "ایران خودرو",
            "publishDateTime_Gregorian": future_market_time(60).replace(
                tzinfo=None
            ).isoformat(timespec="seconds"),
        }]
        collector = UserMarketCollector(
            self.db, session=session, tsetmc_pause_seconds=0, codal_pause_seconds=1
        )

        baseline = collector.poll_codal_with_fallback()
        self.assertEqual(
            baseline["fallback_source"], "tsetmc_by_inscode+global"
        )
        self.assertEqual(baseline["fallback_by_inscode_errors"], 1)
        self.assertEqual(baseline["fallback_errors"], 0)
        self.assertEqual(self.db.get_pending_deliveries(), [])

        session.prepared_global_reports.insert(0, {
            "tracingNo": "global-new",
            "symbol": "خودرو",
            "title": "گزارش تازه از فهرست عمومی",
            "name": "ایران خودرو",
            "publishDateTime_Gregorian": future_market_time(90).replace(
                tzinfo=None
            ).isoformat(timespec="seconds"),
        })
        result = collector.poll_codal_with_fallback()
        self.assertEqual(result["fallback_new_reports"], 1)
        self.assertEqual(result["fallback_deliveries_queued"], 1)
        pending = self.db.get_pending_deliveries(limit=10)
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["title"], "گزارش تازه از فهرست عمومی")

    def test_global_partial_baseline_suppresses_archive_on_per_symbol_recovery(self):
        self.db.upsert_user(user_id=19292, chat_id=19292)
        self.db.add_symbol(user_id=19292, ins_code="ins-global-gap", symbol="نماد")
        self.db.set_state(
            "codal_rate_limit_state",
            {"cooldown_until_epoch": time.time() + 3600,
             "retry_after_header": None, "retry_after_seconds": 3600},
        )
        session = FakeMarketSession()
        session.prepared_fail_ins_codes.add("ins-global-gap")
        # This symbol is absent from the global top-100 snapshot.
        session.prepared_global_reports = []
        collector = UserMarketCollector(
            self.db, session=session, tsetmc_pause_seconds=0, codal_pause_seconds=1
        )

        first = collector.poll_codal_with_fallback()
        self.assertEqual(first["fallback_source"], "tsetmc_by_inscode+global")
        self.assertEqual(first["fallback_errors"], 0)
        partial_since = self.db.get_state(
            "codal_partial_baseline_since_ins-global-gap", None
        )
        self.assertIsNotNone(partial_since)
        self.assertEqual(self.db.get_state("codal_seen_ins-global-gap"), [])

        # The per-symbol endpoint recovers with an older report plus a report
        # genuinely published after the incomplete global snapshot.
        session.prepared_fail_ins_codes.clear()
        local_snapshot = datetime.fromtimestamp(partial_since, TEHRAN_TZ)
        session.prepared_by_ins_code["ins-global-gap"] = [
            {
                "tracingNo": "archive-before-global-snapshot",
                "symbol": "نماد",
                "title": "گزارش آرشیوی",
                "publishDateTime_Gregorian": (
                    local_snapshot - timedelta(seconds=30)
                ).replace(tzinfo=None).isoformat(timespec="seconds"),
            },
            {
                "tracingNo": "fresh-after-global-snapshot",
                "symbol": "نماد",
                "title": "گزارش تازه",
                "publishDateTime_Gregorian": (
                    local_snapshot + timedelta(seconds=30)
                ).replace(tzinfo=None).isoformat(timespec="seconds"),
            },
        ]

        recovered = collector.poll_codal_with_fallback()
        self.assertEqual(recovered["fallback_new_reports"], 1)
        self.assertEqual(recovered["fallback_deliveries_queued"], 1)
        self.assertIsNone(
            self.db.get_state("codal_partial_baseline_since_ins-global-gap", None)
        )
        pending = self.db.get_pending_deliveries(limit=10)
        self.assertEqual([item["title"] for item in pending], ["گزارش تازه"])

    def test_codal_collector_baselines_then_enqueues_new_report(self):
        self.db.upsert_user(user_id=77777, chat_id=77777)
        self.db.add_symbol(user_id=77777, ins_code="ins-codal", symbol="فولاد")
        session = FakeMarketSession()
        first_time = future_market_time(90)
        second_time = first_time + timedelta(seconds=10)
        session.codal_reports = [{
            "TracingNo": "codal-old",
            "Symbol": "فولاد",
            "Title": "گزارش قبلی",
            "PublishDateTime": jalali_market_time(first_time),
            "CompanyName": "شرکت آزمایشی",
            "Url": "/Reports/old",
        }]
        collector = UserMarketCollector(
            self.db, session=session, tsetmc_pause_seconds=0, codal_pause_seconds=1
        )
        baseline = collector.poll_codal_symbol({"ins_code": "ins-codal", "symbol": "فولاد"})
        self.assertTrue(baseline["baseline"])
        self.assertEqual(baseline["deliveries_queued"], 0)

        session.codal_reports.append({
            "TracingNo": "codal-new",
            "Symbol": "فولاد",
            "Title": "گزارش جدید",
            "PublishDateTime": jalali_market_time(second_time),
            "CompanyName": "شرکت آزمایشی",
            "Url": "/Reports/new",
        })
        result = collector.poll_codal_symbol({"ins_code": "ins-codal", "symbol": "فولاد"})
        self.assertEqual(result["new_reports"], 1)
        self.assertEqual(result["deliveries_queued"], 1)
        pending = self.db.get_pending_deliveries()
        self.assertEqual(pending[0]["title"], "گزارش جدید")
        self.assertTrue(pending[0]["url"].startswith("https://www.codal.ir/"))

    def test_codal_collector_paginates_through_a_burst_until_seen_boundary(self):
        self.db.upsert_user(user_id=78787, chat_id=78787)
        self.db.add_symbol(user_id=78787, ins_code="ins-codal-pages", symbol="فولاد")
        session = FakeMarketSession()
        baseline_time = future_market_time(30)
        baseline_reports = [
            {
                "TracingNo": f"codal-old-{index}",
                "Symbol": "فولاد",
                "Title": f"گزارش قبلی {index}",
                "PublishDateTime": jalali_market_time(baseline_time),
                "Url": f"/Reports/old-{index}",
            }
            for index in range(20)
        ]
        session.codal_reports = baseline_reports
        collector = UserMarketCollector(
            self.db, session=session, tsetmc_pause_seconds=0, codal_pause_seconds=1
        )
        baseline = collector.poll_codal_symbol(
            {"ins_code": "ins-codal-pages", "symbol": "فولاد"}
        )
        self.assertTrue(baseline["baseline"])
        self.assertEqual(baseline["pages_read"], 1)
        self.assertEqual(baseline["deliveries_queued"], 0)

        burst_time = future_market_time(45)
        new_reports = [
            {
                "TracingNo": f"codal-new-{index}",
                "Symbol": "فولاد",
                "Title": f"گزارش تازه {index}",
                "PublishDateTime": jalali_market_time(burst_time),
                "Url": f"/Reports/new-{index}",
            }
            for index in range(25)
        ]
        session.codal_reports = new_reports + baseline_reports

        result = collector.poll_codal_symbol(
            {"ins_code": "ins-codal-pages", "symbol": "فولاد"}
        )
        self.assertEqual(result["pages_read"], 2)
        self.assertFalse(result["pagination_truncated"])
        self.assertEqual(result["new_reports"], 25)
        self.assertEqual(result["deliveries_queued"], 25)
        pending = self.db.get_pending_deliveries(limit=100)
        self.assertEqual(len(pending), 25)
        self.assertTrue(all(row["title"].startswith("گزارش تازه") for row in pending))

    def test_codal_collector_stops_at_ten_page_safety_cap(self):
        self.db.upsert_user(user_id=79797, chat_id=79797)
        self.db.add_symbol(user_id=79797, ins_code="ins-codal-cap", symbol="فولاد")
        session = FakeMarketSession()
        report_time = future_market_time(45)
        session.codal_reports = [
            {
                "TracingNo": f"codal-cap-{index}",
                "Symbol": "فولاد",
                "Title": f"اطلاعیه {index}",
                "PublishDateTime": jalali_market_time(report_time),
                "Url": f"/Reports/cap-{index}",
            }
            for index in range(205)
        ]
        collector = UserMarketCollector(
            self.db, session=session, tsetmc_pause_seconds=0, codal_pause_seconds=1
        )
        result = collector.poll_codal_symbol(
            {"ins_code": "ins-codal-cap", "symbol": "فولاد"}
        )
        self.assertTrue(result["baseline"])
        self.assertEqual(result["pages_read"], 10)
        self.assertTrue(result["pagination_truncated"])
        self.assertTrue(result["backfill_pending"])
        self.assertTrue(result["baseline_backfill"])
        self.assertEqual(result["deliveries_queued"], 0)
        self.assertEqual(self.db.get_pending_deliveries(), [])

        # The next cycle resumes page 11, marks the remaining initial records
        # as baseline, and must not emit the unscanned archive as new alerts.
        resumed = collector.poll_codal_symbol(
            {"ins_code": "ins-codal-cap", "symbol": "فولاد"}
        )
        self.assertFalse(resumed["baseline"])
        self.assertFalse(resumed["backfill_pending"])
        self.assertFalse(resumed["baseline_backfill"])
        self.assertEqual(resumed["deliveries_queued"], 0)
        self.assertEqual(self.db.get_pending_deliveries(), [])

        # A genuinely new publication after baseline completion is delivered.
        session.codal_reports.insert(0, {
            "TracingNo": "codal-cap-after-baseline",
            "Symbol": "فولاد",
            "Title": "اطلاعیه تازه پس از baseline",
            "PublishDateTime": jalali_market_time(future_market_time(60)),
            "Url": "/Reports/cap-after-baseline",
        })
        fresh = collector.poll_codal_symbol(
            {"ins_code": "ins-codal-cap", "symbol": "فولاد"}
        )
        self.assertEqual(fresh["new_reports"], 1)
        self.assertEqual(fresh["deliveries_queued"], 1)
        self.assertEqual(
            self.db.get_pending_deliveries()[0]["title"],
            "اطلاعیه تازه پس از baseline",
        )

    def test_codal_collector_resumes_truncated_burst_on_next_cycle_without_skipping(self):
        self.db.upsert_user(user_id=81818, chat_id=81818)
        self.db.add_symbol(user_id=81818, ins_code="ins-codal-resume", symbol="فولاد")
        session = FakeMarketSession()
        baseline_time = future_market_time(20)
        baseline_reports = [
            {
                "TracingNo": f"codal-resume-old-{index}",
                "Symbol": "فولاد",
                "Title": f"گزارش پایه {index}",
                "PublishDateTime": jalali_market_time(baseline_time),
                "Url": f"/Reports/resume-old-{index}",
            }
            for index in range(20)
        ]
        session.codal_reports = baseline_reports
        collector = UserMarketCollector(
            self.db, session=session, tsetmc_pause_seconds=0, codal_pause_seconds=1
        )
        collector.poll_codal_symbol(
            {"ins_code": "ins-codal-resume", "symbol": "فولاد"}
        )

        burst_time = future_market_time(45)
        burst_reports = [
            {
                "TracingNo": f"codal-resume-new-{index}",
                "Symbol": "فولاد",
                "Title": f"گزارش تازه {index}",
                "PublishDateTime": jalali_market_time(burst_time),
                "Url": f"/Reports/resume-new-{index}",
            }
            for index in range(205)
        ]
        session.codal_reports = burst_reports + baseline_reports
        first = collector.poll_codal_symbol(
            {"ins_code": "ins-codal-resume", "symbol": "فولاد"}
        )
        self.assertEqual(first["pages_read"], 10)
        self.assertTrue(first["pagination_truncated"])
        self.assertEqual(first["new_reports"], 200)
        self.assertEqual(first["deliveries_queued"], 200)

        second = collector.poll_codal_symbol(
            {"ins_code": "ins-codal-resume", "symbol": "فولاد"}
        )
        self.assertEqual(second["pages_read"], 3)
        self.assertFalse(second["backfill_pending"])
        self.assertEqual(second["new_reports"], 5)
        self.assertEqual(second["deliveries_queued"], 5)
        with self.db.connect() as con:
            pending_count = con.execute(
                "SELECT COUNT(*) FROM user_bot_deliveries WHERE status='pending'"
            ).fetchone()[0]
        self.assertEqual(pending_count, 205)
        # Delivery fetch deliberately caps each batch at 200 rows.
        pending_batch = self.db.get_pending_deliveries(limit=250)
        self.assertEqual(len(pending_batch), 200)

    def test_event_published_before_symbol_subscription_is_never_queued(self):
        self.db.upsert_user(user_id=12121, chat_id=12121)
        self.db.add_symbol(user_id=12121, ins_code="ins-late", symbol="فولاد")
        inserted, queued = self.db.enqueue_market_message(
            source="tsetmc",
            external_id="old-before-subscription",
            ins_code="ins-late",
            symbol="فولاد",
            title="گزارش قدیمی",
            published_epoch=time.time() - 60,
        )
        self.assertTrue(inserted)
        self.assertEqual(queued, 0)
        self.assertEqual(self.db.get_pending_deliveries(), [])

    def test_old_pending_delivery_is_suppressed_during_expiry_sweep(self):
        self.db.upsert_user(user_id=13131, chat_id=13131)
        self.db.add_symbol(user_id=13131, ins_code="ins-old", symbol="نماد")
        now = time.time()
        with self.db.connect() as con:
            cur = con.execute(
                """INSERT INTO user_bot_messages
                   (source,external_id,ins_code,symbol,title,published_at,url,published_epoch,created_at)
                   VALUES('tsetmc','old-queued','ins-old','نماد','قدیمی','','',?,?)""",
                (now - 4 * 24 * 3600, datetime.now(timezone.utc).isoformat()),
            )
            con.execute(
                """INSERT INTO user_bot_deliveries
                   (message_id,telegram_user_id,status,eligible_after)
                   VALUES(?,13131,'pending',?)""",
                (cur.lastrowid, now - 5 * 24 * 3600),
            )
        suppressed = self.db.expire_stale_deliveries(now=now)
        self.assertEqual(suppressed, 1)
        with self.db.connect() as con:
            status = con.execute(
                "SELECT status FROM user_bot_deliveries"
            ).fetchone()["status"]
        self.assertEqual(status, "skipped")
        self.assertEqual(self.db.get_pending_deliveries(now=now), [])

    def test_legacy_pending_queue_is_marked_skipped_during_schema_migration(self):
        import sqlite3
        legacy_path = self.root / "legacy-user-bot.sqlite3"
        with sqlite3.connect(legacy_path) as con:
            con.execute(
                """CREATE TABLE user_bot_messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source TEXT NOT NULL,
                    external_id TEXT NOT NULL,
                    ins_code TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    title TEXT NOT NULL,
                    body TEXT NOT NULL DEFAULT '',
                    published_at TEXT NOT NULL DEFAULT '',
                    url TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    UNIQUE(source, external_id)
                )"""
            )
            con.execute(
                """CREATE TABLE user_bot_deliveries (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    message_id INTEGER NOT NULL,
                    telegram_user_id INTEGER NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    next_attempt REAL NOT NULL DEFAULT 0,
                    last_error TEXT NOT NULL DEFAULT '',
                    sent_at TEXT NOT NULL DEFAULT '',
                    UNIQUE(message_id, telegram_user_id)
                )"""
            )
            cur = con.execute(
                """INSERT INTO user_bot_messages
                   (source,external_id,ins_code,symbol,title,created_at)
                   VALUES('tsetmc','legacy-1','ins-legacy','نماد','گزارش قدیمی',?)""",
                (datetime.now(timezone.utc).isoformat(),),
            )
            con.execute(
                """INSERT INTO user_bot_deliveries(message_id,telegram_user_id,status)
                   VALUES(900,99999,'pending')"""
            )
            con.execute(
                """UPDATE user_bot_deliveries SET message_id=? WHERE telegram_user_id=99999""",
                (cur.lastrowid,),
            )

        legacy_db = UserBotDatabase(legacy_path)
        legacy_db.initialize()
        with legacy_db.connect() as con:
            row = con.execute(
                """SELECT d.status,d.eligible_after,m.published_epoch
                   FROM user_bot_deliveries d
                   JOIN user_bot_messages m ON m.id=d.message_id"""
            ).fetchone()
        self.assertEqual(row["status"], "skipped")
        self.assertEqual(row["eligible_after"], 0)
        self.assertIsNone(row["published_epoch"])

    def test_enqueue_without_a_trustworthy_publication_time_fails_closed(self):
        self.db.upsert_user(user_id=14141, chat_id=14141)
        self.db.add_symbol(user_id=14141, ins_code="ins-untimed", symbol="نماد")
        inserted, queued = self.db.enqueue_market_message(
            source="tsetmc",
            external_id="untimed-event",
            ins_code="ins-untimed",
            symbol="نماد",
            title="زمان نامشخص",
        )
        self.assertTrue(inserted)
        self.assertEqual(queued, 0)
        self.assertEqual(self.db.get_pending_deliveries(), [])

    def test_environment_configuration_requires_https_tme_join_url(self):
        with patch.dict("os.environ", {
            "USER_BOT_TOKEN": "123456:TEST_TOKEN",
            "USER_BOT_REQUIRED_CHANNEL": "@required_channel",
            "USER_BOT_JOIN_URL": "http://t.me/required_channel",
            "USER_BOT_DB_PATH": str(self.user_db_path),
        }, clear=False):
            with self.assertRaises(RuntimeError):
                BotConfig.from_env()


    def test_tsetmc_state_worker_interval_is_loaded_from_environment(self):
        with patch.dict("os.environ", {
            "USER_BOT_TOKEN": "123456:TEST_TOKEN",
            "USER_BOT_REQUIRED_CHANNEL": "@required_channel",
            "USER_BOT_JOIN_URL": "https://t.me/required_channel",
            "USER_BOT_DB_PATH": str(self.user_db_path),
            "USER_BOT_TSETMC_STATE_INTERVAL": "95",
        }, clear=False):
            config = BotConfig.from_env()
        self.assertEqual(config.tsetmc_state_interval_seconds, 95)

    def test_tsetmc_dates_accept_gregorian_api_and_jalali_values_but_display_shamsi(self):
        import jdatetime

        jalali = jdatetime.date(1404, 1, 1)
        gregorian = jalali.togregorian()
        raw_time = "123456"

        # Current TSETMC CDN API uses Gregorian dEven.
        gregorian_message = {
            "dEven": gregorian.strftime("%Y%m%d"),
            "hEven": raw_time,
        }
        self.assertEqual(parse_tsetmc_date(gregorian_message), gregorian)
        self.assertEqual(
            jalali_datetime_text(parse_tsetmc_date(gregorian_message), "12:34:56"),
            "۱۴۰۴/۰۱/۰۱ ۱۲:۳۴:۵۶",
        )

        # Also accept Persian/Jalali dEven values from any Persian-facing feed.
        jalali_message = {
            "dEven": "۱۴۰۴/۰۱/۰۱",
            "hEven": raw_time,
        }
        self.assertEqual(parse_tsetmc_date(jalali_message), gregorian)

        expected_epoch = datetime(
            gregorian.year, gregorian.month, gregorian.day,
            12, 34, 56, tzinfo=TEHRAN_TZ,
        ).timestamp()
        self.assertAlmostEqual(
            tsetmc_published_epoch(jalali_message),
            expected_epoch,
            places=3,
        )

        # State-change rows may serialize 06:01:30 as integer 60130.
        short_clock_message = {"dEven": "20261222", "hEven": 60130}
        short_clock_epoch = datetime(
            2026, 12, 22, 6, 1, 30, tzinfo=TEHRAN_TZ,
        ).timestamp()
        self.assertAlmostEqual(
            tsetmc_published_epoch(short_clock_message),
            short_clock_epoch,
            places=3,
        )
        self.assertIsNone(
            tsetmc_published_epoch({"dEven": "20261222", "hEven": 0})
        )
        self.assertIsNone(
            tsetmc_published_epoch({"dEven": "20261222", "hEven": 123})
        )
        self.assertIsNone(parse_tsetmc_date({"dEven": "۱۶۵۰/۰۱/۰۱"}))

    def test_codal_jalali_publication_date_converts_to_correct_tehran_epoch(self):
        import jdatetime

        jalali = jdatetime.date(1404, 1, 1)
        gregorian = jalali.togregorian()
        report = {"PublishDateTime": "۱۴۰۴/۰۱/۰۱ ۱۲:۳۴:۵۶"}

        self.assertEqual(codal_date(report), gregorian)
        self.assertEqual(codal_datetime_text(report), "۱۴۰۴/۰۱/۰۱ ۱۲:۳۴:۵۶")

        expected_epoch = datetime(
            gregorian.year, gregorian.month, gregorian.day,
            12, 34, 56, tzinfo=TEHRAN_TZ,
        ).timestamp()
        self.assertAlmostEqual(
            codal_published_epoch(report),
            expected_epoch,
            places=3,
        )

    def test_years_old_jalali_codal_archive_is_never_queued(self):
        old_report = {"PublishDateTime": "۱۳۹۸/۰۱/۰۱ ۱۰:۰۰:۰۰"}
        old_epoch = codal_published_epoch(old_report)

        self.assertIsNotNone(old_epoch)
        self.assertLess(old_epoch, time.time() - 72 * 60 * 60)

        self.db.upsert_user(user_id=15151, chat_id=15151)
        self.db.add_symbol(user_id=15151, ins_code="ins-old-codal", symbol="نماد")
        inserted, queued = self.db.enqueue_market_message(
            source="codal",
            external_id="old-jalali-archive-1398",
            ins_code="ins-old-codal",
            symbol="نماد",
            title="آرشیو قدیمی کدال",
            published_at="۱۳۹۸/۰۱/۰۱ ۱۰:۰۰:۰۰",
            published_epoch=old_epoch,
        )

        self.assertTrue(inserted)
        self.assertEqual(queued, 0)
        self.assertEqual(self.db.get_pending_deliveries(), [])



class TsetmcFingerprintDedupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="iranstock-tsetmc-fingerprint-")
        self.db = UserBotDatabase(Path(self.temp.name) / "user-bot.sqlite3")
        self.db.initialize()
        self.db.upsert_user(user_id=70101, chat_id=70101)
        self.db.add_symbol(user_id=70101, ins_code="ins-fp-folad", symbol="فولاد")
        self.db.upsert_user(user_id=70102, chat_id=70102)
        self.db.add_symbol(user_id=70102, ins_code="ins-fp-tasico", symbol="تاصیکو")
        self.db.upsert_user(user_id=70103, chat_id=70103)
        self.db.add_symbol(user_id=70103, ins_code="ins-fp-femeli", symbol="فملی")

    def tearDown(self):
        self.temp.cleanup()

    def test_changed_provider_id_and_expanded_ticker_set_do_not_duplicate_notice(self):
        published = future_market_time(60)
        event_epoch = published.timestamp()

        first = self.db.enqueue_market_message_for_symbols(
            external_id="provider-id-100",
            symbols=["فولاد"],
            ins_codes=["ins-fp-folad"],
            title="اطلاعیه جدید",
            body="متن اطلاعیه شرکت ك",
            published_at="1405/10/08 11:33:26",
            published_epoch=event_epoch,
        )
        self.assertEqual(first, (True, 1))

        # New API ID, normalized Arabic/Persian characters, and a newly
        # subscribed ticker: reuse the old row and only queue the new recipient.
        repeated = self.db.enqueue_market_message_for_symbols(
            external_id="provider-id-random-999",
            symbols=["فولاد", "تاصیکو"],
            ins_codes=["ins-fp-folad", "ins-fp-tasico"],
            title="اطلاعیه جديد",
            body="متن اطلاعیه شرکت ک",
            published_at="1405/10/08 11:33:26",
            published_epoch=event_epoch,
        )
        self.assertEqual(repeated, (False, 1))

        # Same time/content but a disjoint ticker set must not collapse into
        # the previous notice.
        distinct = self.db.enqueue_market_message_for_symbols(
            external_id="provider-id-1000",
            symbols=["فملی"],
            ins_codes=["ins-fp-femeli"],
            title="اطلاعیه جدید",
            body="متن اطلاعیه شرکت ك",
            published_at="1405/10/08 11:33:26",
            published_epoch=event_epoch,
        )
        self.assertEqual(distinct, (True, 1))

        with self.db.connect() as con:
            messages = con.execute(
                "SELECT external_id,symbol FROM user_bot_messages WHERE source='tsetmc' ORDER BY id"
            ).fetchall()
            deliveries = con.execute(
                "SELECT telegram_user_id FROM user_bot_deliveries ORDER BY telegram_user_id"
            ).fetchall()

        self.assertEqual(len(messages), 2)
        self.assertTrue(all(str(row["external_id"]).startswith("tsetmc-fp:v1:") for row in messages))
        self.assertEqual(messages[0]["symbol"], "فولاد، تاصیکو")
        self.assertEqual(messages[1]["symbol"], "فملی")
        self.assertEqual(
            {int(row["telegram_user_id"]) for row in deliveries},
            {70101, 70102, 70103},
        )


if __name__ == "__main__":
    unittest.main()
