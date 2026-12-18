import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from user_bot.bot import BotConfig, UserBot
from user_bot.database import UserBotDatabase
from user_bot.telegram_api import TelegramAPIError


class FakeTelegramAPI:
    def __init__(self, member=None, member_error=None):
        self.member = member or {"status": "member"}
        self.member_error = member_error
        self.messages = []
        self.callbacks = []
        self.member_calls = []

    def get_me(self):
        return {"id": 123, "is_bot": True}

    def get_chat_member(self, channel_id, user_id):
        self.member_calls.append((channel_id, user_id))
        if self.member_error:
            raise self.member_error
        return self.member

    def send_message(self, chat_id, text, reply_markup=None):
        self.messages.append((chat_id, text, reply_markup))
        return {"message_id": len(self.messages)}

    def answer_callback_query(self, callback_query_id, text=""):
        self.callbacks.append((callback_query_id, text))
        return True

    def get_updates(self, *, offset, timeout=25):
        return []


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
        self.assertEqual(self.api.callbacks, [("callback-1", "")])
        self.assertTrue(self.db.has_valid_membership(
            10101, "@required_channel", __import__("time").time()
        ))
        with self.db.connect() as con:
            user = con.execute(
                "SELECT access_state FROM user_bot_users WHERE telegram_user_id=10101"
            ).fetchone()
        self.assertEqual(user["access_state"], "active")
        self.assertIn("تأیید شد", self.api.messages[-1][1])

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

    def press_callback(self, user_id: int, update_id: int, data: str):
        self.bot.process_update({
            "update_id": update_id,
            "callback_query": {
                "id": f"callback-{update_id}",
                "data": data,
                "from": {"id": user_id},
                "message": {"chat": {"id": user_id, "type": "private"}},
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
        self.assertEqual(self.db.get_user_state(10101, "pending_action"), "")
        candidate = self.db.get_symbol_candidate(
            user_id=10101, ins_code="ins-101", now=__import__("time").time()
        )
        self.assertEqual(candidate["symbol"], "فولاد")

        self.press_callback(10101, 23, "symbol:add:ins-101")
        self.assertEqual(
            [x["symbol"] for x in self.db.get_user_symbols(10101)],
            ["فولاد"],
        )
        self.assertTrue(any("به فهرست شخصی تو اضافه شد" in item[1] for item in self.api.messages))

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
        self.assertTrue(any("منقضی شده" in item[1] for item in self.api.messages))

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

    def test_environment_configuration_requires_https_tme_join_url(self):
        with patch.dict("os.environ", {
            "USER_BOT_TOKEN": "123456:TEST_TOKEN",
            "USER_BOT_REQUIRED_CHANNEL": "@required_channel",
            "USER_BOT_JOIN_URL": "http://t.me/required_channel",
            "USER_BOT_DB_PATH": str(self.user_db_path),
        }, clear=False):
            with self.assertRaises(RuntimeError):
                BotConfig.from_env()


if __name__ == "__main__":
    unittest.main()
