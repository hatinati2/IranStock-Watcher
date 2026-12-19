"""Isolated SQLite storage for the end-user Telegram bot.

This database is deliberately separate from the manager's existing iranstock.db.
"""
from __future__ import annotations

import json
import re
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator


MAX_NOTIFICATION_AGE_SECONDS = 72 * 60 * 60


def _iso_epoch(value) -> float | None:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    except (TypeError, ValueError, OverflowError):
        return None


_SENSITIVE_LOG_KEYS = re.compile(r"(token|secret|password|api[_-]?hash|authorization|cookie|credential)", re.IGNORECASE)


def _normalized_symbol_key(value) -> str:
    translation = str.maketrans({"ي": "ی", "ى": "ی", "ك": "ک", "‌": "", "‍": ""})
    return re.sub(r"\s+", "", str(value or "").translate(translation)).lower()


def _redact_log_value(value):
    if isinstance(value, dict):
        return {
            str(key): "[REDACTED]" if _SENSITIVE_LOG_KEYS.search(str(key)) else _redact_log_value(item)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_redact_log_value(item) for item in value]
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)[:500]


class UserBotDatabase:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        con = sqlite3.connect(self.path, timeout=30)
        try:
            con.row_factory = sqlite3.Row
            con.execute("PRAGMA foreign_keys=ON")
            con.execute("PRAGMA journal_mode=WAL")
            yield con
            con.commit()
        except Exception:
            con.rollback()
            raise
        finally:
            con.close()

    def initialize(self) -> None:
        with self.connect() as con:
            con.executescript("""
                CREATE TABLE IF NOT EXISTS user_bot_users (
                    telegram_user_id INTEGER PRIMARY KEY,
                    chat_id INTEGER NOT NULL,
                    username TEXT NOT NULL DEFAULT '',
                    first_name TEXT NOT NULL DEFAULT '',
                    access_state TEXT NOT NULL DEFAULT 'pending'
                        CHECK(access_state IN ('pending','active','blocked')),
                    created_at TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS user_bot_memberships (
                    telegram_user_id INTEGER PRIMARY KEY,
                    channel_id TEXT NOT NULL,
                    member_status TEXT NOT NULL DEFAULT 'unknown',
                    is_member INTEGER NOT NULL DEFAULT 0 CHECK(is_member IN (0,1)),
                    checked_at TEXT NOT NULL,
                    valid_until REAL NOT NULL DEFAULT 0,
                    last_error_code INTEGER,
                    FOREIGN KEY(telegram_user_id)
                        REFERENCES user_bot_users(telegram_user_id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS user_bot_symbols (
                    telegram_user_id INTEGER NOT NULL,
                    ins_code TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    name TEXT NOT NULL DEFAULT '',
                    flow TEXT NOT NULL DEFAULT '',
                    added_at TEXT NOT NULL,
                    PRIMARY KEY(telegram_user_id, ins_code),
                    FOREIGN KEY(telegram_user_id)
                        REFERENCES user_bot_users(telegram_user_id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_user_bot_symbols_ins_code
                    ON user_bot_symbols(ins_code);

                CREATE TABLE IF NOT EXISTS user_bot_symbol_candidates (
                    telegram_user_id INTEGER NOT NULL,
                    ins_code TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    name TEXT NOT NULL DEFAULT '',
                    flow TEXT NOT NULL DEFAULT '',
                    expires_at REAL NOT NULL,
                    PRIMARY KEY(telegram_user_id, ins_code),
                    FOREIGN KEY(telegram_user_id)
                        REFERENCES user_bot_users(telegram_user_id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS user_bot_user_state (
                    telegram_user_id INTEGER NOT NULL,
                    key TEXT NOT NULL,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY(telegram_user_id, key),
                    FOREIGN KEY(telegram_user_id)
                        REFERENCES user_bot_users(telegram_user_id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS user_bot_updates (
                    update_id INTEGER PRIMARY KEY,
                    processed_at TEXT NOT NULL
                );

                -- A polling cursor belongs to one bot token identity, not to the
                -- shared legacy update history. The key stored here is a SHA-256
                -- fingerprint; the token itself is never persisted.
                CREATE TABLE IF NOT EXISTS user_bot_poll_offsets (
                    bot_key TEXT PRIMARY KEY,
                    last_update_id INTEGER NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS user_bot_state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS user_bot_messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source TEXT NOT NULL CHECK(source IN ('tsetmc','codal')),
                    external_id TEXT NOT NULL,
                    ins_code TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    title TEXT NOT NULL,
                    body TEXT NOT NULL DEFAULT '',
                    published_at TEXT NOT NULL DEFAULT '',
                    url TEXT NOT NULL DEFAULT '',
                    published_epoch REAL,
                    created_at TEXT NOT NULL,
                    UNIQUE(source, external_id)
                );

                CREATE TABLE IF NOT EXISTS user_bot_deliveries (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    message_id INTEGER NOT NULL,
                    telegram_user_id INTEGER NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending'
                        CHECK(status IN ('pending','sent','failed','skipped')),
                    attempts INTEGER NOT NULL DEFAULT 0,
                    next_attempt REAL NOT NULL DEFAULT 0,
                    eligible_after REAL NOT NULL DEFAULT 0,
                    last_error TEXT NOT NULL DEFAULT '',
                    sent_at TEXT NOT NULL DEFAULT '',
                    UNIQUE(message_id, telegram_user_id),
                    FOREIGN KEY(message_id)
                        REFERENCES user_bot_messages(id) ON DELETE CASCADE,
                    FOREIGN KEY(telegram_user_id)
                        REFERENCES user_bot_users(telegram_user_id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_user_bot_deliveries_pending
                    ON user_bot_deliveries(status, next_attempt);

                CREATE TABLE IF NOT EXISTS user_bot_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT NOT NULL,
                    level TEXT NOT NULL,
                    component TEXT NOT NULL,
                    event TEXT NOT NULL,
                    result TEXT NOT NULL,
                    correlation_id TEXT NOT NULL DEFAULT '',
                    user_ref_masked TEXT NOT NULL DEFAULT '',
                    details_json TEXT NOT NULL DEFAULT '{}'
                );
                CREATE INDEX IF NOT EXISTS idx_user_bot_logs_recent
                    ON user_bot_logs(id DESC);
                CREATE INDEX IF NOT EXISTS idx_user_bot_logs_component
                    ON user_bot_logs(component, level, id DESC);
            """)
            # Existing databases are migrated in place. Legacy queued rows have
            # no trustworthy publication/cutoff metadata, so suppress them
            # rather than replaying months of historical reports.
            message_columns = {
                row["name"] for row in con.execute("PRAGMA table_info(user_bot_messages)")
            }
            if "published_epoch" not in message_columns:
                con.execute("ALTER TABLE user_bot_messages ADD COLUMN published_epoch REAL")
            delivery_columns = {
                row["name"] for row in con.execute("PRAGMA table_info(user_bot_deliveries)")
            }
            if "eligible_after" not in delivery_columns:
                con.execute(
                    "ALTER TABLE user_bot_deliveries ADD COLUMN eligible_after REAL NOT NULL DEFAULT 0"
                )
            con.execute(
                """UPDATE user_bot_deliveries
                   SET status='skipped',
                       attempts=attempts+1,
                       last_error='Legacy pending delivery suppressed by safe-start migration.'
                   WHERE status='pending'
                     AND (
                       eligible_after<=0
                       OR NOT EXISTS (
                           SELECT 1 FROM user_bot_messages m
                           WHERE m.id=user_bot_deliveries.message_id
                             AND m.published_epoch IS NOT NULL
                             AND m.published_epoch>=user_bot_deliveries.eligible_after
                       )
                     )"""
            )

    @staticmethod
    def mask_user_id(user_id: int | str | None) -> str:
        if user_id is None:
            return ""
        value = str(user_id)
        return ("***" + value[-4:]) if len(value) > 4 else "***"

    def log(
        self,
        *,
        level: str,
        component: str,
        event: str,
        result: str,
        correlation_id: str = "",
        user_id: int | str | None = None,
        details: dict | None = None,
    ) -> None:
        safe_details = _redact_log_value(details or {})
        details_json = json.dumps(safe_details, ensure_ascii=False, sort_keys=True)
        with self.connect() as con:
            con.execute(
                """INSERT INTO user_bot_logs
                   (timestamp,level,component,event,result,correlation_id,user_ref_masked,details_json)
                   VALUES(?,?,?,?,?,?,?,?)""",
                (
                    datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    level.upper(),
                    component,
                    event,
                    result,
                    correlation_id,
                    self.mask_user_id(user_id),
                    details_json,
                ),
            )

    def upsert_user(
        self,
        *,
        user_id: int,
        chat_id: int,
        username: str = "",
        first_name: str = "",
    ) -> None:
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self.connect() as con:
            con.execute(
                """INSERT INTO user_bot_users
                   (telegram_user_id,chat_id,username,first_name,access_state,created_at,last_seen_at)
                   VALUES(?,?,?,?, 'pending', ?, ?)
                   ON CONFLICT(telegram_user_id) DO UPDATE SET
                     chat_id=excluded.chat_id,
                     username=CASE WHEN excluded.username<>'' THEN excluded.username ELSE user_bot_users.username END,
                     first_name=CASE WHEN excluded.first_name<>'' THEN excluded.first_name ELSE user_bot_users.first_name END,
                     last_seen_at=excluded.last_seen_at""",
                (int(user_id), int(chat_id), username[:64], first_name[:128], now, now),
            )

    def set_access_state(self, user_id: int, state: str) -> None:
        if state not in {"pending", "active", "blocked"}:
            raise ValueError("Invalid user access state.")
        with self.connect() as con:
            con.execute(
                "UPDATE user_bot_users SET access_state=? WHERE telegram_user_id=?",
                (state, int(user_id)),
            )

    def record_membership(
        self,
        *,
        user_id: int,
        channel_id: str,
        member_status: str,
        is_member: bool,
        valid_until: float,
        error_code: int | None = None,
    ) -> None:
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self.connect() as con:
            con.execute(
                """INSERT INTO user_bot_memberships
                   (telegram_user_id,channel_id,member_status,is_member,checked_at,valid_until,last_error_code)
                   VALUES(?,?,?,?,?,?,?)
                   ON CONFLICT(telegram_user_id) DO UPDATE SET
                     channel_id=excluded.channel_id,
                     member_status=excluded.member_status,
                     is_member=excluded.is_member,
                     checked_at=excluded.checked_at,
                     valid_until=excluded.valid_until,
                     last_error_code=excluded.last_error_code""",
                (
                    int(user_id), str(channel_id), str(member_status),
                    1 if is_member else 0, now, float(valid_until), error_code,
                ),
            )
            con.execute(
                "UPDATE user_bot_users SET access_state=? WHERE telegram_user_id=?",
                ("active" if is_member else "pending", int(user_id)),
            )

    def has_valid_membership(self, user_id: int, channel_id: str, now: float) -> bool:
        with self.connect() as con:
            row = con.execute(
                """SELECT is_member,valid_until,channel_id
                   FROM user_bot_memberships WHERE telegram_user_id=?""",
                (int(user_id),),
            ).fetchone()
        return bool(
            row
            and row["is_member"] == 1
            and row["channel_id"] == str(channel_id)
            and row["valid_until"] > float(now)
        )

    def add_symbol(
        self,
        *,
        user_id: int,
        ins_code: str,
        symbol: str,
        name: str = "",
        flow: str = "",
    ) -> bool:
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self.connect() as con:
            result = con.execute(
                """INSERT OR IGNORE INTO user_bot_symbols
                   (telegram_user_id,ins_code,symbol,name,flow,added_at)
                   VALUES(?,?,?,?,?,?)""",
                (int(user_id), str(ins_code), symbol[:64], name[:256], flow[:128], now),
            )
        return result.rowcount == 1

    def remove_symbol(self, *, user_id: int, ins_code: str) -> bool:
        with self.connect() as con:
            result = con.execute(
                "DELETE FROM user_bot_symbols WHERE telegram_user_id=? AND ins_code=?",
                (int(user_id), str(ins_code)),
            )
        return result.rowcount == 1

    def get_user_symbols(self, user_id: int) -> list[dict]:
        with self.connect() as con:
            rows = con.execute(
                """SELECT ins_code,symbol,name,flow,added_at
                   FROM user_bot_symbols WHERE telegram_user_id=?
                   ORDER BY symbol COLLATE NOCASE""",
                (int(user_id),),
            ).fetchall()
        return [dict(row) for row in rows]

    def set_user_state(self, user_id: int, key: str, value: str) -> None:
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self.connect() as con:
            con.execute(
                """INSERT INTO user_bot_user_state(telegram_user_id,key,value,updated_at)
                   VALUES(?,?,?,?)
                   ON CONFLICT(telegram_user_id,key) DO UPDATE SET
                     value=excluded.value,updated_at=excluded.updated_at""",
                (int(user_id), str(key)[:64], str(value)[:500], now),
            )

    def get_user_state(self, user_id: int, key: str, default: str = "") -> str:
        with self.connect() as con:
            row = con.execute(
                "SELECT value FROM user_bot_user_state WHERE telegram_user_id=? AND key=?",
                (int(user_id), str(key)[:64]),
            ).fetchone()
        return row["value"] if row else default

    def clear_user_state(self, user_id: int, key: str) -> None:
        with self.connect() as con:
            con.execute(
                "DELETE FROM user_bot_user_state WHERE telegram_user_id=? AND key=?",
                (int(user_id), str(key)[:64]),
            )

    def cache_symbol_candidates(
        self,
        *,
        user_id: int,
        candidates: list[dict],
        expires_at: float,
    ) -> None:
        with self.connect() as con:
            con.execute(
                "DELETE FROM user_bot_symbol_candidates WHERE telegram_user_id=? AND expires_at<=?",
                (int(user_id), datetime.now().timestamp()),
            )
            for item in candidates:
                con.execute(
                    """INSERT INTO user_bot_symbol_candidates
                       (telegram_user_id,ins_code,symbol,name,flow,expires_at)
                       VALUES(?,?,?,?,?,?)
                       ON CONFLICT(telegram_user_id,ins_code) DO UPDATE SET
                         symbol=excluded.symbol,name=excluded.name,flow=excluded.flow,
                         expires_at=excluded.expires_at""",
                    (
                        int(user_id), str(item["ins_code"]), str(item["symbol"])[:64],
                        str(item.get("name", ""))[:256], str(item.get("flow", ""))[:128],
                        float(expires_at),
                    ),
                )

    def get_symbol_candidate(
        self,
        *,
        user_id: int,
        ins_code: str,
        now: float,
    ) -> dict | None:
        with self.connect() as con:
            row = con.execute(
                """SELECT ins_code,symbol,name,flow FROM user_bot_symbol_candidates
                   WHERE telegram_user_id=? AND ins_code=? AND expires_at>?""",
                (int(user_id), str(ins_code), float(now)),
            ).fetchone()
        return dict(row) if row else None

    def get_state(self, key: str, default=None):
        with self.connect() as con:
            row = con.execute(
                "SELECT value FROM user_bot_state WHERE key=?",
                (str(key),),
            ).fetchone()
        if not row:
            return default
        try:
            return json.loads(row["value"])
        except (TypeError, ValueError):
            return default

    def set_state(self, key: str, value) -> None:
        with self.connect() as con:
            con.execute(
                """INSERT INTO user_bot_state(key,value) VALUES(?,?)
                   ON CONFLICT(key) DO UPDATE SET value=excluded.value""",
                (str(key), json.dumps(value, ensure_ascii=False)),
            )

    def get_subscribed_symbols(self) -> list[dict]:
        with self.connect() as con:
            rows = con.execute(
                """SELECT ins_code, MIN(symbol) AS symbol, MIN(name) AS name
                   FROM user_bot_symbols
                   GROUP BY ins_code ORDER BY symbol COLLATE NOCASE"""
            ).fetchall()
        return [dict(row) for row in rows]

    def enqueue_market_message(
        self,
        *,
        source: str,
        external_id: str,
        ins_code: str,
        symbol: str,
        title: str,
        body: str = "",
        published_at: str = "",
        url: str = "",
        published_epoch: float | None = None,
    ) -> tuple[bool, int]:
        if source not in {"tsetmc", "codal"}:
            raise ValueError("Unsupported user-bot message source.")
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self.connect() as con:
            inserted = con.execute(
                """INSERT OR IGNORE INTO user_bot_messages
                   (source,external_id,ins_code,symbol,title,body,published_at,url,published_epoch,created_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (
                    source, str(external_id), str(ins_code), str(symbol)[:64],
                    str(title)[:1000], str(body)[:3000], str(published_at)[:64],
                    str(url)[:1000],
                    float(published_epoch) if published_epoch is not None else None,
                    now,
                ),
            )
            if inserted.rowcount != 1:
                return False, 0
            message_id = inserted.lastrowid
            # Fail closed when publication time is missing, too old, or
            # implausibly in the future. New subscriptions never receive history.
            event_epoch = float(published_epoch) if published_epoch is not None else None
            now_epoch = time.time()
            if (
                event_epoch is None
                or event_epoch < now_epoch - MAX_NOTIFICATION_AGE_SECONDS
                or event_epoch > now_epoch + 300
            ):
                return True, 0

            if source == "codal":
                candidates = con.execute(
                    """SELECT s.telegram_user_id,s.symbol,s.added_at,u.created_at
                       FROM user_bot_symbols s
                       JOIN user_bot_users u ON u.telegram_user_id=s.telegram_user_id"""
                ).fetchall()
                symbol_key = _normalized_symbol_key(symbol)
                by_user = {}
                for row in candidates:
                    if _normalized_symbol_key(row["symbol"]) != symbol_key:
                        continue
                    uid = int(row["telegram_user_id"])
                    current = by_user.get(uid)
                    if current is None or str(row["added_at"]) > str(current["added_at"]):
                        by_user[uid] = row
                users = list(by_user.values())
            else:
                users = con.execute(
                    """SELECT s.telegram_user_id,s.added_at,u.created_at
                       FROM user_bot_symbols s
                       JOIN user_bot_users u ON u.telegram_user_id=s.telegram_user_id
                       WHERE s.ins_code=?""",
                    (str(ins_code),),
                ).fetchall()
            queued = 0
            for row in users:
                created_epoch = _iso_epoch(row["created_at"])
                added_epoch = _iso_epoch(row["added_at"])
                if created_epoch is None or added_epoch is None:
                    continue
                eligible_after = max(created_epoch, added_epoch)
                if event_epoch < eligible_after:
                    continue
                result = con.execute(
                    """INSERT OR IGNORE INTO user_bot_deliveries
                       (message_id,telegram_user_id,status,eligible_after)
                       VALUES(?,?,'pending',?)""",
                    (message_id, row["telegram_user_id"], eligible_after),
                )
                queued += max(0, result.rowcount)
        return True, queued

    def get_pending_deliveries(self, *, limit: int = 50, now: float | None = None) -> list[dict]:
        import time as _time
        timestamp = _time.time() if now is None else float(now)
        with self.connect() as con:
            rows = con.execute(
                """SELECT d.id AS delivery_id,d.attempts,d.telegram_user_id,
                          u.chat_id,u.username,u.first_name,
                          m.source,m.ins_code,m.symbol,m.title,m.body,m.published_at,m.url
                   FROM user_bot_deliveries d
                   JOIN user_bot_users u ON u.telegram_user_id=d.telegram_user_id
                   JOIN user_bot_messages m ON m.id=d.message_id
                   WHERE d.status='pending' AND d.next_attempt<=?
                     AND d.eligible_after>0
                     AND m.published_epoch IS NOT NULL
                     AND m.published_epoch>=d.eligible_after
                     AND m.published_epoch>=?
                   ORDER BY d.id LIMIT ?""",
                (
                    timestamp,
                    timestamp - MAX_NOTIFICATION_AGE_SECONDS,
                    max(1, min(int(limit), 200)),
                ),
            ).fetchall()
        return [dict(row) for row in rows]

    def expire_stale_deliveries(self, *, now: float | None = None) -> int:
        """Suppress pending deliveries without valid post-subscription freshness."""
        timestamp = time.time() if now is None else float(now)
        cutoff = timestamp - MAX_NOTIFICATION_AGE_SECONDS
        with self.connect() as con:
            result = con.execute(
                """UPDATE user_bot_deliveries
                   SET status='skipped',
                       attempts=attempts+1,
                       last_error='Notification expired or predates this user subscription.'
                   WHERE status='pending'
                     AND (
                       eligible_after<=0
                       OR NOT EXISTS (
                           SELECT 1 FROM user_bot_messages m
                           WHERE m.id=user_bot_deliveries.message_id
                             AND m.published_epoch IS NOT NULL
                             AND m.published_epoch>=user_bot_deliveries.eligible_after
                             AND m.published_epoch>=?
                             AND m.published_epoch<=?
                       )
                     )""",
                (cutoff, timestamp + 300),
            )
        return max(0, result.rowcount)

    def mark_delivery_sent(self, delivery_id: int) -> None:
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self.connect() as con:
            con.execute(
                """UPDATE user_bot_deliveries
                   SET status='sent',attempts=attempts+1,last_error='',sent_at=?
                   WHERE id=? AND status='pending'""",
                (now, int(delivery_id)),
            )

    def retry_delivery(
        self,
        *,
        delivery_id: int,
        error: str,
        delay_seconds: float,
        max_attempts: int = 8,
    ) -> str:
        with self.connect() as con:
            row = con.execute(
                "SELECT attempts FROM user_bot_deliveries WHERE id=? AND status='pending'",
                (int(delivery_id),),
            ).fetchone()
            if not row:
                return "missing"
            attempts = int(row["attempts"]) + 1
            status = "failed" if attempts >= max(1, int(max_attempts)) else "pending"
            con.execute(
                """UPDATE user_bot_deliveries
                   SET status=?,attempts=?,next_attempt=?,last_error=?
                   WHERE id=?""",
                (
                    status,
                    attempts,
                    time.time() + max(1.0, float(delay_seconds)),
                    str(error)[:500],
                    int(delivery_id),
                ),
            )
        return status

    def mark_delivery_skipped(self, delivery_id: int, reason: str) -> None:
        with self.connect() as con:
            con.execute(
                """UPDATE user_bot_deliveries
                   SET status='skipped',attempts=attempts+1,last_error=?
                   WHERE id=? AND status='pending'""",
                (str(reason)[:500], int(delivery_id)),
            )

    def get_subscribed_ins_codes(self) -> list[str]:
        with self.connect() as con:
            rows = con.execute(
                "SELECT DISTINCT ins_code FROM user_bot_symbols ORDER BY ins_code"
            ).fetchall()
        return [row["ins_code"] for row in rows]

    def is_update_processed(self, update_id: int) -> bool:
        with self.connect() as con:
            row = con.execute(
                "SELECT 1 FROM user_bot_updates WHERE update_id=?",
                (int(update_id),),
            ).fetchone()
        return row is not None

    def record_update(self, update_id: int) -> bool:
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self.connect() as con:
            result = con.execute(
                "INSERT OR IGNORE INTO user_bot_updates(update_id,processed_at) VALUES(?,?)",
                (int(update_id), now),
            )
        return result.rowcount == 1

    def next_update_offset(self, bot_key: str | None = None) -> int:
        """Return the next polling offset, scoped to a bot-token fingerprint.

        The legacy no-argument behavior is retained for compatibility with older
        callers and tests. The live bot always supplies bot_key, so records left
        by another bot token cannot move its cursor forward.
        """
        if not bot_key:
            with self.connect() as con:
                row = con.execute(
                    "SELECT MAX(update_id) AS max_id FROM user_bot_updates"
                ).fetchone()
            return int(row["max_id"] or 0) + 1

        with self.connect() as con:
            row = con.execute(
                "SELECT last_update_id,updated_at FROM user_bot_poll_offsets WHERE bot_key=?",
                (str(bot_key),),
            ).fetchone()
            if row is None:
                # A new token starts from Telegram's earliest unconfirmed update.
                # Previously processed updates are harmlessly deduplicated by the
                # legacy update table while the per-token cursor catches up.
                return 0

            updated_epoch = _iso_epoch(row["updated_at"])
            if updated_epoch is None or time.time() - updated_epoch >= 7 * 24 * 60 * 60:
                # Telegram may choose a new random update_id after a week without
                # updates. Drop only this token's stale cursor, not user data.
                con.execute(
                    "DELETE FROM user_bot_poll_offsets WHERE bot_key=?",
                    (str(bot_key),),
                )
                return 0

            return int(row["last_update_id"]) + 1

    def record_update_offset(self, bot_key: str, update_id: int) -> None:
        """Persist the cursor after each successfully handled update."""
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self.connect() as con:
            con.execute(
                """INSERT INTO user_bot_poll_offsets(bot_key,last_update_id,updated_at)
                   VALUES(?,?,?)
                   ON CONFLICT(bot_key) DO UPDATE SET
                     last_update_id=MAX(user_bot_poll_offsets.last_update_id,excluded.last_update_id),
                     updated_at=excluded.updated_at""",
                (str(bot_key), int(update_id), now),
            )
