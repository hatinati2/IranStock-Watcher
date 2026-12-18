import json
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path

from user_bot.backup import (
    UserBotBackupError,
    export_user_bot_backup,
    restore_user_bot_backup,
)
from user_bot.database import UserBotDatabase


class UserBotBackupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="iranstock-userbot-backup-")
        self.root = Path(self.temp.name)
        self.source_path = self.root / "source.sqlite3"
        self.target_path = self.root / "target.sqlite3"
        self.source = UserBotDatabase(self.source_path)
        self.source.initialize()
        self.target = UserBotDatabase(self.target_path)
        self.target.initialize()

    def tearDown(self):
        self.temp.cleanup()

    def test_backup_contains_users_and_symbols_but_excludes_runtime_and_secrets(self):
        self.source.upsert_user(
            user_id=10101, chat_id=10101, username="member", first_name="Member"
        )
        self.source.record_membership(
            user_id=10101,
            channel_id="@required",
            member_status="member",
            is_member=True,
            valid_until=time.time() + 300,
        )
        self.source.add_symbol(
            user_id=10101, ins_code="ins-a", symbol="فولاد",
            name="فولاد مبارکه", flow="بورس",
        )
        self.source.set_user_state(10101, "pending_action", "search_symbol")
        with self.source.connect() as con:
            con.execute(
                """INSERT INTO user_bot_state(key,value)
                   VALUES('telegram_proxy','socks5://secret-proxy')"""
            )
            con.execute(
                """INSERT INTO user_bot_messages
                   (source,external_id,ins_code,symbol,title,published_at,url,published_epoch,created_at)
                   VALUES('tsetmc','history-1','ins-a','فولاد','گزارش','','',?,?)""",
                (time.time(), datetime.now(timezone.utc).isoformat()),
            )
        payload = export_user_bot_backup(self.source_path)
        decoded = json.loads(payload.decode("utf-8"))

        self.assertEqual(decoded["format"], "iranstock-user-bot-members")
        self.assertEqual(decoded["version"], 1)
        self.assertEqual(len(decoded["users"]), 1)
        self.assertEqual(decoded["users"][0]["telegram_user_id"], 10101)
        self.assertEqual(decoded["users"][0]["symbols"][0]["symbol"], "فولاد")
        self.assertNotIn("socks5://secret-proxy", payload.decode("utf-8"))
        self.assertNotIn("pending_action", payload.decode("utf-8"))
        self.assertNotIn("history-1", payload.decode("utf-8"))
        self.assertNotIn("token", payload.decode("utf-8").lower())

    def test_restore_merges_users_and_symbols_and_rechecks_membership(self):
        self.source.upsert_user(
            user_id=20202, chat_id=20202, username="restored", first_name="Restored"
        )
        self.source.add_symbol(
            user_id=20202, ins_code="ins-x", symbol="خودرو", name="ایران خودرو"
        )
        self.source.add_symbol(
            user_id=20202, ins_code="ins-y", symbol="فملی", name="ملی مس"
        )
        self.source.record_membership(
            user_id=20202,
            channel_id="@old_channel",
            member_status="member",
            is_member=True,
            valid_until=time.time() + 300,
        )
        self.target.upsert_user(
            user_id=30303, chat_id=30303, username="keep-me", first_name="Existing"
        )
        self.target.add_symbol(
            user_id=30303, ins_code="keep", symbol="شستا", name="شستا"
        )
        self.target.upsert_user(
            user_id=20202, chat_id=20202, username="old-target", first_name="Old Target"
        )
        self.target.add_symbol(
            user_id=20202, ins_code="old-extra", symbol="نماد اضافی", name="قدیمی"
        )

        payload = export_user_bot_backup(self.source_path)
        result = restore_user_bot_backup(self.target_path, payload)
        self.assertEqual(result, {"users": 1, "symbols": 2})

        self.assertEqual(
            {item["symbol"] for item in self.target.get_user_symbols(20202)},
            {"خودرو", "فملی"},
        )
        self.assertEqual(
            [item["symbol"] for item in self.target.get_user_symbols(30303)],
            ["شستا"],
        )
        self.assertFalse(
            self.target.has_valid_membership(20202, "@old_channel", time.time())
        )
        with self.target.connect() as con:
            user = con.execute(
                "SELECT access_state FROM user_bot_users WHERE telegram_user_id=20202"
            ).fetchone()
            memberships = con.execute(
                "SELECT COUNT(*) FROM user_bot_memberships WHERE telegram_user_id=20202"
            ).fetchone()[0]
            added_at = con.execute(
                "SELECT MIN(added_at) FROM user_bot_symbols WHERE telegram_user_id=20202"
            ).fetchone()[0]
            message_count = con.execute(
                "SELECT COUNT(*) FROM user_bot_messages"
            ).fetchone()[0]
            delivery_count = con.execute(
                "SELECT COUNT(*) FROM user_bot_deliveries"
            ).fetchone()[0]
        self.assertEqual(user["access_state"], "pending")
        self.assertEqual(memberships, 0)
        restored_epoch = datetime.fromisoformat(added_at).timestamp()
        self.assertLessEqual(abs(restored_epoch - time.time()), 5)
        self.assertEqual(message_count, 0)
        self.assertEqual(delivery_count, 0)

    def test_restore_suppresses_existing_pending_delivery_for_imported_user(self):
        self.source.upsert_user(user_id=40404, chat_id=40404)
        self.source.add_symbol(
            user_id=40404, ins_code="ins-a", symbol="فولاد"
        )
        payload = export_user_bot_backup(self.source_path)

        self.target.upsert_user(user_id=40404, chat_id=40404)
        self.target.add_symbol(user_id=40404, ins_code="ins-a", symbol="فولاد")
        with self.target.connect() as con:
            cursor = con.execute(
                """INSERT INTO user_bot_messages
                   (source,external_id,ins_code,symbol,title,published_at,url,published_epoch,created_at)
                   VALUES('tsetmc','queued','ins-a','فولاد','قدیمی','','',?,?)""",
                (time.time() + 10, datetime.now(timezone.utc).isoformat()),
            )
            con.execute(
                """INSERT INTO user_bot_deliveries
                   (message_id,telegram_user_id,status,eligible_after)
                   VALUES(?,40404,'pending',?)""",
                (cursor.lastrowid, time.time()),
            )
        restore_user_bot_backup(self.target_path, payload)
        with self.target.connect() as con:
            status = con.execute(
                "SELECT status FROM user_bot_deliveries"
            ).fetchone()["status"]
        self.assertEqual(status, "skipped")

    def test_invalid_or_tampered_backup_is_rejected_without_partial_restore(self):
        self.source.upsert_user(user_id=50505, chat_id=50505)
        self.source.add_symbol(
            user_id=50505, ins_code="ins-a", symbol="نماد"
        )
        decoded = json.loads(export_user_bot_backup(self.source_path).decode("utf-8"))
        decoded["users"][0]["symbols"][0]["symbol"] = "دستکاری"
        corrupted = json.dumps(decoded, ensure_ascii=False).encode("utf-8")

        with self.assertRaises(UserBotBackupError):
            restore_user_bot_backup(self.target_path, corrupted)
        with self.target.connect() as con:
            count = con.execute(
                "SELECT COUNT(*) FROM user_bot_users"
            ).fetchone()[0]
        self.assertEqual(count, 0)

    def test_backup_rejects_missing_database(self):
        with self.assertRaises(UserBotBackupError):
            export_user_bot_backup(self.root / "missing.sqlite3")


if __name__ == "__main__":
    unittest.main()
