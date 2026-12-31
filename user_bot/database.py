"""Isolated SQLite storage for the end-user Telegram bot.

This database is deliberately separate from the manager's existing iranstock.db.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
import unicodedata
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator
from zoneinfo import ZoneInfo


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


def _normalized_tsetmc_content(value) -> str:
    """Normalize harmless text differences before identifying repeated TSETMC notices."""
    text = unicodedata.normalize("NFKC", str(value or ""))
    text = text.translate(str.maketrans({
        "ي": "ی",
        "ى": "ی",
        "ك": "ک",
        "‌": "",
        "‍": "",
        "\ufeff": "",
        "۰": "0", "۱": "1", "۲": "2", "۳": "3", "۴": "4",
        "۵": "5", "۶": "6", "۷": "7", "۸": "8", "۹": "9",
        "٠": "0", "١": "1", "٢": "2", "٣": "3", "٤": "4",
        "٥": "5", "٦": "6", "٧": "7", "٨": "8", "٩": "9",
    }))
    return re.sub(r"\s+", " ", text).strip()


def _tsetmc_symbol_values(value) -> list[str]:
    """Split one or many displayed ticker names while preserving their labels."""
    raw_values = value if isinstance(value, (list, tuple, set)) else [value]
    result = []
    seen = set()
    for raw in raw_values:
        for part in re.split(r"[,،;؛]", str(raw or "")):
            display = part.strip()
            key = _normalized_symbol_key(display)
            if display and key and key not in seen:
                seen.add(key)
                result.append(display)
    return result


def _tsetmc_symbols_compatible(left, right) -> bool:
    """Allow exact ticker sets or a legacy per-symbol row contained in a global set."""
    left_keys = {_normalized_symbol_key(item) for item in _tsetmc_symbol_values(left)}
    right_keys = {_normalized_symbol_key(item) for item in _tsetmc_symbol_values(right)}
    left_keys.discard("")
    right_keys.discard("")
    return bool(left_keys and right_keys and (
        left_keys.issubset(right_keys) or right_keys.issubset(left_keys)
    ))


def tsetmc_message_fingerprint(
    published_epoch: float | None,
    symbols,
    title: str,
    body: str = "",
) -> str:
    """Stable identity for a TSETMC notice, independent of provider-generated IDs."""
    try:
        timestamp = int(round(float(published_epoch)))
    except (TypeError, ValueError, OverflowError):
        return ""
    if timestamp <= 0:
        return ""

    symbol_keys = sorted({
        _normalized_symbol_key(item)
        for item in _tsetmc_symbol_values(symbols)
        if _normalized_symbol_key(item)
    })
    normalized_title = _normalized_tsetmc_content(title)
    normalized_body = _normalized_tsetmc_content(body)
    if not symbol_keys or not normalized_title:
        return ""

    payload = json.dumps(
        [1, timestamp, symbol_keys, normalized_title, normalized_body],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    return "tsetmc-fp:v1:" + digest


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
            yield con
            con.commit()
        except Exception:
            con.rollback()
            raise
        finally:
            con.close()

    def initialize(self) -> None:
        with self.connect() as con:
            # WAL mode is persistent for the database file. Enable it once at
            # startup rather than attempting to change it on every connection
            # opened concurrently by the collector and delivery workers.
            con.execute("PRAGMA journal_mode=WAL")
            con.executescript("""
                CREATE TABLE IF NOT EXISTS user_bot_users (
                    telegram_user_id INTEGER PRIMARY KEY,
                    chat_id INTEGER NOT NULL,
                    username TEXT NOT NULL DEFAULT '',
                    first_name TEXT NOT NULL DEFAULT '',
                    access_state TEXT NOT NULL DEFAULT 'pending'
                        CHECK(access_state IN ('pending','active','blocked')),
                    telegram_blocked INTEGER NOT NULL DEFAULT 0
                        CHECK(telegram_blocked IN (0,1)),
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
                    failed_at TEXT NOT NULL DEFAULT '',
                    UNIQUE(message_id, telegram_user_id),
                    FOREIGN KEY(message_id)
                        REFERENCES user_bot_messages(id) ON DELETE CASCADE,
                    FOREIGN KEY(telegram_user_id)
                        REFERENCES user_bot_users(telegram_user_id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_user_bot_deliveries_pending
                    ON user_bot_deliveries(status, next_attempt);
                CREATE INDEX IF NOT EXISTS idx_user_bot_deliveries_sent_at
                    ON user_bot_deliveries(sent_at);

                CREATE TABLE IF NOT EXISTS user_bot_manual_broadcasts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    message TEXT NOT NULL,
                    target TEXT NOT NULL DEFAULT 'unverified_membership'
                        CHECK(target='unverified_membership'),
                    status TEXT NOT NULL DEFAULT 'queued'
                        CHECK(status IN ('queued','sending','completed','completed_with_errors')),
                    target_count INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    completed_at TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS user_bot_manual_broadcast_deliveries (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    broadcast_id INTEGER NOT NULL,
                    telegram_user_id INTEGER NOT NULL,
                    chat_id INTEGER NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending'
                        CHECK(status IN ('pending','sent','failed')),
                    attempts INTEGER NOT NULL DEFAULT 0,
                    next_attempt REAL NOT NULL DEFAULT 0,
                    last_error TEXT NOT NULL DEFAULT '',
                    sent_at TEXT NOT NULL DEFAULT '',
                    UNIQUE(broadcast_id, telegram_user_id),
                    FOREIGN KEY(broadcast_id)
                        REFERENCES user_bot_manual_broadcasts(id) ON DELETE CASCADE,
                    FOREIGN KEY(telegram_user_id)
                        REFERENCES user_bot_users(telegram_user_id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_user_bot_manual_delivery_pending
                    ON user_bot_manual_broadcast_deliveries(status, next_attempt, id);
                CREATE INDEX IF NOT EXISTS idx_user_bot_manual_broadcasts_recent
                    ON user_bot_manual_broadcasts(id DESC);

                CREATE TABLE IF NOT EXISTS user_bot_bot_sends (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    status TEXT NOT NULL CHECK(status IN ('sent','failed')),
                    occurred_at TEXT NOT NULL,
                    error_type TEXT NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS idx_user_bot_bot_sends_time
                    ON user_bot_bot_sends(occurred_at, status);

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
            user_columns = {
                row["name"] for row in con.execute("PRAGMA table_info(user_bot_users)")
            }
            if "telegram_blocked" not in user_columns:
                con.execute(
                    "ALTER TABLE user_bot_users ADD COLUMN telegram_blocked "
                    "INTEGER NOT NULL DEFAULT 0 CHECK(telegram_blocked IN (0,1))"
                )

            message_columns = {
                row["name"] for row in con.execute("PRAGMA table_info(user_bot_messages)")
            }
            if "published_epoch" not in message_columns:
                con.execute("ALTER TABLE user_bot_messages ADD COLUMN published_epoch REAL")
            # TSETMC can reissue an existing notice with a different external ID.
            # This index keeps content-level duplicate checks cheap on large DBs.
            con.execute(
                """CREATE INDEX IF NOT EXISTS idx_user_bot_tsetmc_content_lookup
                   ON user_bot_messages(ins_code, published_epoch)
                   WHERE source='tsetmc' AND published_epoch IS NOT NULL"""
            )
            # The global-flow content dedupe query has no ins_code predicate,
            # so the composite per-instrument index above cannot serve it.
            # Index publication time directly to avoid a full history scan per
            # newly-seen global notice.
            con.execute(
                """CREATE INDEX IF NOT EXISTS idx_user_bot_tsetmc_global_content_lookup
                   ON user_bot_messages(published_epoch)
                   WHERE source='tsetmc' AND published_epoch IS NOT NULL"""
            )
            delivery_columns = {
                row["name"] for row in con.execute("PRAGMA table_info(user_bot_deliveries)")
            }
            if "eligible_after" not in delivery_columns:
                con.execute(
                    "ALTER TABLE user_bot_deliveries ADD COLUMN eligible_after REAL NOT NULL DEFAULT 0"
                )
            if "failed_at" not in delivery_columns:
                con.execute(
                    "ALTER TABLE user_bot_deliveries ADD COLUMN failed_at TEXT NOT NULL DEFAULT ''"
                )
            # Older versions recorded final failures in the structured log but
            # did not keep a timestamp on the delivery row. Recover the exact
            # time where that log entry is still available.
            con.execute(
                """UPDATE user_bot_deliveries
                   SET failed_at=COALESCE((
                       SELECT MAX(l.timestamp) FROM user_bot_logs l
                       WHERE l.correlation_id='delivery-' || user_bot_deliveries.id
                         AND l.component='telegram_delivery'
                         AND l.event='delivery_failed' AND l.result='failed'
                   ), '')
                   WHERE status='failed' AND failed_at=''"""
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

    def restore_user_from_blocked(self, user_id: int) -> bool:
        """Allow a user who has unblocked the bot to resume after /start."""
        with self.connect() as con:
            result = con.execute(
                """UPDATE user_bot_users SET telegram_blocked=0
                   WHERE telegram_user_id=? AND telegram_blocked=1""",
                (int(user_id),),
            )
        return result.rowcount == 1

    def is_user_blocked(self, user_id: int) -> bool:
        with self.connect() as con:
            row = con.execute(
                """SELECT 1 FROM user_bot_users
                   WHERE telegram_user_id=? AND telegram_blocked=1""",
                (int(user_id),),
            ).fetchone()
        return row is not None

    def mark_user_blocked(
        self, user_id: int, reason: str = "Telegram reports that the user blocked the bot."
    ) -> dict:
        """Block a recipient and suppress all of their queued outgoing messages."""
        message = str(reason)[:500]
        with self.connect() as con:
            user_result = con.execute(
                """UPDATE user_bot_users SET telegram_blocked=1
                   WHERE telegram_user_id=? AND telegram_blocked=0""",
                (int(user_id),),
            )
            deliveries_result = con.execute(
                """UPDATE user_bot_deliveries
                   SET status='skipped',attempts=attempts+1,last_error=?
                   WHERE telegram_user_id=? AND status='pending'""",
                (message, int(user_id)),
            )
            broadcast_ids = [
                int(row["broadcast_id"])
                for row in con.execute(
                    """SELECT DISTINCT broadcast_id
                       FROM user_bot_manual_broadcast_deliveries
                       WHERE telegram_user_id=? AND status='pending'""",
                    (int(user_id),),
                ).fetchall()
            ]
            manual_result = con.execute(
                """UPDATE user_bot_manual_broadcast_deliveries
                   SET status='failed',attempts=attempts+1,last_error=?
                   WHERE telegram_user_id=? AND status='pending'""",
                (message, int(user_id)),
            )
            for broadcast_id in broadcast_ids:
                self._refresh_manual_broadcast_status(con, broadcast_id)

        return {
            "user_state_changed": user_result.rowcount == 1,
            "pending_deliveries_skipped": max(0, deliveries_result.rowcount),
            "manual_deliveries_failed": max(0, manual_result.rowcount),
        }

    def recover_blocked_users_from_logs(self) -> dict:
        """Restore blocked-recipient state from pre-upgrade Telegram 403 logs."""
        with self.connect() as con:
            rows = con.execute(
                """SELECT DISTINCT d.telegram_user_id
                   FROM user_bot_logs l
                   JOIN user_bot_deliveries d
                     ON l.correlation_id='delivery-' || d.id
                   JOIN user_bot_users u ON u.telegram_user_id=d.telegram_user_id
                   WHERE u.telegram_blocked=0
                     AND l.component='telegram_delivery'
                     AND l.event='delivery_failed' AND l.result='failed'
                     AND l.details_json LIKE '%"telegram_error_code": 403%'
                     AND lower(l.details_json) LIKE '%bot was blocked by the user%'
                   UNION
                   SELECT DISTINCT d.telegram_user_id
                   FROM user_bot_logs l
                   JOIN user_bot_manual_broadcast_deliveries d
                     ON l.correlation_id='manual-broadcast-' || d.broadcast_id || '-' || d.id
                   JOIN user_bot_users u ON u.telegram_user_id=d.telegram_user_id
                   WHERE u.telegram_blocked=0
                     AND l.component='manual_broadcast'
                     AND l.event='manual_broadcast_delivery_failed' AND l.result='failed'
                     AND l.details_json LIKE '%"telegram_error_code": 403%'
                     AND lower(l.details_json) LIKE '%bot was blocked by the user%'"""
            ).fetchall()

        totals = {
            "users_recovered": 0,
            "pending_deliveries_skipped": 0,
            "manual_deliveries_failed": 0,
        }
        for row in rows:
            result = self.mark_user_blocked(
                int(row["telegram_user_id"]),
                reason="Historical Telegram 403: bot was blocked by the user.",
            )
            totals["users_recovered"] += 1
            totals["pending_deliveries_skipped"] += result["pending_deliveries_skipped"]
            totals["manual_deliveries_failed"] += result["manual_deliveries_failed"]
        return totals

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

    def market_message_exists(self, *, source: str, external_id: str) -> bool:
        """Check the durable deduplication key without creating a delivery."""
        with self.connect() as con:
            row = con.execute(
                "SELECT 1 FROM user_bot_messages WHERE source=? AND external_id=? LIMIT 1",
                (str(source), str(external_id)),
            ).fetchone()
        return row is not None

    def existing_market_message_ids(
        self, source: str, external_ids: list[str]
    ) -> set[str]:
        """Return message IDs already stored, querying in bounded SQLite batches."""
        if source not in {"tsetmc", "codal"}:
            raise ValueError("Unsupported user-bot message source.")
        values = list(dict.fromkeys(str(value) for value in external_ids if value))
        if not values:
            return set()

        existing = set()
        # Stay below SQLite's variable limit while avoiding one connection per ID.
        with self.connect() as con:
            for offset in range(0, len(values), 800):
                chunk = values[offset:offset + 800]
                placeholders = ",".join("?" for _ in chunk)
                rows = con.execute(
                    "SELECT external_id FROM user_bot_messages "
                    f"WHERE source=? AND external_id IN ({placeholders})",
                    [source, *chunk],
                ).fetchall()
                existing.update(str(row["external_id"]) for row in rows)
        return existing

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
        message_ins_code = str(ins_code)
        message_title = str(title)[:1000]
        message_body = str(body)[:3000]
        event_epoch = float(published_epoch) if published_epoch is not None else None
        # Keep the provider ID for this legacy per-symbol path: older callers
        # can retry without a publication timestamp. Content/time matching below
        # handles changed provider IDs whenever a trustworthy timestamp exists.
        stored_external_id = str(external_id)
        with self.connect() as con:
            if source == "tsetmc" and event_epoch is not None:
                # Reuse pre-fingerprint rows from older releases. A precise
                # publication second, instrument code and normalized content
                # protect against provider ID churn without merging nearby notices.
                candidates = con.execute(
                    """SELECT title,body
                       FROM user_bot_messages
                       WHERE source='tsetmc'
                         AND ins_code=?
                         AND published_epoch BETWEEN ? AND ?""",
                    (message_ins_code, event_epoch - 2, event_epoch + 2),
                ).fetchall()
                normalized_title = _normalized_tsetmc_content(message_title)
                normalized_body = _normalized_tsetmc_content(message_body)
                if any(
                    _normalized_tsetmc_content(row["title"]) == normalized_title
                    and _normalized_tsetmc_content(row["body"]) == normalized_body
                    for row in candidates
                ):
                    return False, 0

            inserted = con.execute(
                """INSERT OR IGNORE INTO user_bot_messages
                   (source,external_id,ins_code,symbol,title,body,published_at,url,published_epoch,created_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (
                    source, stored_external_id, message_ins_code, str(symbol)[:64],
                    message_title, message_body, str(published_at)[:64],
                    str(url)[:1000],
                    event_epoch,
                    now,
                ),
            )
            if inserted.rowcount != 1:
                return False, 0
            message_id = inserted.lastrowid
            # Fail closed when publication time is missing, too old, or
            # implausibly in the future. New subscriptions never receive history.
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
                       JOIN user_bot_users u ON u.telegram_user_id=s.telegram_user_id
                       WHERE u.access_state<>'blocked' AND u.telegram_blocked=0"""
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
                       WHERE s.ins_code=? AND u.access_state<>'blocked' AND u.telegram_blocked=0""",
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

    def enqueue_market_message_for_symbols(
        self,
        *,
        external_id: str,
        symbols: list[str],
        title: str,
        body: str = "",
        published_at: str = "",
        published_epoch: float | None = None,
        ins_codes: list[str] | None = None,
    ) -> tuple[bool, int]:
        """Store one global TSETMC notice and queue it once per eligible user.

        A notice can name multiple underlying stocks. The message row remains
        unique, while delivery recipients are the union of subscribers to every
        matched symbol. Existing per-symbol rows are enriched instead of being
        discarded, so switching collectors does not lose recipients.
        """
        display_symbols = list(dict.fromkeys(
            str(value).strip() for value in symbols if str(value).strip()
        ))
        symbol_keys = {_normalized_symbol_key(value) for value in display_symbols}
        symbol_keys.discard("")
        if not symbol_keys:
            return False, 0

        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        message_title = str(title)[:1000]
        message_body = str(body)[:3000]
        event_epoch = float(published_epoch) if published_epoch is not None else None
        symbol_text = "، ".join(display_symbols)[:256]
        stable_external_id = tsetmc_message_fingerprint(
            event_epoch, display_symbols, message_title, message_body
        ) or str(external_id)
        inserted_new_message = False

        with self.connect() as con:
            existing = con.execute(
                """SELECT id,symbol,external_id FROM user_bot_messages
                   WHERE source='tsetmc' AND external_id=? LIMIT 1""",
                (stable_external_id,),
            ).fetchone()

            # Migrate old ID-keyed rows by matching the exact publication
            # second, normalized title/body and compatible ticker sets. The
            # subset rule covers old per-symbol rows rediscovered globally,
            # while disjoint ticker sets remain distinct notices.
            if existing is None and event_epoch is not None:
                candidates = con.execute(
                    """SELECT id,symbol,external_id,title,body
                       FROM user_bot_messages
                       WHERE source='tsetmc'
                         AND published_epoch BETWEEN ? AND ?
                       ORDER BY id DESC""",
                    (event_epoch - 2, event_epoch + 2),
                ).fetchall()
                normalized_title = _normalized_tsetmc_content(message_title)
                normalized_body = _normalized_tsetmc_content(message_body)
                existing = next(
                    (
                        row for row in candidates
                        if _normalized_tsetmc_content(row["title"]) == normalized_title
                        and _normalized_tsetmc_content(row["body"]) == normalized_body
                        and _tsetmc_symbols_compatible(row["symbol"], display_symbols)
                    ),
                    None,
                )

            if existing is not None:
                message_id = int(existing["id"])
                merged_symbols = _tsetmc_symbol_values(existing["symbol"]) + display_symbols
                merged_symbol_text = "، ".join(_tsetmc_symbol_values(merged_symbols))[:256]
                if stable_external_id and existing["external_id"] != stable_external_id:
                    con.execute(
                        "UPDATE user_bot_messages SET external_id=?,symbol=? WHERE id=?",
                        (stable_external_id, merged_symbol_text, message_id),
                    )
                else:
                    con.execute(
                        "UPDATE user_bot_messages SET symbol=? WHERE id=?",
                        (merged_symbol_text, message_id),
                    )
            else:
                result = con.execute(
                    """INSERT OR IGNORE INTO user_bot_messages
                       (source,external_id,ins_code,symbol,title,body,published_at,url,
                        published_epoch,created_at)
                       VALUES('tsetmc',?,'global',?,?,?,'','',?,?)""",
                    (
                        stable_external_id,
                        symbol_text,
                        message_title,
                        message_body,
                        event_epoch,
                        now,
                    ),
                )
                if result.rowcount == 1:
                    message_id = int(result.lastrowid)
                    inserted_new_message = True
                else:
                    existing = con.execute(
                        """SELECT id,symbol FROM user_bot_messages
                           WHERE source='tsetmc' AND external_id=? LIMIT 1""",
                        (stable_external_id,),
                    ).fetchone()
                    if existing is None:
                        return False, 0
                    message_id = int(existing["id"])
                    merged_symbols = _tsetmc_symbol_values(existing["symbol"]) + display_symbols
                    merged_symbol_text = "، ".join(_tsetmc_symbol_values(merged_symbols))[:256]
                    con.execute(
                        "UPDATE user_bot_messages SET symbol=? WHERE id=?",
                        (merged_symbol_text, message_id),
                    )

            # Fail closed for missing, stale, or implausibly future publication
            # times. The message is still retained for deduplication.
            now_epoch = time.time()
            if (
                event_epoch is None
                or event_epoch < now_epoch - MAX_NOTIFICATION_AGE_SECONDS
                or event_epoch > now_epoch + 300
            ):
                return inserted_new_message, 0

            # The global feed has already resolved matching symbols to their
            # subscribed instrument codes. Use the existing ins_code index to
            # fetch only those subscriptions instead of scanning every user's
            # entire watchlist once for each matched notice.
            candidate_rows = []
            code_values = list(dict.fromkeys(
                str(value).strip() for value in (ins_codes or []) if str(value).strip()
            ))
            if code_values:
                for offset in range(0, len(code_values), 800):
                    chunk = code_values[offset:offset + 800]
                    placeholders = ",".join("?" for _ in chunk)
                    candidate_rows.extend(con.execute(
                        """SELECT s.telegram_user_id,s.symbol,s.added_at,u.created_at
                           FROM user_bot_symbols s
                           JOIN user_bot_users u ON u.telegram_user_id=s.telegram_user_id
                           WHERE s.ins_code IN (""" + placeholders + """)
                             AND u.access_state<>'blocked' AND u.telegram_blocked=0""",
                        chunk,
                    ).fetchall())
            else:
                # Preserve compatibility for older/internal callers that do
                # not yet supply instrument codes.
                candidate_rows = con.execute(
                    """SELECT s.telegram_user_id,s.symbol,s.added_at,u.created_at
                       FROM user_bot_symbols s
                       JOIN user_bot_users u ON u.telegram_user_id=s.telegram_user_id
                       WHERE u.access_state<>'blocked' AND u.telegram_blocked=0"""
                ).fetchall()

            eligible_by_user = {}
            for row in candidate_rows:
                if _normalized_symbol_key(row["symbol"]) not in symbol_keys:
                    continue
                created_epoch = _iso_epoch(row["created_at"])
                added_epoch = _iso_epoch(row["added_at"])
                if created_epoch is None or added_epoch is None:
                    continue
                eligible_after = max(created_epoch, added_epoch)
                if event_epoch < eligible_after:
                    continue
                uid = int(row["telegram_user_id"])
                current = eligible_by_user.get(uid)
                if current is None or eligible_after < current:
                    eligible_by_user[uid] = eligible_after

            queued = 0
            for uid, eligible_after in eligible_by_user.items():
                result = con.execute(
                    """INSERT OR IGNORE INTO user_bot_deliveries
                       (message_id,telegram_user_id,status,eligible_after)
                       VALUES(?,?,'pending',?)""",
                    (message_id, uid, eligible_after),
                )
                queued += max(0, result.rowcount)

        return inserted_new_message, queued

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
                     AND u.access_state<>'blocked' AND u.telegram_blocked=0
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
            failed_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
            con.execute(
                """UPDATE user_bot_deliveries
                   SET status=?,attempts=?,next_attempt=?,last_error=?,
                       failed_at=CASE WHEN ?='failed' THEN ? ELSE failed_at END
                   WHERE id=?""",
                (
                    status,
                    attempts,
                    time.time() + max(1.0, float(delay_seconds)),
                    str(error)[:500],
                    status,
                    failed_at,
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

    def record_bot_send(self, *, status: str, error_type: str = "") -> None:
        """Record one ordinary user-facing bot sendMessage attempt."""
        if status not in {"sent", "failed"}:
            raise ValueError("Invalid bot send status.")
        occurred_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self.connect() as con:
            con.execute(
                """INSERT INTO user_bot_bot_sends(status,occurred_at,error_type)
                   VALUES(?,?,?)""",
                (status, occurred_at, str(error_type)[:80]),
            )

    def count_unverified_users(self) -> int:
        """Count users shown as not having confirmed the required channel membership."""
        with self.connect() as con:
            row = con.execute(
                """SELECT COUNT(*) AS count
                   FROM user_bot_users u
                   LEFT JOIN user_bot_memberships m
                     ON m.telegram_user_id=u.telegram_user_id
                   WHERE COALESCE(m.is_member,0)=0
                     AND u.access_state<>'blocked' AND u.telegram_blocked=0"""
            ).fetchone()
        return int(row["count"] or 0)

    def create_manual_unverified_broadcast(self, message: str) -> tuple[int | None, int]:
        """Queue one admin-authored message for all currently unverified users."""
        text = str(message or "").strip()
        if not text:
            raise ValueError("متن پیام خالی است.")
        if len(text) > 4096:
            raise ValueError("متن پیام نباید بیشتر از ۴۰۹۶ نویسه باشد.")

        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self.connect() as con:
            # Serialize concurrent admin submissions so double-clicks or two
            # browser sessions cannot create overlapping active campaigns.
            con.execute("BEGIN IMMEDIATE")
            active = con.execute(
                """SELECT id FROM user_bot_manual_broadcasts
                   WHERE status IN ('queued','sending') LIMIT 1"""
            ).fetchone()
            if active:
                raise ValueError("یک ارسال دستی هنوز در صف یا در حال اجراست؛ ابتدا نتیجه آن را بررسی کن.")

            recipients = con.execute(
                """SELECT COUNT(*) AS count
                   FROM user_bot_users u
                   LEFT JOIN user_bot_memberships m
                     ON m.telegram_user_id=u.telegram_user_id
                   WHERE COALESCE(m.is_member,0)=0
                     AND u.access_state<>'blocked' AND u.telegram_blocked=0"""
            ).fetchone()
            target_count = int(recipients["count"] or 0)
            if target_count <= 0:
                return None, 0

            cursor = con.execute(
                """INSERT INTO user_bot_manual_broadcasts
                   (message,target,status,target_count,created_at)
                   VALUES(?,'unverified_membership','queued',?,?)""",
                (text, target_count, now),
            )
            broadcast_id = int(cursor.lastrowid)
            inserted = con.execute(
                """INSERT INTO user_bot_manual_broadcast_deliveries
                   (broadcast_id,telegram_user_id,chat_id,status)
                   SELECT ?,u.telegram_user_id,u.chat_id,'pending'
                   FROM user_bot_users u
                   LEFT JOIN user_bot_memberships m
                     ON m.telegram_user_id=u.telegram_user_id
                   WHERE COALESCE(m.is_member,0)=0
                     AND u.access_state<>'blocked' AND u.telegram_blocked=0
                   ORDER BY u.telegram_user_id""",
                (broadcast_id,),
            )
            if int(inserted.rowcount) != target_count:
                raise RuntimeError("فهرست گیرندگان هنگام ثبت ارسال تغییر کرد؛ دوباره تلاش کن.")
        return broadcast_id, target_count

    def get_pending_manual_broadcast_deliveries(
        self, *, limit: int = 5, now: float | None = None
    ) -> list[dict]:
        timestamp = time.time() if now is None else float(now)
        with self.connect() as con:
            rows = con.execute(
                """SELECT d.id AS delivery_id,d.broadcast_id,d.telegram_user_id,
                          d.chat_id,d.attempts,b.message
                   FROM user_bot_manual_broadcast_deliveries d
                   JOIN user_bot_manual_broadcasts b ON b.id=d.broadcast_id
                   JOIN user_bot_users u ON u.telegram_user_id=d.telegram_user_id
                   WHERE d.status='pending' AND d.next_attempt<=?
                     AND u.access_state<>'blocked' AND u.telegram_blocked=0
                     AND b.status IN ('queued','sending')
                   ORDER BY d.id LIMIT ?""",
                (timestamp, max(1, min(int(limit), 50))),
            ).fetchall()
        return [dict(row) for row in rows]

    @staticmethod
    def _refresh_manual_broadcast_status(con: sqlite3.Connection, broadcast_id: int) -> None:
        counts = con.execute(
            """SELECT
                   SUM(CASE WHEN status='pending' THEN 1 ELSE 0 END) AS pending,
                   SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END) AS failed
               FROM user_bot_manual_broadcast_deliveries
               WHERE broadcast_id=?""",
            (int(broadcast_id),),
        ).fetchone()
        pending = int(counts["pending"] or 0)
        failed = int(counts["failed"] or 0)
        if pending:
            con.execute(
                """UPDATE user_bot_manual_broadcasts
                   SET status='sending',completed_at='' WHERE id=?""",
                (int(broadcast_id),),
            )
        else:
            status = "completed_with_errors" if failed else "completed"
            completed_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
            con.execute(
                """UPDATE user_bot_manual_broadcasts
                   SET status=?,completed_at=? WHERE id=?""",
                (status, completed_at, int(broadcast_id)),
            )

    def mark_manual_broadcast_delivery_sent(self, delivery_id: int) -> bool:
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self.connect() as con:
            row = con.execute(
                """SELECT broadcast_id FROM user_bot_manual_broadcast_deliveries
                   WHERE id=? AND status='pending'""",
                (int(delivery_id),),
            ).fetchone()
            if not row:
                return False
            result = con.execute(
                """UPDATE user_bot_manual_broadcast_deliveries
                   SET status='sent',attempts=attempts+1,last_error='',sent_at=?
                   WHERE id=? AND status='pending'""",
                (now, int(delivery_id)),
            )
            self._refresh_manual_broadcast_status(con, int(row["broadcast_id"]))
        return result.rowcount == 1

    def retry_manual_broadcast_delivery(
        self, *, delivery_id: int, error: str, delay_seconds: float,
        max_attempts: int = 8,
    ) -> str:
        with self.connect() as con:
            row = con.execute(
                """SELECT broadcast_id,attempts
                   FROM user_bot_manual_broadcast_deliveries
                   WHERE id=? AND status='pending'""",
                (int(delivery_id),),
            ).fetchone()
            if not row:
                return "missing"
            attempts = int(row["attempts"]) + 1
            status = "failed" if attempts >= max(1, int(max_attempts)) else "pending"
            next_attempt = time.time() + max(1.0, float(delay_seconds))
            con.execute(
                """UPDATE user_bot_manual_broadcast_deliveries
                   SET status=?,attempts=?,next_attempt=?,last_error=?
                   WHERE id=?""",
                (status, attempts, next_attempt, str(error)[:500], int(delivery_id)),
            )
            self._refresh_manual_broadcast_status(con, int(row["broadcast_id"]))
        return status

    def get_manual_broadcast_overview(self, *, limit: int = 5) -> dict:
        unverified_count = self.count_unverified_users()
        with self.connect() as con:
            rows = con.execute(
                """SELECT b.id,b.message,b.target_count,b.status,b.created_at,b.completed_at,
                          SUM(CASE WHEN d.status='sent' THEN 1 ELSE 0 END) AS sent_count,
                          SUM(CASE WHEN d.status='failed' THEN 1 ELSE 0 END) AS failed_count,
                          SUM(CASE WHEN d.status='pending' THEN 1 ELSE 0 END) AS pending_count
                   FROM user_bot_manual_broadcasts b
                   LEFT JOIN user_bot_manual_broadcast_deliveries d
                     ON d.broadcast_id=b.id
                   GROUP BY b.id
                   ORDER BY b.id DESC LIMIT ?""",
                (max(1, min(int(limit), 20)),),
            ).fetchall()
        broadcasts = [dict(row) for row in rows]
        return {
            "unverified_count": unverified_count,
            "broadcasts": broadcasts,
            "active": any(item["status"] in {"queued", "sending"} for item in broadcasts),
        }

    def get_delivery_statistics(self) -> dict:
        """Return lifetime and Tehran-day send counts for each user-bot category."""
        try:
            local_zone = ZoneInfo("Asia/Tehran")
        except Exception:
            local_zone = timezone.utc
        local_now = datetime.now(local_zone)
        today_start = local_now.replace(
            hour=0, minute=0, second=0, microsecond=0
        ).astimezone(timezone.utc).isoformat(timespec="seconds")

        def empty_counts():
            return {
                "sent": 0, "failed": 0, "pending": 0,
                "today_sent": 0, "today_failed": 0,
            }

        categories = {
            "codal": empty_counts(),
            "tsetmc": empty_counts(),
            "tsetmc_state": empty_counts(),
            "bot": empty_counts(),
        }
        with self.connect() as con:
            tables = {
                row["name"] for row in con.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            if "user_bot_deliveries" in tables and "user_bot_messages" in tables:
                delivery_columns = {
                    row["name"] for row in con.execute(
                        "PRAGMA table_info(user_bot_deliveries)"
                    )
                }
                failed_at_expr = (
                    "COALESCE(d.failed_at,'')" if "failed_at" in delivery_columns else "''"
                )
                rows = con.execute(
                    f"""SELECT CASE
                               WHEN m.source='tsetmc' AND m.external_id LIKE 'state-change:%'
                               THEN 'tsetmc_state'
                               ELSE m.source
                           END AS source,
                               SUM(CASE WHEN d.status='sent' THEN 1 ELSE 0 END) AS sent,
                               SUM(CASE WHEN d.status='failed' THEN 1 ELSE 0 END) AS failed,
                               SUM(CASE WHEN d.status='pending' THEN 1 ELSE 0 END) AS pending,
                               SUM(CASE WHEN d.status='sent' AND d.sent_at>=? THEN 1 ELSE 0 END) AS today_sent,
                               SUM(CASE WHEN d.status='failed' AND {failed_at_expr}>=? THEN 1 ELSE 0 END) AS today_failed
                        FROM user_bot_deliveries d
                        JOIN user_bot_messages m ON m.id=d.message_id
                        GROUP BY CASE
                            WHEN m.source='tsetmc' AND m.external_id LIKE 'state-change:%'
                            THEN 'tsetmc_state'
                            ELSE m.source
                        END""",
                    (today_start, today_start),
                ).fetchall()
                for row in rows:
                    key = str(row["source"])
                    if key not in categories:
                        continue
                    for field in categories[key]:
                        categories[key][field] = int(row[field] or 0)

            if "user_bot_bot_sends" in tables:
                row = con.execute(
                    """SELECT
                           SUM(CASE WHEN status='sent' THEN 1 ELSE 0 END) AS sent,
                           SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END) AS failed,
                           SUM(CASE WHEN status='sent' AND occurred_at>=? THEN 1 ELSE 0 END) AS today_sent,
                           SUM(CASE WHEN status='failed' AND occurred_at>=? THEN 1 ELSE 0 END) AS today_failed
                       FROM user_bot_bot_sends""",
                    (today_start, today_start),
                ).fetchone()
                for field in ("sent", "failed", "today_sent", "today_failed"):
                    categories["bot"][field] = int(row[field] or 0)

        total = empty_counts()
        for row in categories.values():
            for field in total:
                total[field] += int(row[field])
        return {
            "timezone": "Asia/Tehran",
            "categories": categories,
            "total": total,
        }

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

    def next_update_offset(self) -> int:
        """Legacy helper; the live poller no longer persists Telegram offsets."""
        with self.connect() as con:
            row = con.execute(
                "SELECT MAX(update_id) AS max_id FROM user_bot_updates"
            ).fetchone()
        return int(row["max_id"] or 0) + 1
