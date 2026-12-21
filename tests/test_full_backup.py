from __future__ import annotations

import hashlib
import io
import json
import os
import sqlite3
import tempfile
import zipfile
import unittest
from pathlib import Path

from full_backup import (
    FullBackupError,
    create_full_backup,
    restore_full_backup,
)
from user_bot.database import UserBotDatabase


class FullBackupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.source = self.root / "source"
        self.target = self.root / "target"
        self.source.mkdir()
        self.target.mkdir()

        self.manager_source = self.source / "iranstock.sqlite3"
        self.user_source = self.source / "user-bot.sqlite3"
        self.config_source = self.source / "user-bot.env"
        with sqlite3.connect(self.manager_source) as con:
            con.executescript("""
                CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE watchlist (
                    ins_code TEXT PRIMARY KEY, symbol TEXT NOT NULL, name TEXT DEFAULT '',
                    flow TEXT DEFAULT '', added_at TEXT NOT NULL
                );
                CREATE TABLE state (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT NOT NULL,
                    external_id TEXT NOT NULL, symbol TEXT NOT NULL, title TEXT NOT NULL,
                    body TEXT DEFAULT '', published_at TEXT DEFAULT '', url TEXT DEFAULT '',
                    created_at TEXT NOT NULL, UNIQUE(source,external_id)
                );
                CREATE TABLE deliveries (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, message_id INTEGER NOT NULL,
                    destination TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
                    attempts INTEGER NOT NULL DEFAULT 0, next_attempt REAL NOT NULL DEFAULT 0,
                    last_error TEXT DEFAULT '', sent_at TEXT DEFAULT ''
                );
                INSERT INTO settings(key,value) VALUES
                    ('telegram_token','123456:MANAGER_SECRET_TOKEN'),
                    ('telegram_chat_id','111222333'),
                    ('telegram_tsetmc_channel_id','@observer_secret'),
                    ('telegram_codal_channel_id','@codal_secret'),
                    ('telegram_proxy','socks5://backup-user:backup-password@example.test:1080');
                INSERT INTO watchlist(ins_code,symbol,name,flow,added_at)
                    VALUES('ins-1','فولاد','فولاد مبارکه','بورس','2026-12-01');
                INSERT INTO state(key,value) VALUES('monitor_enabled','true');
                INSERT INTO messages(source,external_id,symbol,title,body,published_at,url,created_at)
                    VALUES('tsetmc','event-1','فولاد','عنوان محفوظ','متن','1405/09/20','https://example.test','2026-12-18');
                INSERT INTO deliveries(message_id,destination,status,attempts)
                    VALUES(1,'111222333','pending',0);
            """)

        user_db = UserBotDatabase(self.user_source)
        user_db.initialize()
        user_db.upsert_user(
            user_id=998877665,
            chat_id=998877665,
            username="backup_user",
            first_name="کاربر پشتیبان",
        )
        user_db.add_symbol(
            user_id=998877665,
            ins_code="ins-user-1",
            symbol="فملی",
            name="ملی صنایع مس ایران",
            flow="بورس",
        )
        with user_db.connect() as con:
            con.execute(
                """INSERT INTO user_bot_messages
                   (source,external_id,ins_code,symbol,title,body,published_at,url,published_epoch,created_at)
                   VALUES('tsetmc','user-event-1','ins-user-1','فملی','پیام کاربران','','1405/09/20','',1790000000,'2026-12-18')"""
            )
            message_id = con.execute(
                "SELECT id FROM user_bot_messages WHERE external_id='user-event-1'"
            ).fetchone()["id"]
            con.execute(
                """INSERT INTO user_bot_deliveries
                   (message_id,telegram_user_id,status,attempts,next_attempt,eligible_after,last_error,sent_at)
                   VALUES(?,998877665,'pending',0,0,0,'','')""",
                (message_id,),
            )

        self.config_source.write_text(
            "\n".join([
                "USER_BOT_TOKEN=654321:USERBOT_SECRET_TOKEN",
                "USER_BOT_REQUIRED_CHANNEL=@private_required_channel",
                "USER_BOT_JOIN_URL=https://t.me/private_required_channel",
                "USER_BOT_TSETMC_INTERVAL=45",
                "USER_BOT_CODAL_INTERVAL=180",
                "USER_BOT_DB_PATH=/opt/iranstock-watcher/data/user-bot.sqlite3",
                "USER_BOT_LOG_LEVEL=INFO",
                "USER_BOT_TELEGRAM_PROXY_B64=c29ja3M1Oi8vZXhhbXBsZS50ZXN0OjEwODA=",
                "",
            ]),
            encoding="utf-8",
        )
        self.environment = {
            "APP_PORT": "8085",
            "PANEL_PATH": "/private-panel-path",
            "ADMIN_USER": "secret-admin",
            "ADMIN_PASSWORD_HASH": "scrypt:32768:8:1$secret-hash",
            "SESSION_SECRET": "secret-session-value",
            "DATA_DIR": "/old/server/data",
            "DB_PATH": "/old/server/data/iranstock.sqlite3",
            "TZ": "Asia/Tehran",
        }

    def tearDown(self):
        self.temp.cleanup()

    def make_backup(self):
        return create_full_backup(
            manager_db_path=self.manager_source,
            user_bot_db_path=self.user_source,
            user_bot_config_path=self.config_source,
            environment=self.environment,
            app_version="test-commit",
        )

    def test_plain_zip_backup_contains_sensitive_data_and_restore_keeps_history(self):
        backup = self.make_backup()
        self.assertTrue(backup.startswith(b"PK"))
        with zipfile.ZipFile(io.BytesIO(backup), "r") as archive:
            contents = {name: archive.read(name) for name in archive.namelist()}
        self.assertIn(b"MANAGER_SECRET_TOKEN", contents["databases/manager.sqlite3"])
        self.assertIn(b"USERBOT_SECRET_TOKEN", contents["configuration/user-bot.env"])
        self.assertIn(b"secret-session-value", contents["system/panel-environment.json"])
        self.assertIn(b"private_required_channel", contents["configuration/user-bot.env"])

        manager_target = self.target / "iranstock.sqlite3"
        user_target = self.target / "user-bot.sqlite3"
        config_target = self.target / "user-bot.env"
        recovery_dir = self.target / "full-backup-restore"

        result = restore_full_backup(
            backup,
            manager_db_path=manager_target,
            user_bot_db_path=user_target,
            user_bot_config_path=config_target,
            recovery_dir=recovery_dir,
            current_environment={"APP_PORT": "8085", "PANEL_PATH": "/new-panel-path"},
        )
        self.assertEqual(result["app_version"], "test-commit")
        self.assertFalse(manager_target.exists())
        self.assertFalse(user_target.exists())
        self.assertFalse(config_target.exists())
        staged_manager = recovery_dir / "restore-manager.sqlite3"
        staged_user = recovery_dir / "restore-user-bot.sqlite3"
        staged_config = recovery_dir / "restore-user-bot.env"
        restored_config = staged_config.read_text(encoding="utf-8")
        self.assertIn("USER_BOT_TOKEN=654321:USERBOT_SECRET_TOKEN", restored_config)
        self.assertIn("USER_BOT_DB_PATH=" + str(user_target), restored_config)
        self.assertEqual(stat_mode(staged_config), 0o600)

        with sqlite3.connect(staged_manager) as con:
            settings = dict(con.execute("SELECT key,value FROM settings"))
            self.assertEqual(settings["telegram_token"], "123456:MANAGER_SECRET_TOKEN")
            self.assertEqual(settings["telegram_tsetmc_channel_id"], "@observer_secret")
            self.assertEqual(settings["telegram_codal_channel_id"], "@codal_secret")
            self.assertEqual(
                con.execute("SELECT symbol FROM watchlist WHERE ins_code='ins-1'").fetchone()[0],
                "فولاد",
            )
            self.assertEqual(
                con.execute("SELECT title FROM messages WHERE external_id='event-1'").fetchone()[0],
                "عنوان محفوظ",
            )
            self.assertEqual(
                con.execute("SELECT status FROM deliveries WHERE message_id=1").fetchone()[0],
                "skipped",
            )
            self.assertEqual(
                con.execute("SELECT value FROM state WHERE key='monitor_enabled'").fetchone()[0],
                "false",
            )

        with sqlite3.connect(staged_user) as con:
            self.assertEqual(
                con.execute(
                    "SELECT symbol FROM user_bot_symbols WHERE telegram_user_id=998877665"
                ).fetchone()[0],
                "فملی",
            )
            self.assertEqual(
                con.execute(
                    "SELECT title FROM user_bot_messages WHERE external_id='user-event-1'"
                ).fetchone()[0],
                "پیام کاربران",
            )
            self.assertEqual(
                con.execute(
                    "SELECT status FROM user_bot_deliveries WHERE telegram_user_id=998877665"
                ).fetchone()[0],
                "skipped",
            )
            self.assertEqual(
                con.execute(
                    "SELECT access_state FROM user_bot_users WHERE telegram_user_id=998877665"
                ).fetchone()[0],
                "pending",
            )
            self.assertEqual(
                con.execute("SELECT COUNT(*) FROM user_bot_memberships").fetchone()[0],
                0,
            )

        staged_env = (recovery_dir / "iranstock-watcher.env").read_text(encoding="utf-8")
        self.assertIn('ADMIN_USER="secret-admin"', staged_env)
        self.assertIn('SESSION_SECRET="secret-session-value"', staged_env)
        self.assertIn(f'DB_PATH="{manager_target}"', staged_env)
        self.assertIn(f'DATA_DIR="{self.target}"', staged_env)
        self.assertNotIn("MANAGER_SECRET_TOKEN", staged_env)

    def test_tampered_zip_backup_is_rejected_without_writing(self):
        backup = self.make_backup()
        with zipfile.ZipFile(io.BytesIO(backup), "r") as source:
            members = {name: source.read(name) for name in source.namelist()}
        changed_database = bytearray(members["databases/manager.sqlite3"])
        changed_database[100] ^= 0x01
        members["databases/manager.sqlite3"] = bytes(changed_database)

        tampered_io = io.BytesIO()
        with zipfile.ZipFile(tampered_io, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for name, data in members.items():
                archive.writestr(name, data)

        with self.assertRaises(FullBackupError):
            restore_full_backup(
                tampered_io.getvalue(),
                manager_db_path=self.target / "iranstock.sqlite3",
                user_bot_db_path=self.target / "user-bot.sqlite3",
                user_bot_config_path=self.target / "user-bot.env",
                recovery_dir=self.target / "restore",
            )
        self.assertFalse((self.target / "iranstock.sqlite3").exists())

    def test_non_zip_file_is_rejected_without_writing(self):
        with self.assertRaises(FullBackupError):
            restore_full_backup(
                b"not a zip file",
                manager_db_path=self.target / "iranstock.sqlite3",
                user_bot_db_path=self.target / "user-bot.sqlite3",
                user_bot_config_path=self.target / "user-bot.env",
                recovery_dir=self.target / "restore",
            )
        self.assertFalse((self.target / "iranstock.sqlite3").exists())

    def test_missing_manager_database_prevents_a_partial_backup(self):
        with self.assertRaises(FullBackupError):
            create_full_backup(
                manager_db_path=self.target / "missing.sqlite3",
                user_bot_db_path=self.user_source,
                user_bot_config_path=self.config_source,
            )


def stat_mode(path: Path) -> int:
    import stat
    return stat.S_IMODE(path.stat().st_mode)


    def test_restore_suppresses_stale_alerts_and_user_bot_running_expectation(self):
        with sqlite3.connect(self.manager_source) as con:
            con.executescript("""
                CREATE TABLE alert_outbox (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    event_key TEXT NOT NULL,
                    severity TEXT NOT NULL,
                    title TEXT NOT NULL,
                    detail TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'pending',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    next_attempt REAL NOT NULL DEFAULT 0,
                    sent_at TEXT DEFAULT '',
                    last_error TEXT DEFAULT ''
                );
                INSERT INTO state(key,value) VALUES('alerts_user_bot_expected_running','true');
                INSERT INTO alert_outbox
                    (created_at,event_key,severity,title,detail,status,attempts,next_attempt)
                    VALUES('2026-12-22T01:00:00','test.event','ERROR','old alert','old detail','pending',0,0);
            """)
        backup = self.make_backup()
        recovery_dir = self.target / "restore-with-alerts"
        restore_full_backup(
            backup,
            manager_db_path=self.target / "manager-alerts.sqlite3",
            user_bot_db_path=self.target / "user-alerts.sqlite3",
            user_bot_config_path=self.target / "user-alerts.env",
            recovery_dir=recovery_dir,
            current_environment=self.environment,
        )
        staged = recovery_dir / "restore-manager.sqlite3"
        with sqlite3.connect(staged) as con:
            self.assertEqual(
                con.execute(
                    "SELECT value FROM state WHERE key='alerts_user_bot_expected_running'"
                ).fetchone()[0],
                "false",
            )
            row = con.execute(
                "SELECT status,attempts,last_error FROM alert_outbox"
            ).fetchone()
        self.assertEqual(row[0], "skipped")
        self.assertEqual(row[1], 1)
        self.assertIn("suppressed", row[2])



if __name__ == "__main__":
    unittest.main()
