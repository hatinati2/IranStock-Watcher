"""Versioned backup/restore for user identities and personal symbol lists.

Bot credentials, proxy settings, membership-cache decisions, message history,
delivery queues, transient conversations, and logs are intentionally excluded.
Restored users must re-verify required-channel membership, and symbol
subscriptions start at restore time to prevent historical notification replay.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

BACKUP_FORMAT = "iranstock-user-bot-members"
BACKUP_VERSION = 1
MAX_USERS = 100_000
MAX_SYMBOLS_PER_USER = 2_000
MAX_TOTAL_SYMBOLS = 500_000


class UserBotBackupError(ValueError):
    """Raised when a user-bot backup is malformed or incompatible."""


def _now_text() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _valid_text(value: Any, *, name: str, max_length: int, required: bool = False) -> str:
    if not isinstance(value, str):
        raise UserBotBackupError(f"فیلد {name} باید متن باشد.")
    result = value.strip()
    if required and not result:
        raise UserBotBackupError(f"فیلد {name} خالی است.")
    if len(result) > max_length:
        raise UserBotBackupError(f"فیلد {name} بیش از حد طولانی است.")
    if any(ord(char) < 32 and char not in "\t\n\r" for char in result):
        raise UserBotBackupError(f"فیلد {name} نویسه نامعتبر دارد.")
    return result


def _valid_id(value: Any, *, name: str) -> int:
    if isinstance(value, bool):
        raise UserBotBackupError(f"شناسه {name} نامعتبر است.")
    try:
        result = int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise UserBotBackupError(f"شناسه {name} نامعتبر است.") from exc
    if result <= 0 or result > 9_223_372_036_854_775_807:
        raise UserBotBackupError(f"شناسه {name} خارج از محدوده است.")
    return result


def _valid_timestamp(value: Any, *, name: str) -> str:
    result = _valid_text(value, name=name, max_length=64, required=True)
    try:
        datetime.fromisoformat(result.replace("Z", "+00:00"))
    except ValueError as exc:
        raise UserBotBackupError(f"زمان {name} معتبر نیست.") from exc
    return result


def export_user_bot_backup(database_path: str | Path) -> bytes:
    """Export all known users and selections from a consistent DB snapshot."""
    path = Path(database_path)
    if not path.is_file():
        raise UserBotBackupError("دیتابیس ربات کاربران هنوز ساخته نشده است.")

    con = sqlite3.connect(path, timeout=15)
    con.row_factory = sqlite3.Row
    try:
        con.execute("PRAGMA query_only=ON")
        con.execute("BEGIN")
        users = con.execute(
            """SELECT telegram_user_id,chat_id,username,first_name,created_at
               FROM user_bot_users ORDER BY telegram_user_id"""
        ).fetchall()
        symbols = con.execute(
            """SELECT telegram_user_id,ins_code,symbol,name,flow
               FROM user_bot_symbols
               ORDER BY telegram_user_id,symbol COLLATE NOCASE"""
        ).fetchall()
        symbols_by_user: dict[int, list[dict[str, str]]] = {}
        for row in symbols:
            symbols_by_user.setdefault(int(row["telegram_user_id"]), []).append({
                "ins_code": str(row["ins_code"]),
                "symbol": str(row["symbol"]),
                "name": str(row["name"] or ""),
                "flow": str(row["flow"] or ""),
            })

        records = []
        for row in users:
            user_id = int(row["telegram_user_id"])
            records.append({
                "telegram_user_id": user_id,
                "chat_id": int(row["chat_id"]),
                "username": str(row["username"] or ""),
                "first_name": str(row["first_name"] or ""),
                "created_at": str(row["created_at"]),
                "symbols": symbols_by_user.get(user_id, []),
            })
        payload = {
            "format": BACKUP_FORMAT,
            "version": BACKUP_VERSION,
            "created_at": _now_text(),
            "users": records,
        }
        canonical = json.dumps(
            payload["users"], ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        payload["users_sha256"] = hashlib.sha256(canonical).hexdigest()
        return (
            json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
        ).encode("utf-8")
    except sqlite3.Error as exc:
        raise UserBotBackupError("خواندن دیتابیس ربات کاربران ناموفق بود.") from exc
    finally:
        con.close()


def _validate_backup(payload: Any) -> list[dict[str, Any]]:
    if not isinstance(payload, dict):
        raise UserBotBackupError("ساختار فایل پشتیبان معتبر نیست.")
    if payload.get("format") != BACKUP_FORMAT:
        raise UserBotBackupError("این فایل، پشتیبان کاربران ربات IranStock نیست.")
    if payload.get("version") != BACKUP_VERSION:
        raise UserBotBackupError("نسخه فایل پشتیبان پشتیبانی نمی‌شود.")
    users = payload.get("users")
    if not isinstance(users, list) or len(users) > MAX_USERS:
        raise UserBotBackupError("فهرست کاربران در فایل پشتیبان معتبر نیست.")

    canonical = json.dumps(
        users, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    expected = hashlib.sha256(canonical).hexdigest()
    supplied = payload.get("users_sha256")
    import hmac
    if not isinstance(supplied, str) or not hmac.compare_digest(expected, supplied):
        raise UserBotBackupError("صحت فایل پشتیبان تأیید نشد.")

    normalized: list[dict[str, Any]] = []
    seen_users: set[int] = set()
    total_symbols = 0
    for raw_user in users:
        if not isinstance(raw_user, dict):
            raise UserBotBackupError("رکورد کاربر در فایل پشتیبان معتبر نیست.")
        user_id = _valid_id(raw_user.get("telegram_user_id"), name="کاربر")
        chat_id = _valid_id(raw_user.get("chat_id"), name="گفت‌وگو")
        if chat_id != user_id:
            raise UserBotBackupError("در ربات خصوصی، شناسه گفت‌وگو باید با شناسه کاربر یکسان باشد.")
        if user_id in seen_users:
            raise UserBotBackupError("شناسه کاربر تکراری در فایل پشتیبان وجود دارد.")
        seen_users.add(user_id)
        created_at = _valid_timestamp(raw_user.get("created_at"), name="عضویت")
        raw_symbols = raw_user.get("symbols", [])
        if not isinstance(raw_symbols, list) or len(raw_symbols) > MAX_SYMBOLS_PER_USER:
            raise UserBotBackupError("فهرست نمادهای یک کاربر معتبر نیست.")
        symbols = []
        seen_codes: set[str] = set()
        for raw_symbol in raw_symbols:
            if not isinstance(raw_symbol, dict):
                raise UserBotBackupError("رکورد نماد در فایل پشتیبان معتبر نیست.")
            ins_code = _valid_text(
                raw_symbol.get("ins_code"), name="کد نماد", max_length=64, required=True
            )
            if ins_code in seen_codes:
                raise UserBotBackupError("کد نماد تکراری برای یک کاربر وجود دارد.")
            seen_codes.add(ins_code)
            symbols.append({
                "ins_code": ins_code,
                "symbol": _valid_text(
                    raw_symbol.get("symbol"), name="نماد", max_length=64, required=True
                ),
                "name": _valid_text(
                    raw_symbol.get("name", ""), name="نام شرکت", max_length=256
                ),
                "flow": _valid_text(
                    raw_symbol.get("flow", ""), name="بازار", max_length=128
                ),
            })
        total_symbols += len(symbols)
        if total_symbols > MAX_TOTAL_SYMBOLS:
            raise UserBotBackupError("تعداد کل نمادها در فایل پشتیبان بیش از حد مجاز است.")
        normalized.append({
            "telegram_user_id": user_id,
            "chat_id": chat_id,
            "username": _valid_text(
                raw_user.get("username", ""), name="نام کاربری", max_length=64
            ),
            "first_name": _valid_text(
                raw_user.get("first_name", ""), name="نام", max_length=128
            ),
            "created_at": created_at,
            "symbols": symbols,
        })
    return normalized


def restore_user_bot_backup(database_path: str | Path, raw_backup: bytes) -> dict[str, int]:
    """Merge a backup into the target DB without importing any outbound queue.

    Existing users not present in the backup are preserved. For users present
    in the backup, their symbol list is replaced by the backed-up selection.
    Imported users are marked pending so Telegram membership must be checked
    again. Every imported symbol receives a fresh added_at timestamp so the new
    server starts a clean notification baseline without making users reselect.
    """
    if not isinstance(raw_backup, bytes) or len(raw_backup) > 10 * 1024 * 1024:
        raise UserBotBackupError("حجم فایل پشتیبان از حد مجاز ۱۰ مگابایت بیشتر است.")
    try:
        payload = json.loads(raw_backup.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise UserBotBackupError("فایل پشتیبان JSON معتبر نیست.") from exc

    users = _validate_backup(payload)
    now = _now_text()
    path = Path(database_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path, timeout=30)
    try:
        con.execute("PRAGMA foreign_keys=ON")
        con.execute("BEGIN IMMEDIATE")
        total_symbols = 0
        for user in users:
            user_id = user["telegram_user_id"]
            con.execute(
                """INSERT INTO user_bot_users
                   (telegram_user_id,chat_id,username,first_name,access_state,created_at,last_seen_at)
                   VALUES(?,?,?,?, 'pending', ?, ?)
                   ON CONFLICT(telegram_user_id) DO UPDATE SET
                     chat_id=excluded.chat_id,
                     username=excluded.username,
                     first_name=excluded.first_name,
                     access_state='pending',
                     last_seen_at=excluded.last_seen_at""",
                (
                    user_id, user["chat_id"], user["username"], user["first_name"],
                    user["created_at"], now,
                ),
            )
            # Never carry a pending historical notification across a restore.
            con.execute(
                """UPDATE user_bot_deliveries
                   SET status='skipped',
                       attempts=attempts+1,
                       last_error='Pending delivery suppressed during user-bot restore.'
                   WHERE telegram_user_id=? AND status='pending'""",
                (user_id,),
            )
            # Never import a cached channel-membership decision from another host.
            con.execute(
                "DELETE FROM user_bot_memberships WHERE telegram_user_id=?",
                (user_id,),
            )
            con.execute(
                "DELETE FROM user_bot_user_state WHERE telegram_user_id=?",
                (user_id,),
            )
            con.execute(
                "DELETE FROM user_bot_symbol_candidates WHERE telegram_user_id=?",
                (user_id,),
            )
            # Restore the exact watchlist for this imported user.
            con.execute(
                "DELETE FROM user_bot_symbols WHERE telegram_user_id=?",
                (user_id,),
            )
            for symbol in user["symbols"]:
                con.execute(
                    """INSERT INTO user_bot_symbols
                       (telegram_user_id,ins_code,symbol,name,flow,added_at)
                       VALUES(?,?,?,?,?,?)
                       ON CONFLICT(telegram_user_id,ins_code) DO UPDATE SET
                         symbol=excluded.symbol,
                         name=excluded.name,
                         flow=excluded.flow,
                         added_at=excluded.added_at""",
                    (
                        user_id, symbol["ins_code"], symbol["symbol"],
                        symbol["name"], symbol["flow"], now,
                    ),
                )
                total_symbols += 1
        con.commit()
        return {"users": len(users), "symbols": total_symbols}
    except Exception as exc:
        con.rollback()
        if isinstance(exc, UserBotBackupError):
            raise
        if isinstance(exc, sqlite3.Error):
            raise UserBotBackupError("بازیابی اطلاعات کاربران ناموفق بود؛ ساختار دیتابیس را بررسی کن.") from exc
        raise
    finally:
        con.close()
