import io
import os
from datetime import timedelta
import re
import sqlite3
import zipfile
import tempfile
import unittest
from unittest.mock import patch

TEST_DATA = tempfile.mkdtemp(prefix="iranstock-test-")
os.environ["DATA_DIR"] = TEST_DATA
os.environ["DB_PATH"] = os.path.join(TEST_DATA, "test.db")
os.environ["USER_BOT_DB_PATH"] = os.path.join(TEST_DATA, "user-bot.sqlite3")
os.environ["IRANSTOCK_API_PROVIDERS_PATH"] = os.path.join(TEST_DATA, "api-providers.json")
os.environ["APP_PORT"] = "19085"
os.environ["PANEL_PATH"] = "test-panel-path"
os.environ["ADMIN_USER"] = "testadmin"
os.environ["IRANSTOCK_DISABLE_BACKGROUND_WORKERS"] = "1"
from werkzeug.security import generate_password_hash
os.environ["ADMIN_PASSWORD_HASH"] = generate_password_hash("test-password-123")

import app as watcher
from user_bot.database import UserBotDatabase
from user_bot.backup import export_user_bot_backup


class WatcherWebTests(unittest.TestCase):
    def setUp(self):
        watcher.init_db()
        with watcher.db_connect() as con:
            con.execute("DELETE FROM deliveries")
            con.execute("DELETE FROM messages")
            con.execute("DELETE FROM watchlist")
            con.execute("DELETE FROM state")
            con.execute("DELETE FROM alert_outbox")
            con.execute("DELETE FROM settings")
        for key, value in watcher.DEFAULTS.items():
            watcher.save_settings({key: value})
        watcher.save_settings({
            "start_date": "1405/09/25",
            "codal_enabled": "1",
            "telegram_token": "123456:TEST_TOKEN",
            "telegram_chat_id": "111111",
            "telegram_channel_id": "-100222222",
            "send_history": "1",
        })
        watcher.USER_BOT_CONFIG_PATH.unlink(missing_ok=True)
        watcher.FULL_BACKUP_TELEGRAM_CONFIG_PATH.unlink(missing_ok=True)
        watcher.ALERT_TELEGRAM_CONFIG_PATH.unlink(missing_ok=True)
        self.client = watcher.app.test_client()

    def login(self):
        page = self.client.get(watcher.PANEL_PATH + "/login")
        match = re.search(rb'name="csrf" value="([^"]+)"', page.data)
        self.assertIsNotNone(match)
        csrf = match.group(1).decode()
        response = self.client.post(watcher.PANEL_PATH + "/login", data={
            "csrf": csrf, "username": "testadmin", "password": "test-password-123"
        })
        self.assertEqual(response.status_code, 302)

    def test_admin_can_view_each_user_watchlist_without_changing_manager_watchlist(self):
        user_db = UserBotDatabase(watcher.USER_BOT_DB_PATH)
        user_db.initialize()
        user_db.upsert_user(
            user_id=987654321,
            chat_id=987654321,
            username="market_user",
            first_name="کاربر آزمایشی",
        )
        user_db.record_membership(
            user_id=987654321,
            channel_id="@required_channel",
            member_status="member",
            is_member=True,
            valid_until=9999999999,
        )
        user_db.add_symbol(
            user_id=987654321,
            ins_code="ins-987",
            symbol="فولاد",
            name="فولاد مبارکه",
            flow="بورس",
        )
        user_db.add_symbol(
            user_id=987654321,
            ins_code="ins-988",
            symbol="فملی",
            name="ملی صنایع مس ایران",
            flow="بورس",
        )

        with watcher.db_connect() as con:
            con.execute(
                "INSERT INTO watchlist(ins_code,symbol,name,flow,added_at) VALUES(?,?,?,?,?)",
                ("manager-only", "مدیر-نماد", "", "", "2026-12-18"),
            )
        manager_before = watcher.get_watchlist()

        self.login()
        response = self.client.get(
            watcher.PANEL_PATH + "/user-bot/users?q=فولاد"
        )
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn("@market_user", html)
        self.assertIn("987654321", html)
        self.assertIn("فولاد", html)
        self.assertIn("فملی", html)
        self.assertIn("فقط برای مشاهده", html)
        self.assertEqual(watcher.get_watchlist(), manager_before)

    def test_admin_can_filter_user_bot_logs_without_exposing_secrets(self):
        user_db = UserBotDatabase(watcher.USER_BOT_DB_PATH)
        user_db.initialize()
        user_db.upsert_user(user_id=876543210, chat_id=876543210, username="log_user")
        user_db.log(
            level="ERROR",
            component="membership",
            event="membership_check_failed",
            result="temporary_error",
            user_id=876543210,
            correlation_id="update-55",
            details={"telegram_error_code": 400, "bot_token": "123456:DO_NOT_SHOW"},
        )
        user_db.log(
            level="INFO",
            component="tsetmc_collector",
            event="poll_cycle_completed",
            result="ok",
            details={"symbols": 2, "new_messages": 1},
        )

        self.login()
        response = self.client.get(
            watcher.PANEL_PATH + "/user-bot/logs?level=ERROR&component=membership"
        )
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn("membership_check_failed", html)
        self.assertIn("***3210", html)
        self.assertNotIn("876543210", html)
        self.assertNotIn("123456:DO_NOT_SHOW", html)
        self.assertIn("[REDACTED]", html)
        self.assertNotIn("poll_cycle_completed", html)

    def test_admin_can_download_and_restore_user_bot_backup(self):
        source_path = os.path.join(TEST_DATA, "source-user-bot.sqlite3")
        source_db = UserBotDatabase(source_path)
        source_db.initialize()
        source_db.upsert_user(
            user_id=123123123,
            chat_id=123123123,
            username="backup_member",
            first_name="Backup Member",
        )
        source_db.add_symbol(
            user_id=123123123,
            ins_code="ins-backup",
            symbol="فولاد",
            name="فولاد مبارکه",
            flow="بورس",
        )
        payload = export_user_bot_backup(source_path)
        target_db = UserBotDatabase(watcher.USER_BOT_DB_PATH)
        target_db.initialize()

        self.login()
        download = self.client.get(watcher.PANEL_PATH + "/user-bot/backup")
        self.assertEqual(download.status_code, 200)
        self.assertEqual(download.mimetype, "application/json")

        page = self.client.get(watcher.PANEL_PATH + "/user-bot/settings")
        csrf_match = re.search(rb'name="csrf" value="([^"]+)"', page.data)
        self.assertIsNotNone(csrf_match)
        csrf = csrf_match.group(1).decode()
        with patch.object(
            watcher, "user_bot_service_status",
            return_value={"active_state": "inactive", "active": False},
        ):
            restored = self.client.post(
                watcher.PANEL_PATH + "/user-bot/restore",
                data={
                    "csrf": csrf,
                    "backup_file": (io.BytesIO(payload), "members.json"),
                },
                content_type="multipart/form-data",
            )
        self.assertEqual(restored.status_code, 302)

        target_db = UserBotDatabase(watcher.USER_BOT_DB_PATH)
        self.assertEqual(
            [item["symbol"] for item in target_db.get_user_symbols(123123123)],
            ["فولاد"],
        )
        with target_db.connect() as con:
            user = con.execute(
                "SELECT access_state FROM user_bot_users WHERE telegram_user_id=?",
                (123123123,),
            ).fetchone()
            self.assertEqual(user["access_state"], "pending")

    def test_db_connect_closes_connection_after_success(self):
        with watcher.db_connect() as con:
            con.execute("SELECT 1").fetchone()
        with self.assertRaises(watcher.sqlite3.ProgrammingError):
            con.execute("SELECT 1")

    def test_db_connect_closes_connection_after_exception(self):
        connection = None
        with self.assertRaisesRegex(RuntimeError, "test rollback"):
            with watcher.db_connect() as con:
                connection = con
                con.execute("SELECT 1")
                raise RuntimeError("test rollback")
        with self.assertRaises(watcher.sqlite3.ProgrammingError):
            connection.execute("SELECT 1")

    def test_jalali_date_round_trip(self):
        value = watcher.parse_jalali("1405/09/25")
        self.assertEqual(watcher.jalali_text(value), "۱۴۰۵/۰۹/۲۵")

    def test_codal_date_and_symbol_normalization(self):
        report = {"PublishDateTime": "1405/09/25 12:30:00", "Symbol": "وسكاب"}
        self.assertIsNotNone(watcher.codal_date(report))
        self.assertEqual(watcher.normalize_symbol("وسكاب"), watcher.normalize_symbol("وسکاب"))


    def test_admin_can_save_a_priority_ordered_telegram_proxy_pool(self):
        self.login()
        page = self.client.get(watcher.PANEL_PATH + "/")
        match = re.search(rb'name="csrf" value="([^"]+)"', page.data)
        self.assertIsNotNone(match)
        csrf = match.group(1).decode()
        pool = (
            "socks5h://first.example:1080\n"
            "vless://11111111-1111-4111-8111-111111111111@second.example:443?security=tls"
        )
        response = self.client.post(
            watcher.PANEL_PATH + "/settings",
            data={
                "csrf": csrf,
                "telegram_token": "123456:TEST_TOKEN",
                "telegram_chat_id": "111111",
                "telegram_tsetmc_channel_id": "-100222222",
                "telegram_codal_channel_id": "",
                "telegram_proxy_pool": pool,
                "telegram_api_id": "",
                "telegram_api_hash": "",
            },
        )
        self.assertEqual(response.status_code, 302)
        settings = watcher.get_settings()
        self.assertEqual(settings["telegram_proxy_pool"], pool)
        self.assertEqual(settings["telegram_proxy"], "socks5h://first.example:1080")

    def test_admin_can_test_every_proxy_without_sending_a_message(self):
        self.login()
        watcher.save_settings({
            "telegram_proxy_pool": (
                "socks5h://first.example:1080\n"
                "vless://11111111-1111-4111-8111-111111111111@second.example:443?security=tls"
            )
        })
        page = self.client.get(watcher.PANEL_PATH + "/")
        match = re.search(rb'name="csrf" value="([^"]+)"', page.data)
        self.assertIsNotNone(match)
        csrf = match.group(1).decode()
        with patch.object(watcher.TelegramProxyManager, "start", return_value=None):
            with patch.object(
                watcher.TelegramBotAPI, "get_me",
                side_effect=[
                    {"id": 101, "is_bot": True},
                    {"id": 101, "is_bot": True},
                ],
            ) as get_me:
                response = self.client.post(
                    watcher.PANEL_PATH + "/test/telegram/proxies",
                    data={"csrf": csrf},
                )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(get_me.call_count, 2)
        dashboard = self.client.get(watcher.PANEL_PATH + "/").get_data(as_text=True)
        self.assertIn("2 از 2", dashboard)

    def test_tsetmc_and_codal_messages_route_to_separate_channels(self):
        settings = {
            "telegram_token": "123456:TEST_TOKEN",
            "telegram_chat_id": "personal-chat",
            "telegram_channel_id": "",
            "telegram_tsetmc_channel_id": "@observer-channel",
            "telegram_codal_channel_id": "@codal-channel",
        }
        self.assertEqual(
            watcher.destinations(settings, "tsetmc"),
            ["personal-chat", "@observer-channel"],
        )
        self.assertEqual(
            watcher.destinations(settings, "codal"),
            ["personal-chat", "@codal-channel"],
        )

        watcher.record_message(
            "tsetmc", "observer-1", "فولاد", "پیام ناظر", "", "1405/10/01", "", settings
        )
        watcher.record_message(
            "codal", "codal-1", "فولاد", "اطلاعیه کدال", "", "1405/10/01", "https://codal.ir", settings
        )
        with watcher.db_connect() as con:
            tsetmc_targets = {
                row["destination"] for row in con.execute(
                    "SELECT d.destination FROM deliveries d JOIN messages m ON m.id=d.message_id WHERE m.source='tsetmc'"
                )
            }
            codal_targets = {
                row["destination"] for row in con.execute(
                    "SELECT d.destination FROM deliveries d JOIN messages m ON m.id=d.message_id WHERE m.source='codal'"
                )
            }
        self.assertEqual(tsetmc_targets, {"personal-chat", "@observer-channel"})
        self.assertEqual(codal_targets, {"personal-chat", "@codal-channel"})

    def test_legacy_shared_channel_is_used_until_dedicated_channels_are_configured(self):
        settings = {
            "telegram_chat_id": "personal-chat",
            "telegram_channel_id": "@old-shared-channel",
            "telegram_tsetmc_channel_id": "",
            "telegram_codal_channel_id": "",
        }
        self.assertEqual(
            watcher.destinations(settings, "tsetmc"),
            ["personal-chat", "@old-shared-channel"],
        )
        self.assertEqual(
            watcher.destinations(settings, "codal"),
            ["personal-chat", "@old-shared-channel"],
        )

    def test_send_telegram_batch_uses_settings_for_proxy_parser(self):
        class FakeResponse:
            status_code = 200
            ok = True

            @staticmethod
            def json():
                return {"ok": True}

        class FakeSession:
            def __init__(self):
                self.calls = []

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def post(self, url, **kwargs):
                self.calls.append((url, kwargs))
                return FakeResponse()

        fake_session = FakeSession()
        settings = {"telegram_token": "123456:TEST_TOKEN", "telegram_proxy": ""}
        with patch.object(watcher.requests, "Session", return_value=fake_session):
            with patch.object(watcher.time, "sleep"):
                watcher.send_telegram_batch(settings, "111111", ["test message"])

        self.assertEqual(len(fake_session.calls), 1)
        self.assertIn("api.telegram.org/bot123456:TEST_TOKEN/sendMessage", fake_session.calls[0][0])

    def test_dispatch_outbox_respects_telegram_retry_after(self):
        now = 1_800_000_000.0
        with watcher.db_connect() as con:
            cursor = con.execute(
                """INSERT INTO messages(
                    source,external_id,symbol,title,body,published_at,url,created_at
                ) VALUES(?,?,?,?,?,?,?,?)""",
                (
                    "tsetmc", "retry-after-test", "فولاد", "پیام آزمایشی", "",
                    "1405/10/02", "https://example.test", "2026-12-23T12:00:00",
                ),
            )
            message_id = cursor.lastrowid
            con.execute(
                """INSERT INTO deliveries(
                    message_id,destination,status,attempts,next_attempt
                ) VALUES(?,?,?,?,?)""",
                (message_id, "111111", "pending", 0, now),
            )

        error = RuntimeError("محدودیت تلگرام؛ 37 ثانیه دیگر تلاش می‌شود.")
        with patch.object(watcher.time, "time", return_value=now):
            with patch.object(watcher, "send_telegram_batch", side_effect=error):
                with patch.object(watcher, "report_alert"):
                    watcher.dispatch_outbox()

        with watcher.db_connect() as con:
            delivery = con.execute(
                "SELECT status,attempts,next_attempt FROM deliveries WHERE message_id=?",
                (message_id,),
            ).fetchone()
        self.assertEqual(delivery["status"], "pending")
        self.assertEqual(delivery["attempts"], 1)
        self.assertEqual(delivery["next_attempt"], now + 39)

    def test_send_telegram_batch_handles_non_object_api_response(self):
        class FakeResponse:
            status_code = 200
            ok = True

            @staticmethod
            def json():
                return "unexpected string response"

        class FakeSession:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            @staticmethod
            def post(url, **kwargs):
                return FakeResponse()

        settings = {"telegram_token": "123456:TEST_TOKEN", "telegram_proxy": ""}
        with patch.object(watcher.requests, "Session", return_value=FakeSession()):
            with self.assertRaisesRegex(RuntimeError, "ساختار مورد انتظار"):
                watcher.send_telegram_batch(settings, "111111", ["test message"])

    def test_vless_xhttp_builds_official_xray_outbound(self):
        link = (
            "vless://11111111-1111-4111-8111-111111111111@node.example.com:443"
            "?encryption=none&security=reality&sni=front.example.com&fp=chrome"
            "&pbk=PUBLIC_KEY&sid=abcd&spx=%2F&type=xhttp&host=front.example.com"
            "&path=%2Fedge&mode=packet-up"
            "&extra=%7B%22headers%22%3A%7B%22X-Test%22%3A%22ok%22%7D%7D"
        )
        proxy = watcher.telegram_proxy({"telegram_proxy": link})
        self.assertEqual(proxy["kind"], "xray")
        outbound = proxy["outbound"]
        self.assertEqual(outbound["protocol"], "vless")
        self.assertEqual(outbound["settings"]["vnext"][0]["address"], "node.example.com")
        self.assertEqual(outbound["settings"]["vnext"][0]["users"][0]["encryption"], "none")
        stream = outbound["streamSettings"]
        self.assertEqual(stream["network"], "xhttp")
        self.assertEqual(stream["security"], "reality")
        self.assertEqual(stream["realitySettings"]["password"], "PUBLIC_KEY")
        self.assertNotIn("publicKey", stream["realitySettings"])
        self.assertEqual(stream["realitySettings"]["shortId"], "abcd")
        self.assertEqual(stream["realitySettings"]["spiderX"], "/")
        self.assertEqual(stream["xhttpSettings"]["host"], "front.example.com")
        self.assertEqual(stream["xhttpSettings"]["path"], "/edge")
        self.assertEqual(stream["xhttpSettings"]["mode"], "packet-up")
        self.assertEqual(stream["xhttpSettings"]["extra"]["headers"]["X-Test"], "ok")

    def test_vless_xhttp_rejects_malformed_extra_json(self):
        link = (
            "vless://11111111-1111-4111-8111-111111111111@example.com:443"
            "?security=tls&type=xhttp&extra=%7Bnot-json"
        )
        with self.assertRaisesRegex(ValueError, "extra"):
            watcher.telegram_proxy({"telegram_proxy": link})

    def test_vless_native_http_and_quic_transports(self):
        http_link = (
            "vless://11111111-1111-4111-8111-111111111111@example.com:443"
            "?security=tls&type=http&host=cdn.example.com&path=%2Fedge"
        )
        http_proxy = watcher.telegram_proxy({"telegram_proxy": http_link})
        self.assertEqual(http_proxy["outbound"]["transport"], {
            "type": "http", "host": ["cdn.example.com"], "path": "/edge"
        })

        quic_link = (
            "vless://11111111-1111-4111-8111-111111111111@example.com:443"
            "?security=none&type=quic"
        )
        quic_proxy = watcher.telegram_proxy({"telegram_proxy": quic_link})
        self.assertEqual(quic_proxy["outbound"]["transport"], {"type": "quic"})

    def test_vless_unsupported_transport_reports_actual_type(self):
        link = (
            "vless://11111111-1111-4111-8111-111111111111@example.com:443"
            "?security=tls&type=xhttp2"
        )
        with self.assertRaisesRegex(ValueError, "xhttp2"):
            watcher.telegram_proxy({"telegram_proxy": link})

    def test_proxy_parsers(self):
        direct = watcher.telegram_proxy({"telegram_proxy": "socks5h://127.0.0.1:1080"})
        self.assertEqual(direct["kind"], "http")
        vless = watcher.telegram_proxy({
            "telegram_proxy": "vless://11111111-1111-4111-8111-111111111111@example.com:443?security=tls&sni=example.com&type=ws&path=%2Fedge"
        })
        self.assertEqual(vless["kind"], "singbox")
        self.assertEqual(vless["outbound"]["type"], "vless")
        hy2 = watcher.telegram_proxy({"telegram_proxy": "hysteria2://test-pass@example.com:443?sni=example.com"})
        self.assertEqual(hy2["outbound"]["type"], "hysteria2")
        trojan = watcher.telegram_proxy({"telegram_proxy": "trojan://test-pass@example.com:443?sni=example.com&type=ws&path=%2Fedge"})
        self.assertEqual(trojan["outbound"]["type"], "trojan")
        tuic = watcher.telegram_proxy({"telegram_proxy": "tuic://11111111-1111-4111-8111-111111111111:test-pass@example.com:443?sni=example.com"})
        self.assertEqual(tuic["outbound"]["type"], "tuic")
        import base64, json
        vmess_data = {"add":"example.com","port":"443","id":"11111111-1111-4111-8111-111111111111","aid":"0","net":"ws","host":"cdn.example.com","path":"/edge","tls":"tls","sni":"example.com"}
        vmess_link = "vmess://" + base64.urlsafe_b64encode(json.dumps(vmess_data).encode()).decode().rstrip("=")
        vmess = watcher.telegram_proxy({"telegram_proxy": vmess_link})
        self.assertEqual(vmess["outbound"]["type"], "vmess")
        ss_user = base64.urlsafe_b64encode(b"aes-128-gcm:test-password").decode().rstrip("=")
        ss = watcher.telegram_proxy({"telegram_proxy": f"ss://{ss_user}@example.com:8388"})
        self.assertEqual(ss["outbound"]["type"], "shadowsocks")
        self.assertEqual(ss["outbound"]["method"], "aes-128-gcm")

    def test_api_provider_page_saves_configurable_brsapi_page_budget(self):
        self.login()
        providers = {
            "version": 1,
            "codal_order": [
                "brsapi_codal", "codal_search",
                "tsetmc_prepared_symbol", "tsetmc_prepared_global",
            ],
            "codal_enabled": ["brsapi_codal", "codal_search"],
            "brsapi_api_key": "",
            "brsapi_pages_per_cycle": 10,
        }
        with patch.object(watcher, "read_api_provider_settings", return_value=providers):
            page = self.client.get(watcher.PANEL_PATH + "/api-providers")
        self.assertIn('name="brsapi_pages_per_cycle" type="number" min="2" max="100"', page.get_data(as_text=True))
        self.assertIn('value="10"', page.get_data(as_text=True))
        match = re.search(rb'name="csrf" value="([^"]+)"', page.data)
        self.assertIsNotNone(match)
        csrf = match.group(1).decode()
        with patch.object(watcher, "save_api_provider_settings") as save:
            response = self.client.post(watcher.PANEL_PATH + "/api-providers/save", data={
                "csrf": csrf,
                "priority_brsapi_codal": "1",
                "priority_codal_search": "2",
                "priority_tsetmc_prepared_symbol": "3",
                "priority_tsetmc_prepared_global": "4",
                "enabled_brsapi_codal": "on",
                "enabled_codal_search": "on",
                "brsapi_api_key": "",
                "brsapi_pages_per_cycle": "25",
            })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(save.call_args.kwargs["brsapi_pages_per_cycle"], "25")

    def test_manager_brsapi_respects_page_budget_above_ten(self):
        with watcher.db_connect() as con:
            con.execute(
                "INSERT INTO watchlist(ins_code,symbol,name,flow,added_at) VALUES(?,?,?,?,?)",
                ("ins-manager-pages", "فولاد", "شرکت آزمایشی", "", "2026-12-16"),
            )
        settings = watcher.get_settings()
        watchlist = watcher.get_watchlist()
        tomorrow = watcher.jdatetime.date.today() + timedelta(days=1)
        records = [
            {
                "tracing_no": f"manager-page-{index}",
                "l18": "فولاد",
                "l30": "شرکت آزمایشی",
                "title": f"اطلاعیه {index}",
                "date_publish": tomorrow.strftime("%Y-%m-%d"),
                "time_publish": "12:00:00",
                "link": f"https://www.codal.ir/ReportList.aspx?TracingNo=manager-page-{index}",
            }
            for index in range(260)
        ]
        pages = {}
        for page_number in range(1, 14):
            start = (page_number - 1) * 20
            pages[page_number] = {
                "successful": True,
                "status": "success",
                "count_page": 13,
                "data": records[start:start + 20],
                "account": {
                    "usage_today": page_number,
                    "usage_today_limit": 1000,
                    "usage_5min": page_number,
                    "usage_5min_limit": 300,
                },
            }
        watcher.state_set("manager_codal_provider_baseline_epoch", watcher.time.time() - 3600)
        providers = {
            "brsapi_api_key": "test-key-not-real",
            "brsapi_pages_per_cycle": 12,
        }
        def fake_page(api_key, page, date_start, date_end):
            return pages[page]
        with patch.object(watcher, "_manager_brsapi_get_page", side_effect=fake_page) as fetch:
            result = watcher.poll_manager_brsapi_codal(settings, watchlist, providers)

        self.assertEqual(result["page_budget"], 12)
        self.assertEqual(result["pages_read"], 12)
        self.assertEqual(
            [call.args[1] for call in fetch.call_args_list],
            list(range(1, 13)),
        )
        self.assertTrue(result["backfill_pending"])

    def test_manager_codal_uses_brsapi_global_feed_and_manager_watchlist(self):
        with watcher.db_connect() as con:
            con.execute(
                "INSERT INTO watchlist(ins_code,symbol,name,flow,added_at) VALUES(?,?,?,?,?)",
                ("ins-manager-1", "فولاد", "شرکت آزمایشی", "", "2026-12-16"),
            )
        settings = watcher.get_settings()
        watchlist = watcher.get_watchlist()
        tomorrow = watcher.jdatetime.date.today() + timedelta(days=1)
        payload = {
            "successful": True,
            "status": "success",
            "count_page": 1,
            "data": [{
                "tracing_no": "manager-brsapi-1001",
                "l18": "فولاد",
                "l30": "شرکت آزمایشی",
                "title": "اطلاعیه آزمایشی مدیر",
                "date_publish": tomorrow.strftime("%Y-%m-%d"),
                "time_publish": "12:00:00",
                "link": "https://www.codal.ir/ReportList.aspx?search&TracingNo=manager-brsapi-1001",
            }],
            "account": {
                "usage_today": 50, "usage_today_limit": 1000,
                "usage_5min": 5, "usage_5min_limit": 300,
            },
        }
        watcher.state_set("manager_codal_provider_baseline_epoch", watcher.time.time() - 3600)
        providers = {
            "codal_order": [
                "brsapi_codal", "codal_search",
                "tsetmc_prepared_symbol", "tsetmc_prepared_global",
            ],
            "codal_enabled": ["brsapi_codal", "codal_search"],
            "brsapi_api_key": "test-key-not-real",
            "brsapi_pages_per_cycle": 10,
        }
        with patch.object(watcher, "read_api_provider_settings", return_value=providers):
            with patch.object(watcher, "_manager_brsapi_get_page", return_value=payload) as fetch:
                result = watcher.poll_codal(settings, watchlist)

        self.assertEqual(result["provider"], "brsapi_codal")
        self.assertEqual(result["pages_read"], 1)
        fetch.assert_called_once()
        rows = watcher.get_message_rows()
        self.assertTrue(any(
            row["source"] == "codal"
            and row["external_id"] == "manager-brsapi-1001"
            and row["symbol"] == "فولاد"
            for row in rows
        ))

    def test_manager_codal_provider_chain_falls_back_in_configured_order(self):
        settings = watcher.get_settings()
        watchlist = [{"ins_code": "ins-fallback", "symbol": "فولاد", "name": "", "flow": ""}]
        providers = {
            "codal_order": [
                "brsapi_codal", "codal_search",
                "tsetmc_prepared_symbol", "tsetmc_prepared_global",
            ],
            "codal_enabled": [
                "brsapi_codal", "codal_search",
                "tsetmc_prepared_symbol", "tsetmc_prepared_global",
            ],
            "brsapi_api_key": "test-key-not-real",
            "brsapi_pages_per_cycle": 10,
        }
        with patch.object(watcher, "read_api_provider_settings", return_value=providers):
            with patch.object(watcher, "poll_manager_brsapi_codal", side_effect=RuntimeError("brsapi down")):
                with patch.object(watcher, "poll_codal_direct", side_effect=RuntimeError("codal timeout")):
                    with patch.object(
                        watcher, "poll_manager_tsetmc_prepared_symbol",
                        return_value={"provider": "tsetmc_prepared_symbol", "reports_seen": 1},
                    ) as prepared:
                        with patch.object(watcher, "poll_manager_tsetmc_prepared_global") as global_feed:
                            result = watcher.poll_codal(settings, watchlist)

        self.assertEqual(result["provider"], "tsetmc_prepared_symbol")
        prepared.assert_called_once()
        global_feed.assert_not_called()
        attempts = watcher.state_get("manager_codal_last_attempts", [])
        self.assertEqual(
            [item["provider"] for item in attempts],
            ["brsapi_codal", "codal_search", "tsetmc_prepared_symbol"],
        )

    def test_codal_archive_checks_page_one_for_each_selected_symbol(self):
        symbols = ["افق", "وگردش", "شپلی", "نور", "غفارس", "وسکاب"]
        with watcher.db_connect() as con:
            for index, symbol in enumerate(symbols):
                con.execute(
                    "INSERT INTO watchlist(ins_code,symbol,name,flow,added_at) VALUES(?,?,?,?,?)",
                    (str(index + 1), symbol, "شرکت آزمایشی", "", "2026-12-16"),
                )

        calls = []
        def fake_search(symbol, page, from_date, to_date):
            calls.append((symbol, page))
            return {
                "Total": 1,
                "Letters": [{
                    "TracingNo": f"tracing-{symbol}",
                    "Symbol": symbol,
                    "Title": f"گزارش {symbol}",
                    "PublishDateTime": "1405/09/25 12:00:00",
                    "CompanyName": "شرکت آزمایشی",
                    "Url": "/Reports/Decision.aspx?LetterSerial=abc",
                }],
            }

        with patch.object(watcher, "codal_search", side_effect=fake_search):
            watcher.poll_codal(watcher.get_settings(), watcher.get_watchlist())

        self.assertEqual({symbol for symbol, page in calls if page == 1}, set(symbols))
        rows = watcher.get_message_rows()
        self.assertEqual(len(rows), len(symbols))
        self.assertTrue(all(row["source"] == "codal" for row in rows))
        self.assertEqual(watcher.pending_count(), len(symbols) * 2)

    def test_dashboard_uses_only_jalali_calendar_and_saves_jalali_date(self):
        self.login()
        page = self.client.get(watcher.PANEL_PATH + "/")
        html = page.get_data(as_text=True)
        self.assertIn("تقویم کاملاً شمسی است", html)
        self.assertIn('id="monitor-status-banner"', html)
        self.assertIn("پایش متوقف است", html)
        self.assertIn('id="stop-monitor-button" class="danger" type="submit" disabled', html)
        self.assertIn('id="jalali-calendar"', html)
        self.assertIn('name="telegram_tsetmc_channel_id"', html)
        self.assertIn('name="telegram_codal_channel_id"', html)
        self.assertIn('name="start_date" type="hidden"', html)
        self.assertIn("شنبه", html)
        self.assertNotIn('type="date"', html)

        match = re.search(rb'name="csrf-token" content="([^"]+)"', page.data)
        self.assertIsNotNone(match)
        csrf = match.group(1).decode()
        response = self.client.post(watcher.PANEL_PATH + "/settings", data={
            "csrf": csrf,
            "start_date": "۱۴۰۵/۱۰/۰۱",
            "poll_interval": "45",
            "codal_interval": "120",
            "codal_enabled": "on",
            "send_history": "on",
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(watcher.get_settings()["start_date"], "1405/10/01")


    def test_dashboard_codal_interval_accepts_values_up_to_9999(self):
        self.login()
        page = self.client.get(watcher.PANEL_PATH + "/")
        html = page.get_data(as_text=True)
        self.assertRegex(html, r'name="codal_interval" type="number" min="60" max="9999"')

        match = re.search(rb'name="csrf-token" content="([^"]+)"', page.data)
        self.assertIsNotNone(match)
        csrf = match.group(1).decode()
        response = self.client.post(watcher.PANEL_PATH + "/settings", data={
            "csrf": csrf,
            "start_date": "۱۴۰۵/۱۰/۰۱",
            "poll_interval": "45",
            "codal_interval": "9999",
            "codal_enabled": "on",
            "send_history": "on",
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(watcher.get_settings()["codal_interval"], "9999")

    def test_manager_codal_failure_waits_full_configured_interval(self):
        settings = {"codal_enabled": "1", "codal_interval": "3600"}
        fixed_now = 1766448000.0
        with patch.object(watcher, "get_settings", return_value=settings):
            with patch.object(watcher, "get_watchlist", return_value=["فولاد"]):
                with patch.object(watcher, "poll_tsetmc"):
                    with patch.object(watcher, "poll_codal", side_effect=TimeoutError("Codal timeout")) as poll_codal:
                        with patch.object(watcher, "state_get", return_value="0"):
                            with patch.object(watcher, "state_set") as state_set:
                                with patch.object(watcher.time, "time", return_value=fixed_now):
                                    with patch.object(watcher, "report_alert"):
                                        with patch.object(watcher, "resolve_alert"):
                                            with patch.object(watcher, "dispatch_outbox"):
                                                watcher.monitor_cycle()

        poll_codal.assert_called_once_with(settings, ["فولاد"])
        state_set.assert_any_call("codal_last_poll_epoch", fixed_now)

    def test_dashboard_shows_active_monitor_and_disables_start_button(self):
        class ActiveWorker:
            running = True

        self.login()
        with patch.object(watcher, "get_worker", return_value=ActiveWorker()):
            page = self.client.get(watcher.PANEL_PATH + "/")
        html = page.get_data(as_text=True)
        self.assertIn("پایش فعال است", html)
        self.assertIn('id="start-monitor-button" class="primary" type="submit" disabled', html)
        self.assertNotRegex(html, r'id="stop-monitor-button"[^>]*disabled')

    def test_invalid_jalali_date_does_not_raise_server_error(self):
        self.login()
        page = self.client.get(watcher.PANEL_PATH + "/")
        match = re.search(rb'name="csrf-token" content="([^"]+)"', page.data)
        self.assertIsNotNone(match)
        csrf = match.group(1).decode()
        response = self.client.post(watcher.PANEL_PATH + "/settings", data={
            "csrf": csrf,
            "start_date": "۱۴۰۵/۹۹/۹۹",
            "poll_interval": "45",
            "codal_interval": "120",
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(watcher.get_settings()["start_date"], "1405/09/25")

    def test_jalali_calendar_month_grid_starts_on_saturday_and_has_correct_days(self):
        self.login()
        data = watcher.jalali_calendar_data(1405, 9)
        self.assertEqual(data["month_name"], "آذر")
        self.assertEqual(data["days_in_month"], 30)
        self.assertIsNone(data["cells"][0])
        self.assertEqual(data["cells"][1], 1)
        self.assertEqual(max(day for day in data["cells"] if day is not None), 30)
        response = self.client.get(watcher.PANEL_PATH + "/api/jalali-calendar?year=1405&month=9")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["month_title"], "آذر ۱۴۰۵")

    def test_persian_date_input_is_normalized_for_codal_api(self):
        self.login()
        page = self.client.get(watcher.PANEL_PATH + "/")
        match = re.search(rb'name="csrf-token" content="([^"]+)"', page.data)
        self.assertIsNotNone(match)
        csrf = match.group(1).decode()
        response = self.client.post(watcher.PANEL_PATH + "/settings", data={
            "csrf": csrf,
            "start_date": "۱۴۰۵/۰۹/۲۵",
            "poll_interval": "45",
            "codal_interval": "120",
            "codal_enabled": "on",
            "send_history": "on",
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(watcher.get_settings()["start_date"], "1405/09/25")

    def test_settings_forms_do_not_clear_other_settings(self):
        self.login()
        original_date = watcher.get_settings()["start_date"]
        response = self.client.post(watcher.PANEL_PATH + "/settings", data={
            "csrf": self.client.get(watcher.PANEL_PATH + "/").data.decode().split('name="csrf-token" content="')[1].split('"')[0],
            "telegram_token": "123456:NEW_TOKEN",
            "telegram_chat_id": "333333",
            "telegram_tsetmc_channel_id": "-100555555",
            "telegram_codal_channel_id": "-100666666",
            "telegram_proxy": "",
            "telegram_api_id": "",
            "telegram_api_hash": "",
        })
        self.assertEqual(response.status_code, 302)
        settings = watcher.get_settings()
        self.assertEqual(settings["telegram_token"], "123456:NEW_TOKEN")
        self.assertEqual(settings["telegram_tsetmc_channel_id"], "-100555555")
        self.assertEqual(settings["telegram_codal_channel_id"], "-100666666")
        self.assertEqual(settings["start_date"], original_date)
        self.assertEqual(settings["codal_enabled"], "1")
    def _user_bot_csrf(self):
        page = self.client.get(watcher.PANEL_PATH + "/user-bot/settings")
        self.assertEqual(page.status_code, 200)
        match = re.search(rb'name="csrf-token" content="([^"]+)"', page.data)
        self.assertIsNotNone(match)
        return match.group(1).decode()

    def _save_user_bot_config(self, token="123456:ABCdefghij_0123456789-abcdefghijk"):
        csrf = self._user_bot_csrf()
        return self.client.post(watcher.PANEL_PATH + "/user-bot/settings", data={
            "csrf": csrf,
            "token": token,
            "required_channel": "@required_channel",
            "join_url": "https://t.me/required_channel",
            "tsetmc_interval": "45",
            "tsetmc_state_interval": "60",
            "codal_interval": "180",
        })

    def test_admin_can_queue_manual_reminder_for_unverified_membership_users(self):
        with tempfile.TemporaryDirectory(prefix="user-bot-manual-broadcast-") as temp_dir:
            database_path = os.path.join(temp_dir, "user-bot.sqlite3")
            with patch.object(watcher, "USER_BOT_DB_PATH", watcher.Path(database_path)):
                with patch.object(
                    watcher, "user_bot_service_status", return_value={"active": True}
                ):
                    user_db = UserBotDatabase(database_path)
                    user_db.initialize()
                    user_db.upsert_user(
                        user_id=876543211, chat_id=876543211,
                        username="not_checked", first_name="هنوز بررسی نکرده",
                    )
                    user_db.upsert_user(
                        user_id=876543212, chat_id=876543212,
                        username="confirmed", first_name="عضو تأییدشده",
                    )
                    user_db.record_membership(
                        user_id=876543212,
                        channel_id="@required_channel",
                        member_status="member",
                        is_member=True,
                        valid_until=9999999999,
                    )

                    self.login()
                    page = self.client.get(watcher.PANEL_PATH + "/user-bot/settings")
                    self.assertEqual(page.status_code, 200)
                    html = page.get_data(as_text=True)
                    self.assertIn("ارسال پیام دستی به کاربران با عضویت تأییدنشده", html)
                    self.assertIn("1 گیرنده", html)
                    self.assertIn('name="manual_message"', html)

                    csrf = self._user_bot_csrf()
                    response = self.client.post(
                        watcher.PANEL_PATH + "/user-bot/manual-broadcast",
                        data={
                            "csrf": csrf,
                            "manual_message": "برای تکمیل ثبت‌نام، عضویت کانال را بررسی کن.",
                        },
                    )
                    self.assertEqual(response.status_code, 302)
                    pending = user_db.get_pending_manual_broadcast_deliveries(limit=10)
                    self.assertEqual(len(pending), 1)
                    self.assertEqual(pending[0]["telegram_user_id"], 876543211)
                    self.assertEqual(
                        pending[0]["message"],
                        "برای تکمیل ثبت‌نام، عضویت کانال را بررسی کن.",
                    )
                    overview = user_db.get_manual_broadcast_overview()
                    self.assertEqual(overview["broadcasts"][0]["target_count"], 1)
                    self.assertEqual(overview["broadcasts"][0]["pending_count"], 1)

    def test_manual_broadcast_route_requires_active_user_bot_service(self):
        with tempfile.TemporaryDirectory(prefix="user-bot-manual-offline-") as temp_dir:
            database_path = os.path.join(temp_dir, "user-bot.sqlite3")
            with patch.object(watcher, "USER_BOT_DB_PATH", watcher.Path(database_path)):
                with patch.object(
                    watcher, "user_bot_service_status", return_value={"active": False}
                ):
                    user_db = UserBotDatabase(database_path)
                    user_db.initialize()
                    user_db.upsert_user(user_id=876543213, chat_id=876543213)
                    self.login()
                    csrf = self._user_bot_csrf()
                    response = self.client.post(
                        watcher.PANEL_PATH + "/user-bot/manual-broadcast",
                        data={"csrf": csrf, "manual_message": "پیام آزمایشی"},
                    )
                    self.assertEqual(response.status_code, 302)
                    self.assertEqual(user_db.get_manual_broadcast_overview()["broadcasts"], [])

    def test_user_bot_settings_are_separate_private_and_masked(self):
        self.login()
        token = "123456:ABCdefghij_0123456789-abcdefghijk"
        response = self._save_user_bot_config(token)
        self.assertEqual(response.status_code, 302)
        self.assertTrue(watcher.USER_BOT_CONFIG_PATH.is_file())
        self.assertEqual(watcher.USER_BOT_CONFIG_PATH.stat().st_mode & 0o777, 0o600)
        stored = watcher.USER_BOT_CONFIG_PATH.read_text(encoding="utf-8")
        self.assertIn("USER_BOT_TOKEN=" + token, stored)
        self.assertIn("USER_BOT_TSETMC_STATE_INTERVAL=60", stored)

        page = self.client.get(watcher.PANEL_PATH + "/user-bot/settings")
        html = page.get_data(as_text=True)
        self.assertNotIn(token, html)
        self.assertIn("توکن فعلی", html)
        self.assertIn("@required_channel", html)
        self.assertIn("تنظیمات ربات کاربران", html)
        self.assertRegex(
            html,
            r'name="tsetmc_state_interval" type="number" min="20" max="600" value="60"',
        )

        with watcher.db_connect() as con:
            setting_keys = {
                row["key"] for row in con.execute("SELECT key FROM settings")
            }
        self.assertNotIn("USER_BOT_TOKEN", setting_keys)
        self.assertNotIn("user_bot_token", setting_keys)

    def test_user_bot_settings_display_separated_delivery_statistics(self):
        with tempfile.TemporaryDirectory(prefix="user-bot-send-stats-") as temp_dir:
            database_path = os.path.join(temp_dir, "user-bot.sqlite3")
            with patch.object(watcher, "USER_BOT_DB_PATH", watcher.Path(database_path)):
                user_db = UserBotDatabase(database_path)
                user_db.initialize()
                user_db.record_bot_send(status="sent")
                user_db.record_bot_send(status="failed", error_type="RuntimeError")
                user_db.upsert_user(user_id=876543210, chat_id=876543210)
                now = __import__("datetime").datetime.now(
                    __import__("datetime").timezone.utc
                ).isoformat(timespec="seconds")
                with user_db.connect() as con:
                    codal_id = con.execute(
                        """INSERT INTO user_bot_messages
                           (source,external_id,ins_code,symbol,title,created_at)
                           VALUES('codal','panel-stats-codal','c1','نماد','کدال',?)""",
                        (now,),
                    ).lastrowid
                    observer_id = con.execute(
                        """INSERT INTO user_bot_messages
                           (source,external_id,ins_code,symbol,title,created_at)
                           VALUES('tsetmc','panel-stats-observer','t1','نماد','ناظر',?)""",
                        (now,),
                    ).lastrowid
                    state_id = con.execute(
                        """INSERT INTO user_bot_messages
                           (source,external_id,ins_code,symbol,title,created_at)
                           VALUES('tsetmc','state-change:panel-stats','t1','نماد','تغییر وضعیت',?)""",
                        (now,),
                    ).lastrowid
                    con.execute(
                        """INSERT INTO user_bot_deliveries
                           (message_id,telegram_user_id,status,sent_at)
                           VALUES(?,?,'sent',?)""",
                        (codal_id, 876543210, now),
                    )
                    con.execute(
                        """INSERT INTO user_bot_deliveries
                           (message_id,telegram_user_id,status,failed_at)
                           VALUES(?,?,'failed',?)""",
                        (observer_id, 876543210, now),
                    )
                    con.execute(
                        """INSERT INTO user_bot_deliveries
                           (message_id,telegram_user_id,status,sent_at)
                           VALUES(?,?,'sent',?)""",
                        (state_id, 876543210, now),
                    )

                self.login()
                response = self.client.get(watcher.PANEL_PATH + "/user-bot/settings")
                self.assertEqual(response.status_code, 200)
                html = response.get_data(as_text=True)
                self.assertIn("آمار ارسال پیام‌های ربات مستقل", html)
                self.assertIn("اطلاعیه‌های کدال", html)
                self.assertIn("پیام‌های ناظر", html)
                self.assertIn("تغییر وضعیت نمادها", html)
                self.assertIn("پیام‌های عادی ربات", html)
                self.assertIn("مجموع همه پیام‌ها", html)
                self.assertIn("ارسال موفق امروز", html)
                self.assertIn("ارسال ناموفق امروز", html)
                self.assertIn("در انتظار / تلاش مجدد", html)

    def test_empty_token_field_preserves_existing_token_and_explicit_clear_removes_it(self):
        self.login()
        token = "123456:ABCdefghij_0123456789-abcdefghijk"
        self._save_user_bot_config(token)
        csrf = self._user_bot_csrf()
        self.client.post(watcher.PANEL_PATH + "/user-bot/settings", data={
            "csrf": csrf,
            "token": "",
            "required_channel": "@required_channel",
            "join_url": "https://t.me/required_channel",
            "tsetmc_interval": "60",
            "codal_interval": "240",
        })
        stored = watcher.USER_BOT_CONFIG_PATH.read_text(encoding="utf-8")
        self.assertIn("USER_BOT_TOKEN=" + token, stored)
        self.assertIn("USER_BOT_TSETMC_INTERVAL=60", stored)

        csrf = self._user_bot_csrf()
        self.client.post(watcher.PANEL_PATH + "/user-bot/settings", data={
            "csrf": csrf,
            "token": "",
            "required_channel": "@required_channel",
            "join_url": "https://t.me/required_channel",
            "tsetmc_interval": "60",
            "codal_interval": "240",
            "clear_token": "on",
        })
        self.assertNotIn("USER_BOT_TOKEN=", watcher.USER_BOT_CONFIG_PATH.read_text(encoding="utf-8"))

    def test_user_bot_config_rejects_environment_injection_and_invalid_channel(self):
        self.login()
        csrf = self._user_bot_csrf()
        response = self.client.post(watcher.PANEL_PATH + "/user-bot/settings", data={
            "csrf": csrf,
            "token": "123456:BAD_TOKEN;EVIL=value",
            "required_channel": "@required_channel",
            "join_url": "https://t.me/required_channel",
            "tsetmc_interval": "45",
            "codal_interval": "180",
        })
        self.assertEqual(response.status_code, 302)
        self.assertFalse(watcher.USER_BOT_CONFIG_PATH.exists())

        csrf = self._user_bot_csrf()
        response = self.client.post(watcher.PANEL_PATH + "/user-bot/settings", data={
            "csrf": csrf,
            "token": "",
            "required_channel": "https://evil.example/channel",
            "join_url": "https://t.me/required_channel",
            "tsetmc_interval": "45",
            "codal_interval": "180",
        })
        self.assertEqual(response.status_code, 302)
        self.assertFalse(watcher.USER_BOT_CONFIG_PATH.exists())

    def test_user_bot_service_start_requires_complete_config_and_targets_only_its_unit(self):
        self.login()
        csrf = self._user_bot_csrf()
        with patch.object(watcher.subprocess, "run") as run_mock:
            self.client.post(
                watcher.PANEL_PATH + "/user-bot/service/start",
                data={"csrf": csrf},
            )
        run_mock.assert_not_called()

        self._save_user_bot_config()
        csrf = self._user_bot_csrf()
        completed = watcher.subprocess.CompletedProcess([], 0, stdout="", stderr="")
        with patch.object(watcher, "SYSTEMCTL_BIN", "/usr/bin/systemctl"):
            with patch.object(watcher.subprocess, "run", return_value=completed) as run_mock:
                response = self.client.post(
                    watcher.PANEL_PATH + "/user-bot/service/start",
                    data={"csrf": csrf},
                )
        self.assertEqual(response.status_code, 302)
        run_mock.assert_called_once_with(
            ["/usr/bin/systemctl", "--no-ask-password", "start", "iranstock-userbot.service"],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )


    def test_user_bot_service_actions_use_only_scoped_systemd_units(self):
        self.login()
        self._save_user_bot_config()
        completed = watcher.subprocess.CompletedProcess([], 0, stdout="", stderr="")
        expected = [
            ("start", "start", "iranstock-userbot.service"),
            ("stop", "stop", "iranstock-userbot.service"),
            ("restart", "restart", "iranstock-userbot.service"),
            ("enable", "start", "iranstock-userbot-enable.service"),
            ("disable", "start", "iranstock-userbot-disable.service"),
        ]
        with patch.object(watcher, "SYSTEMCTL_BIN", "/usr/bin/systemctl"):
            with patch.object(watcher, "sync_user_bot_proxy_snapshot"):
                with patch.object(watcher.subprocess, "run", return_value=completed) as run_mock:
                    for action, _verb, _unit in expected:
                        watcher.run_user_bot_service_action(action)

        self.assertEqual(len(run_mock.call_args_list), len(expected))
        for call, (_action, verb, unit) in zip(run_mock.call_args_list, expected):
            self.assertEqual(
                call.args[0],
                ["/usr/bin/systemctl", "--no-ask-password", verb, unit],
            )
            self.assertEqual(call.kwargs["timeout"], 20)

    def test_user_bot_service_action_rejects_unlisted_action(self):
        with self.assertRaisesRegex(ValueError, "نامعتبر"):
            watcher.run_user_bot_service_action("daemon-reload")

    def test_user_bot_api_check_reports_incompatible_mtproxy(self):
        self.login()
        self._save_user_bot_config()
        watcher.save_settings({
            "telegram_proxy": "https://t.me/proxy?server=proxy.example.com&port=443&secret=abcdef"
        })
        csrf = self._user_bot_csrf()

        with patch.object(
            watcher,
            "get_panel_telegram_proxy_pool",
            side_effect=watcher.TelegramProxyError(
                "MTProxy مستقیم برای HTTP Bot API قابل استفاده نیست."
            ),
        ):
            response = self.client.post(
                watcher.PANEL_PATH + "/user-bot/test",
                data={"csrf": csrf},
            )
        self.assertEqual(response.status_code, 302)
        page = self.client.get(watcher.PANEL_PATH + "/user-bot/settings")
        self.assertIn("MTProxy مستقیم برای HTTP Bot API قابل استفاده نیست", page.get_data(as_text=True))

    def test_user_bot_api_check_uses_shared_panel_proxy(self):
        self.login()
        self._save_user_bot_config()
        shared_proxy = "socks5h://127.0.0.1:1080"
        watcher.save_settings({"telegram_proxy": shared_proxy})
        csrf = self._user_bot_csrf()
        seen = {}

        fake_pool = object()

        class FakeAPI:
            def __init__(self, token, proxy_pool=None):
                seen["api_pool"] = proxy_pool
            def get_me(self):
                return {"id": 4242, "is_bot": True, "username": "sample_user_bot"}
            def get_chat_member(self, chat_id, user_id):
                return {"status": "administrator"}
            def close(self):
                seen["api_closed"] = True

        with patch.object(watcher, "get_panel_telegram_proxy_pool", return_value=fake_pool):
            with patch.object(watcher, "TelegramBotAPI", FakeAPI):
                response = self.client.post(
                    watcher.PANEL_PATH + "/user-bot/test",
                    data={"csrf": csrf},
                )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(seen["api_pool"], fake_pool)
        self.assertTrue(seen["api_closed"])

    def test_user_bot_saved_config_snapshots_shared_proxy_without_plaintext(self):
        self.login()
        shared_proxy = "vless://11111111-1111-4111-8111-111111111111@example.com:443?security=tls&type=ws"
        watcher.save_settings({"telegram_proxy": shared_proxy})
        self._save_user_bot_config()
        from user_bot.configuration import read_user_bot_configuration
        stored = watcher.USER_BOT_CONFIG_PATH.read_text(encoding="utf-8")
        self.assertNotIn(shared_proxy, stored)
        self.assertIn("USER_BOT_TELEGRAM_PROXY_B64=", stored)
        values = read_user_bot_configuration(watcher.USER_BOT_CONFIG_PATH)
        self.assertEqual(values["telegram_proxy"], shared_proxy)

    def test_user_bot_api_check_requires_bot_admin_channel_access(self):
        self.login()
        self._save_user_bot_config()
        csrf = self._user_bot_csrf()

        class FakeAPI:
            def __init__(self, token, proxy_pool=None):
                self.token = token
                self.proxy_pool = proxy_pool

            def close(self):
                return None

            def get_me(self):
                return {"id": 4242, "is_bot": True, "username": "sample_user_bot"}

            def get_chat_member(self, chat_id, user_id):
                return {"status": "administrator"}

        with patch.object(watcher, "TelegramBotAPI", FakeAPI):
            response = self.client.post(
                watcher.PANEL_PATH + "/user-bot/test",
                data={"csrf": csrf},
            )
        self.assertEqual(response.status_code, 302)
        page = self.client.get(watcher.PANEL_PATH + "/user-bot/settings")
        self.assertIn("دسترسی Administrator کانال تأیید شد", page.get_data(as_text=True))

        class NonAdminAPI(FakeAPI):
            def get_chat_member(self, chat_id, user_id):
                return {"status": "member"}

        csrf = self._user_bot_csrf()
        with patch.object(watcher, "TelegramBotAPI", NonAdminAPI):
            self.client.post(
                watcher.PANEL_PATH + "/user-bot/test",
                data={"csrf": csrf},
            )
        page = self.client.get(watcher.PANEL_PATH + "/user-bot/settings")
        self.assertIn("ربات مدیر کانال اجباری نیست", page.get_data(as_text=True))


    def test_user_bot_db_path_and_log_level_survive_panel_resave(self):
        self.login()
        token = "123456:ABCdefghij_0123456789-abcdefghijk"
        watcher.USER_BOT_CONFIG_PATH.write_text(
            "\n".join([
                "USER_BOT_TOKEN=\"" + token + "\"",
                "USER_BOT_REQUIRED_CHANNEL=@required_channel",
                "USER_BOT_JOIN_URL=https://t.me/required_channel",
                "USER_BOT_DB_PATH=\"/opt/iranstock-watcher/data/custom-user-bot.sqlite3\"",
                "USER_BOT_LOG_LEVEL=DEBUG",
                "USER_BOT_TSETMC_INTERVAL=45",
                "USER_BOT_CODAL_INTERVAL=180",
                "",
            ]),
            encoding="utf-8",
        )
        watcher.USER_BOT_CONFIG_PATH.chmod(0o600)
        csrf = self._user_bot_csrf()
        self.client.post(watcher.PANEL_PATH + "/user-bot/settings", data={
            "csrf": csrf,
            "token": "",
            "required_channel": "@required_channel",
            "join_url": "https://t.me/required_channel",
            "tsetmc_interval": "55",
            "codal_interval": "240",
        })
        stored = watcher.USER_BOT_CONFIG_PATH.read_text(encoding="utf-8")
        self.assertIn(
            "USER_BOT_DB_PATH=/opt/iranstock-watcher/data/custom-user-bot.sqlite3",
            stored,
        )
        self.assertIn("USER_BOT_LOG_LEVEL=DEBUG", stored)
        self.assertIn("USER_BOT_TSETMC_INTERVAL=55", stored)
        self.assertIn("USER_BOT_CODAL_INTERVAL=240", stored)
    def test_user_bot_rejects_reuse_of_manager_bot_token(self):
        self.login()
        manager_token = "654321:ManagerToken_0123456789-abcdefghijk"
        watcher.save_settings({"telegram_token": manager_token})

        csrf = self._user_bot_csrf()
        response = self.client.post(watcher.PANEL_PATH + "/user-bot/settings", data={
            "csrf": csrf,
            "token": manager_token,
            "required_channel": "@required_channel",
            "join_url": "https://t.me/required_channel",
            "tsetmc_interval": "45",
            "codal_interval": "180",
        })
        self.assertEqual(response.status_code, 302)
        self.assertFalse(watcher.USER_BOT_CONFIG_PATH.exists())
        page = self.client.get(watcher.PANEL_PATH + "/user-bot/settings")
        self.assertIn("توکن ربات کاربران باید با توکن ربات مدیر متفاوت باشد", page.get_data(as_text=True))

        watcher.USER_BOT_CONFIG_PATH.write_text(
            "\n".join([
                "USER_BOT_TOKEN=" + manager_token,
                "USER_BOT_REQUIRED_CHANNEL=@required_channel",
                "USER_BOT_JOIN_URL=https://t.me/required_channel",
                "",
            ]),
            encoding="utf-8",
        )
        watcher.USER_BOT_CONFIG_PATH.chmod(0o600)
        csrf = self._user_bot_csrf()
        with patch.object(watcher.subprocess, "run") as run_mock:
            self.client.post(
                watcher.PANEL_PATH + "/user-bot/service/start",
                data={"csrf": csrf},
            )
        run_mock.assert_not_called()


    def test_manager_settings_cannot_reuse_configured_user_bot_token(self):
        self.login()
        user_token = "654321:UserBotToken_0123456789-abcdefghijk"
        manager_token_before = watcher.get_settings().get("telegram_token", "")
        self._save_user_bot_config(user_token)

        csrf = self._user_bot_csrf()
        response = self.client.post(watcher.PANEL_PATH + "/settings", data={
            "csrf": csrf,
            "telegram_token": user_token,
            "telegram_chat_id": "",
            "telegram_tsetmc_channel_id": "",
            "telegram_codal_channel_id": "",
            "telegram_proxy": "",
            "telegram_api_id": "",
            "telegram_api_hash": "",
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(watcher.get_settings().get("telegram_token", ""), manager_token_before)
        page = self.client.get(watcher.PANEL_PATH + "/")
        self.assertIn("توکن ربات مدیر و ربات کاربران باید مستقل و متفاوت باشند", page.get_data(as_text=True))



    def test_admin_can_download_and_restore_plain_zip_full_backup(self):
        from types import SimpleNamespace

        self.login()
        user_db = UserBotDatabase(watcher.USER_BOT_DB_PATH)
        user_db.initialize()
        user_db.upsert_user(
            user_id=567890123,
            chat_id=567890123,
            username="full_backup_member",
            first_name="عضو بک‌آپ",
        )
        user_db.add_symbol(
            user_id=567890123,
            ins_code="ins-full-1",
            symbol="فملی",
            name="ملی صنایع مس ایران",
            flow="بورس",
        )
        watcher.USER_BOT_CONFIG_PATH.write_text(
            "\n".join([
                "USER_BOT_TOKEN=654321:PRIVATE_USER_BOT_TOKEN",
                "USER_BOT_REQUIRED_CHANNEL=@private_channel",
                "USER_BOT_JOIN_URL=https://t.me/private_channel",
                "USER_BOT_TSETMC_INTERVAL=45",
                "USER_BOT_CODAL_INTERVAL=180",
                "",
            ]),
            encoding="utf-8",
        )
        watcher.USER_BOT_CONFIG_PATH.chmod(0o600)
        config_before = watcher.USER_BOT_CONFIG_PATH.read_bytes()

        download = self.client.get(watcher.PANEL_PATH + "/full-backup/download")
        self.assertEqual(download.status_code, 200)
        self.assertEqual(download.mimetype, "application/zip")
        self.assertTrue(download.data.startswith(b"PK"))
        with zipfile.ZipFile(io.BytesIO(download.data), "r") as backup_zip:
            self.assertIn(
                b"PRIVATE_USER_BOT_TOKEN",
                backup_zip.read("configuration/user-bot.env"),
            )

        watcher.save_settings({"telegram_token": "654321:CHANGED_TOKEN"})
        csrf = self._user_bot_csrf()
        with patch.object(watcher, "get_worker", return_value=SimpleNamespace(running=False)):
            with patch.object(
                watcher, "user_bot_service_status",
                return_value={
                    "available": True,
                    "active_state": "inactive",
                    "enabled_state": "disabled",
                    "active": False,
                    "enabled": False,
                },
            ):
                restored = self.client.post(
                    watcher.PANEL_PATH + "/full-backup/restore",
                    data={
                        "csrf": csrf,
                        "backup_file": (io.BytesIO(download.data), "complete.zip"),
                    },
                    content_type="multipart/form-data",
                )

        self.assertEqual(restored.status_code, 302)
        self.assertEqual(watcher.get_settings()["telegram_token"], "654321:CHANGED_TOKEN")
        self.assertEqual(watcher.USER_BOT_CONFIG_PATH.read_bytes(), config_before)
        stage = watcher.FULL_BACKUP_RESTORE_DIR
        self.assertTrue((stage / "iranstock-watcher.env").is_file())
        self.assertTrue((stage / "restore-manager.sqlite3").is_file())
        self.assertTrue((stage / "restore-user-bot.sqlite3").is_file())
        self.assertTrue((stage / "restore-user-bot.env").is_file())
        self.assertIn(
            "PRIVATE_USER_BOT_TOKEN",
            (stage / "restore-user-bot.env").read_text(encoding="utf-8"),
        )
        with sqlite3.connect(stage / "restore-manager.sqlite3") as restored_db:
            self.assertEqual(
                dict(restored_db.execute("SELECT key,value FROM settings"))["telegram_token"],
                "123456:TEST_TOKEN",
            )
        with sqlite3.connect(stage / "restore-user-bot.sqlite3") as staged_user_db:
            row = staged_user_db.execute(
                "SELECT access_state FROM user_bot_users WHERE telegram_user_id=567890123"
            ).fetchone()
            self.assertEqual(row[0], "pending")
            self.assertEqual(
                staged_user_db.execute(
                    "SELECT COUNT(*) FROM user_bot_symbols WHERE telegram_user_id=567890123"
                ).fetchone()[0],
                1,
            )
        self.assertTrue((stage / "pre-restore.zip").is_file())
        restore_page = self.client.get(watcher.PANEL_PATH + "/full-backup")
        self.assertEqual(restore_page.status_code, 200)
        restore_html = restore_page.get_data(as_text=True)
        self.assertIn("sudo systemctl stop", restore_html)
        self.assertIn("restore-manager.sqlite3", restore_html)
        self.assertIn("sudo systemctl start", restore_html)

    def test_backup_bot_settings_are_private_and_not_in_backup_zip(self):
        self.login()
        csrf = self._user_bot_csrf()
        token = "654321:BackupBotToken_0123456789-abcdefghijk"
        response = self.client.post(
            watcher.PANEL_PATH + "/full-backup/telegram/save",
            data={
                "csrf": csrf,
                "bot_token": token,
                "channel_id": "-1001234567890",
                "interval_minutes": "60",
                "enabled": "on",
            },
        )
        self.assertEqual(response.status_code, 302)
        config = watcher.read_full_backup_telegram_config()
        self.assertEqual(config["bot_token"], token)
        self.assertEqual(config["channel_id"], "-1001234567890")
        self.assertEqual(config["interval_minutes"], 60)
        self.assertTrue(config["enabled"])
        self.assertEqual(
            watcher.FULL_BACKUP_TELEGRAM_CONFIG_PATH.stat().st_mode & 0o777,
            0o600,
        )

        csrf = self._user_bot_csrf()
        response = self.client.post(
            watcher.PANEL_PATH + "/full-backup/telegram/save",
            data={
                "csrf": csrf,
                "bot_token": "",
                "channel_id": "@private_backups",
                "interval_minutes": "120",
            },
        )
        self.assertEqual(response.status_code, 302)
        config = watcher.read_full_backup_telegram_config()
        self.assertEqual(config["bot_token"], token)
        self.assertEqual(config["channel_id"], "@private_backups")
        self.assertEqual(config["interval_minutes"], 120)
        self.assertFalse(config["enabled"])

        download = self.client.get(watcher.PANEL_PATH + "/full-backup/download")
        self.assertEqual(download.status_code, 200)
        with zipfile.ZipFile(io.BytesIO(download.data), "r") as backup_zip:
            archive_content = b"".join(backup_zip.read(name) for name in backup_zip.namelist())
        self.assertNotIn(token.encode(), archive_content)

        page = self.client.get(watcher.PANEL_PATH + "/full-backup")
        self.assertEqual(page.status_code, 200)
        html = page.get_data(as_text=True)
        self.assertIn("ارسال زمان‌بندی‌شده به کانال تلگرام", html)
        self.assertIn("@private_backups", html)
        self.assertNotIn(token, html)

        csrf = self._user_bot_csrf()
        response = self.client.post(
            watcher.PANEL_PATH + "/full-backup/telegram/save",
            data={
                "csrf": csrf,
                "bot_token": "",
                "channel_id": "https://t.me/c/1234567890/8080?single",
                "interval_minutes": "120",
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            watcher.read_full_backup_telegram_config()["channel_id"],
            "-1001234567890",
        )

    def test_backup_bot_rejects_private_invite_link_without_channel_id(self):
        self.login()
        csrf = self._user_bot_csrf()
        response = self.client.post(
            watcher.PANEL_PATH + "/full-backup/telegram/save",
            data={
                "csrf": csrf,
                "bot_token": "654321:BackupBotToken_0123456789-abcdefghijk",
                "channel_id": "https://t.me/+2xbNyy6oRo418080",
                "interval_minutes": "60",
                "enabled": "on",
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertFalse(watcher.FULL_BACKUP_TELEGRAM_CONFIG_PATH.exists())
        page = self.client.get(watcher.PANEL_PATH + "/full-backup")
        content = page.get_data(as_text=True)
        self.assertIn("لینک دعوت خصوصی", content)
        self.assertIn("https://t.me/c/1234567890/8080", content)

    def test_backup_bot_verification_uses_the_project_proxy_and_posts_to_its_channel(self):
        self.login()
        csrf = self._user_bot_csrf()
        token = "654321:BackupBotToken_0123456789-abcdefghijk"
        self.client.post(
            watcher.PANEL_PATH + "/full-backup/telegram/save",
            data={
                "csrf": csrf,
                "bot_token": token,
                "channel_id": "@private_backups",
                "interval_minutes": "60",
            },
        )
        shared_proxy = "socks5h://127.0.0.1:1080"
        watcher.save_settings({"telegram_proxy": shared_proxy})
        seen = {}

        fake_pool = object()

        class FakeAPI:
            def __init__(self, supplied_token, proxy_pool=None, timeout=None):
                seen["token"] = supplied_token
                seen["api_pool"] = proxy_pool
                seen["timeout"] = timeout

            def get_me(self):
                return {"id": 4242, "is_bot": True, "username": "backup_bot"}

            def get_chat_member(self, chat_id, user_id):
                seen["membership"] = (chat_id, user_id)
                return {"status": "administrator", "can_post_messages": True}

            def call(self, method, payload):
                seen["test_message"] = (method, payload)
                return {"message_id": 1}

            def close(self):
                seen["api_closed"] = True

        with patch.object(watcher, "get_panel_telegram_proxy_pool", return_value=fake_pool):
            with patch.object(watcher, "TelegramBotAPI", FakeAPI):
                csrf = self._user_bot_csrf()
                response = self.client.post(
                    watcher.PANEL_PATH + "/full-backup/telegram/test",
                    data={"csrf": csrf},
                )
        self.assertEqual(response.status_code, 302)
        self.assertIs(seen["api_pool"], fake_pool)
        self.assertEqual(seen["membership"], ("@private_backups", 4242))
        self.assertEqual(seen["test_message"][0], "sendMessage")
        self.assertEqual(seen["test_message"][1]["chat_id"], "@private_backups")
        self.assertTrue(seen["api_closed"])

        page = self.client.get(watcher.PANEL_PATH + "/full-backup")
        self.assertIn("پیام آزمایشی را با موفقیت فرستاد", page.get_data(as_text=True))

    def test_full_backup_sender_uses_shared_project_proxy_and_dedicated_bot(self):
        token = "654321:BackupBotToken_0123456789-abcdefghijk"
        watcher.save_full_backup_telegram_config({
            "bot_token": token,
            "channel_id": "-1001234567890",
            "interval_minutes": "60",
        })
        watcher.save_settings({"telegram_proxy": "https://proxy.example.com:8443"})
        seen = {}

        fake_pool = object()

        class FakeAPI:
            def __init__(self, supplied_token, proxy_pool=None, timeout=None):
                seen["token"] = supplied_token
                seen["proxy_pool"] = proxy_pool
                seen["timeout"] = timeout

            def send_document(self, chat_id, filename, payload, caption=""):
                seen["document"] = (chat_id, filename, payload, caption)
                return {"message_id": 99}

            def close(self):
                seen["api_closed"] = True

        with patch.object(watcher, "_full_backup_bytes", return_value=b"PK\\x03\\x04backup"):
            with patch.object(watcher, "get_panel_telegram_proxy_pool", return_value=fake_pool):
                with patch.object(watcher, "TelegramBotAPI", FakeAPI):
                    result = watcher.send_full_backup_to_telegram()

        self.assertIs(seen["proxy_pool"], fake_pool)
        self.assertEqual(seen["token"], token)
        self.assertEqual(seen["document"][0], "-1001234567890")
        self.assertEqual(seen["document"][2], b"PK\\x03\\x04backup")
        self.assertEqual(result["message_id"], 99)
        self.assertTrue(seen["api_closed"])

    def test_full_backup_sender_rejects_documents_over_telegram_limit(self):
        token = "654321:BackupBotToken_0123456789-abcdefghijk"
        watcher.save_full_backup_telegram_config({
            "bot_token": token,
            "channel_id": "-1001234567890",
            "interval_minutes": "60",
        })
        oversized = b"x" * (watcher.FULL_BACKUP_TELEGRAM_MAX_BYTES + 1)
        with patch.object(watcher, "_full_backup_bytes", return_value=oversized):
            with patch.object(watcher, "TelegramProxyManager") as proxy_mock:
                with self.assertRaisesRegex(watcher.FullBackupError, "۵۰ مگابایت"):
                    watcher.send_full_backup_to_telegram()
        proxy_mock.assert_not_called()

    def test_manual_full_backup_request_is_queued_for_background_sender(self):
        self.login()
        watcher.save_full_backup_telegram_config({
            "bot_token": "654321:BackupBotToken_0123456789-abcdefghijk",
            "channel_id": "-1001234567890",
            "interval_minutes": "60",
        })
        csrf = self._user_bot_csrf()
        with patch.object(watcher.full_backup_telegram_scheduler, "start", return_value=True):
            response = self.client.post(
                watcher.PANEL_PATH + "/full-backup/telegram/send-now",
                data={"csrf": csrf},
            )
        self.assertEqual(response.status_code, 302)
        self.assertTrue(watcher.state_get("full_backup_manual_requested"))

    def test_full_backup_restore_refuses_enabled_user_bot(self):
        from types import SimpleNamespace

        self.login()
        csrf = self._user_bot_csrf()
        with patch.object(watcher, "get_worker", return_value=SimpleNamespace(running=False)):
            with patch.object(
                watcher, "user_bot_service_status",
                return_value={
                    "available": True,
                    "active_state": "inactive",
                    "enabled_state": "enabled",
                    "active": False,
                    "enabled": True,
                },
            ):
                response = self.client.post(
                    watcher.PANEL_PATH + "/full-backup/restore",
                    data={"csrf": csrf},
                    content_type="multipart/form-data",
                )
        self.assertEqual(response.status_code, 302)
        page = self.client.get(watcher.PANEL_PATH + "/full-backup")
        self.assertIn("inactive و disabled", page.get_data(as_text=True))


    def test_alerts_page_is_authenticated_and_mentions_shared_proxy(self):
        response = self.client.get(watcher.PANEL_PATH + "/alerts")
        self.assertEqual(response.status_code, 302)
        self.login()
        response = self.client.get(watcher.PANEL_PATH + "/alerts")
        self.assertEqual(response.status_code, 200)
        page = response.get_data(as_text=True)
        self.assertIn("هشدارهای تلگرام", page)
        self.assertIn("پراکسی عمومی", page)
        self.assertNotIn('name="telegram_proxy"', page)

    def test_alert_bot_configuration_is_private_and_separate(self):
        self.login()
        page = self.client.get(watcher.PANEL_PATH + "/alerts")
        csrf = re.search(rb'name="csrf" value="([^"]+)"', page.data).group(1).decode()
        token = "7654321:AlertBotToken_abcdefghijklmnopqrstuvwxyz"
        response = self.client.post(
            watcher.PANEL_PATH + "/alerts/save",
            data={"csrf": csrf, "bot_token": token, "chat_id": "99887766", "enabled": "on"},
        )
        self.assertEqual(response.status_code, 302)
        config = watcher.read_alert_telegram_config()
        self.assertEqual(config["bot_token"], token)
        self.assertEqual(config["chat_id"], "99887766")
        self.assertTrue(config["enabled"])
        self.assertEqual(os.stat(watcher.ALERT_TELEGRAM_CONFIG_PATH).st_mode & 0o777, 0o600)
        watcher.save_settings({"telegram_token": token})
        with self.assertRaisesRegex(ValueError, "مستقل"):
            watcher.save_alert_telegram_config({
                "bot_token": token,
                "chat_id": "99887766",
                "enabled": "on",
            })

    def test_alert_bot_test_message_uses_only_the_shared_panel_proxy(self):
        token = "7654321:AlertBotToken_abcdefghijklmnopqrstuvwxyz"
        watcher.save_alert_telegram_config({
            "bot_token": token, "chat_id": "99887766", "enabled": "on",
        })
        shared_proxy = "hysteria2://shared-proxy.example:443?auth=sample"
        watcher.save_settings({
            "telegram_proxy": shared_proxy,
            "telegram_api_id": "123456",
            "telegram_api_hash": "shared-api-hash",
        })
        with patch.object(watcher, "send_telegram_batch") as sender:
            watcher.send_alert_test_message()
        settings, destination, messages = sender.call_args.args
        self.assertEqual(settings["telegram_token"], token)
        self.assertEqual(settings["telegram_proxy"], shared_proxy)
        self.assertEqual(settings["telegram_api_id"], "123456")
        self.assertEqual(settings["telegram_api_hash"], "shared-api-hash")
        self.assertEqual(destination, "99887766")
        self.assertIn("پراکسی", messages[0])

    def test_alert_deduplication_and_recovery_are_persisted(self):
        watcher.save_alert_telegram_config({
            "bot_token": "7654321:AlertBotToken_abcdefghijklmnopqrstuvwxyz",
            "chat_id": "99887766",
            "enabled": "on",
        })
        watcher.report_alert("test.problem", "خطای آزمایشی", "نمونه خطا")
        watcher.report_alert("test.problem", "خطای آزمایشی", "تکرار خطا")
        with watcher.db_connect() as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM alert_outbox").fetchone()[0], 1)
        watcher.resolve_alert("test.problem", "مشکل آزمایشی رفع شد.")
        with watcher.db_connect() as con:
            rows = con.execute(
                "SELECT severity,title FROM alert_outbox ORDER BY id"
            ).fetchall()
        self.assertEqual([row["severity"] for row in rows], ["ERROR", "RECOVERY"])
        self.assertIn("رفع شد", rows[-1]["title"])

    def test_alert_outbox_retries_and_uses_shared_proxy_after_failure(self):
        token = "7654321:AlertBotToken_abcdefghijklmnopqrstuvwxyz"
        watcher.save_alert_telegram_config({
            "bot_token": token, "chat_id": "99887766", "enabled": "on",
        })
        shared_proxy = "socks5h://shared-proxy.example:1080"
        watcher.save_settings({"telegram_proxy": shared_proxy})
        watcher.enqueue_alert_message("test.retry", "ERROR", "هشدار آزمایشی", "جزئیات")
        with patch.object(watcher, "send_telegram_batch", side_effect=RuntimeError("network down")) as sender:
            watcher.alert_outbox_worker.deliver_one()
        first_settings = sender.call_args.args[0]
        self.assertEqual(first_settings["telegram_token"], token)
        self.assertEqual(first_settings["telegram_proxy"], shared_proxy)
        with watcher.db_connect() as con:
            row = con.execute("SELECT status,attempts FROM alert_outbox").fetchone()
            self.assertEqual(row["status"], "pending")
            self.assertEqual(row["attempts"], 1)
            con.execute("UPDATE alert_outbox SET next_attempt=0")
        with patch.object(watcher, "send_telegram_batch") as sender:
            watcher.alert_outbox_worker.deliver_one()
        second_settings = sender.call_args.args[0]
        self.assertEqual(second_settings["telegram_token"], token)
        self.assertEqual(second_settings["telegram_proxy"], shared_proxy)
        with watcher.db_connect() as con:
            row = con.execute("SELECT status FROM alert_outbox").fetchone()
            self.assertEqual(row["status"], "sent")



if __name__ == "__main__":
    unittest.main()
