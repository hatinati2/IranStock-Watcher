"""Encrypted, versioned full-instance backup and guarded restore.

The encryption key is deliberately stored outside DATA_DIR and is never
included in the backup archive. Keep a separate copy of that key off-server.
"""
from __future__ import annotations

import hashlib
import hmac
import io
import json
import os
import re
import secrets
import shutil
import sqlite3
import stat
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Mapping

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

BACKUP_MAGIC = b"IRANSTOCK-FULL-BACKUP\x00"
BACKUP_VERSION = 1
MAX_BACKUP_BYTES = 256 * 1024 * 1024
MAX_ARCHIVE_FILES = 8
MAX_ENV_VALUE_LENGTH = 4096
PANEL_ENV_KEYS = (
    "APP_PORT",
    "PANEL_PATH",
    "ADMIN_USER",
    "ADMIN_PASSWORD_HASH",
    "SESSION_SECRET",
    "DATA_DIR",
    "DB_PATH",
    "TZ",
    "USER_BOT_DB_PATH",
)
MANAGER_TABLES = {"settings", "watchlist", "state", "messages", "deliveries"}
USER_BOT_TABLES = {
    "user_bot_users",
    "user_bot_memberships",
    "user_bot_symbols",
    "user_bot_symbol_candidates",
    "user_bot_user_state",
    "user_bot_updates",
    "user_bot_state",
    "user_bot_messages",
    "user_bot_deliveries",
    "user_bot_logs",
}
ARCHIVE_DB_MANAGER = "databases/manager.sqlite3"
ARCHIVE_DB_USER_BOT = "databases/user-bot.sqlite3"
ARCHIVE_USER_BOT_CONFIG = "configuration/user-bot.env"
ARCHIVE_PANEL_ENV = "system/panel-environment.json"
ARCHIVE_MANIFEST = "manifest.json"
AAD = b"iranstock-full-backup|version=1"
_SAFE_ENV_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
_PANEL_PATH_RE = re.compile(r"^[A-Za-z0-9_-]{8,128}$")
_ADMIN_USER_RE = re.compile(r"^[A-Za-z0-9_.-]{3,48}$")


class FullBackupError(ValueError):
    """Raised when a full backup cannot safely be created or restored."""


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _load_key(key_path: str | Path) -> bytes:
    path = Path(key_path)
    if path.is_symlink() or not path.is_file():
        raise FullBackupError(
            "کلید مستقل بک‌آپ پیدا نشد؛ راهنمای ساخت کلید را در صفحه بک‌آپ کامل اجرا کن."
        )
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
        # Group read is needed by the iranstock service account (root:iranstock 0640).
        if mode & 0o027:
            raise FullBackupError("مجوز فایل کلید بک‌آپ ناامن است؛ مجوز 0640 یا 0600 لازم است.")
        raw = path.read_bytes().strip()
    except OSError as exc:
        raise FullBackupError("خواندن کلید بک‌آپ ممکن نیست؛ مالکیت و مجوز فایل را بررسی کن.") from exc

    if len(raw) == 64:
        try:
            key = bytes.fromhex(raw.decode("ascii"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise FullBackupError("قالب کلید بک‌آپ معتبر نیست.") from exc
    elif len(raw) == 32:
        key = raw
    else:
        raise FullBackupError("کلید بک‌آپ باید ۳۲ بایت تصادفی یا ۶۴ رقم هگزادسیمال باشد.")
    if len(key) != 32:
        raise FullBackupError("طول کلید بک‌آپ معتبر نیست.")
    return key


def backup_key_status(key_path: str | Path) -> dict[str, bool]:
    try:
        _load_key(key_path)
        return {"configured": True, "readable": True}
    except FullBackupError:
        return {"configured": False, "readable": False}


def _safe_file_bytes(path: str | Path, *, label: str, max_size: int = 1024 * 1024) -> bytes | None:
    file_path = Path(path)
    if file_path.is_symlink():
        raise FullBackupError(f"فایل {label} نباید پیوند نمادین باشد.")
    if not file_path.exists():
        return None
    if not file_path.is_file():
        raise FullBackupError(f"فایل {label} باید فایل معمولی باشد و پیوند نمادین نباشد.")
    try:
        if file_path.stat().st_size > max_size:
            raise FullBackupError(f"حجم فایل {label} بیش از حد مجاز است.")
        return file_path.read_bytes()
    except OSError as exc:
        raise FullBackupError(f"خواندن فایل {label} ناموفق بود.") from exc


def _sqlite_snapshot(path: str | Path, *, label: str, required_tables: set[str]) -> bytes:
    source_path = Path(path)
    if source_path.is_symlink() or not source_path.is_file():
        raise FullBackupError(f"دیتابیس {label} پیدا نشد یا مسیر آن امن نیست.")
    try:
        with tempfile.TemporaryDirectory(prefix="iranstock-full-backup-") as temp_dir:
            snapshot_path = Path(temp_dir) / "snapshot.sqlite3"
            source = sqlite3.connect(str(source_path), timeout=30)
            target = sqlite3.connect(str(snapshot_path), timeout=30)
            try:
                source.execute("PRAGMA query_only=ON")
                result = source.execute("PRAGMA integrity_check").fetchone()
                if not result or result[0] != "ok":
                    raise FullBackupError(f"سلامت دیتابیس {label} تأیید نشد.")
                source.backup(target, pages=256, sleep=0.01)
                target.commit()
                tables = {
                    row[0] for row in target.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    )
                }
                if not required_tables.issubset(tables):
                    raise FullBackupError(f"ساختار دیتابیس {label} کامل یا سازگار نیست.")
                result = target.execute("PRAGMA integrity_check").fetchone()
                if not result or result[0] != "ok":
                    raise FullBackupError(f"نسخهٔ پشتیبان دیتابیس {label} سالم نیست.")
            finally:
                target.close()
                source.close()
            snapshot = snapshot_path.read_bytes()
            if len(snapshot) > MAX_BACKUP_BYTES:
                raise FullBackupError(f"دیتابیس {label} از سقف حجم بک‌آپ بزرگ‌تر است.")
            return snapshot
    except FullBackupError:
        raise
    except (OSError, sqlite3.Error) as exc:
        raise FullBackupError(f"تهیه snapshot از دیتابیس {label} ناموفق بود.") from exc


def _panel_environment(environment: Mapping[str, object] | None) -> dict[str, str]:
    source = environment or {}
    result: dict[str, str] = {}
    for key in PANEL_ENV_KEYS:
        value = source.get(key)
        if value is None:
            continue
        text = str(value)
        if len(text) > MAX_ENV_VALUE_LENGTH or any(ord(char) < 32 or ord(char) == 127 for char in text):
            raise FullBackupError(f"متغیر محیطی {key} قابل ذخیره‌سازی امن نیست.")
        result[key] = text
    for required in ("APP_PORT", "PANEL_PATH", "ADMIN_USER", "ADMIN_PASSWORD_HASH", "SESSION_SECRET"):
        if not result.get(required):
            raise FullBackupError(f"متغیر ضروری {required} برای بازیابی کامل موجود نیست.")
    if "APP_PORT" in result:
        try:
            port = int(result["APP_PORT"])
        except ValueError as exc:
            raise FullBackupError("پورت پنل در تنظیمات محیطی معتبر نیست.") from exc
        if not 1 <= port <= 65535:
            raise FullBackupError("پورت پنل خارج از محدوده معتبر است.")
    if "PANEL_PATH" in result and not _PANEL_PATH_RE.fullmatch(result["PANEL_PATH"].strip("/")):
        raise FullBackupError("مسیر اختصاصی پنل در تنظیمات محیطی معتبر نیست.")
    if "ADMIN_USER" in result and not _ADMIN_USER_RE.fullmatch(result["ADMIN_USER"]):
        raise FullBackupError("نام کاربری مدیر در تنظیمات محیطی معتبر نیست.")
    return result


def create_full_backup(
    *,
    manager_db_path: str | Path,
    user_bot_db_path: str | Path,
    user_bot_config_path: str | Path,
    key_path: str | Path,
    environment: Mapping[str, object] | None = None,
    app_version: str = "",
) -> bytes:
    """Create one authenticated encrypted archive of all persistent panel data."""
    key = _load_key(key_path)
    members: dict[str, bytes] = {
        ARCHIVE_DB_MANAGER: _sqlite_snapshot(
            manager_db_path, label="پنل مدیر", required_tables=MANAGER_TABLES
        ),
        ARCHIVE_DB_USER_BOT: _sqlite_snapshot(
            user_bot_db_path, label="ربات کاربران", required_tables=USER_BOT_TABLES
        ),
        ARCHIVE_PANEL_ENV: (
            json.dumps(
                _panel_environment(environment), ensure_ascii=False, sort_keys=True, indent=2
            ) + "\n"
        ).encode("utf-8"),
    }
    config_bytes = _safe_file_bytes(user_bot_config_path, label="تنظیمات ربات کاربران")
    if config_bytes is not None:
        members[ARCHIVE_USER_BOT_CONFIG] = config_bytes

    manifest = {
        "format": "iranstock-full-instance",
        "version": BACKUP_VERSION,
        "created_at": _utc_now(),
        "app_version": str(app_version or "")[:128],
        "encrypted": True,
        "contains": {
            "manager_database": True,
            "user_bot_database": True,
            "manager_environment": True,
            "user_bot_credentials_and_channel": config_bytes is not None,
        },
        "files": {
            name: {
                "size": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
            }
            for name, data in sorted(members.items())
        },
    }
    members[ARCHIVE_MANIFEST] = (
        json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    ).encode("utf-8")

    archive_io = io.BytesIO()
    try:
        with zipfile.ZipFile(archive_io, mode="w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
            for name, data in members.items():
                archive.writestr(name, data)
        plaintext = archive_io.getvalue()
    except (OSError, zipfile.BadZipFile) as exc:
        raise FullBackupError("ساخت بستهٔ پشتیبان ناموفق بود.") from exc
    if len(plaintext) > MAX_BACKUP_BYTES:
        raise FullBackupError("حجم بستهٔ پشتیبان از سقف ۲۵۶ مگابایت بیشتر است.")

    nonce = secrets.token_bytes(12)
    encrypted = AESGCM(key).encrypt(nonce, plaintext, AAD)
    result = BACKUP_MAGIC + bytes([BACKUP_VERSION]) + nonce + encrypted
    if len(result) > MAX_BACKUP_BYTES:
        raise FullBackupError("حجم فایل رمزگذاری‌شده از سقف ۲۵۶ مگابایت بیشتر است.")
    return result


def _decrypt_archive(raw_backup: bytes, key: bytes) -> dict[str, bytes]:
    prefix_length = len(BACKUP_MAGIC)
    minimum = prefix_length + 1 + 12 + 16
    if not isinstance(raw_backup, bytes) or len(raw_backup) < minimum:
        raise FullBackupError("فایل بک‌آپ کامل ناقص یا نامعتبر است.")
    if len(raw_backup) > MAX_BACKUP_BYTES:
        raise FullBackupError("حجم فایل بک‌آپ از حد مجاز ۲۵۶ مگابایت بیشتر است.")
    if not raw_backup.startswith(BACKUP_MAGIC):
        raise FullBackupError("این فایل، بک‌آپ کامل IranStock نیست.")
    version = raw_backup[prefix_length]
    if version != BACKUP_VERSION:
        raise FullBackupError("نسخهٔ فایل بک‌آپ کامل پشتیبانی نمی‌شود.")
    nonce_start = prefix_length + 1
    nonce = raw_backup[nonce_start:nonce_start + 12]
    ciphertext = raw_backup[nonce_start + 12:]
    try:
        plaintext = AESGCM(key).decrypt(nonce, ciphertext, AAD)
    except Exception as exc:
        raise FullBackupError("رمزگشایی ممکن نشد؛ کلید جداگانه را بررسی کن یا فایل دست‌کاری شده است.") from exc
    if len(plaintext) > MAX_BACKUP_BYTES:
        raise FullBackupError("محتوای بازشده از حد مجاز بزرگ‌تر است.")

    try:
        with zipfile.ZipFile(io.BytesIO(plaintext), "r") as archive:
            infos = archive.infolist()
            if len(infos) > MAX_ARCHIVE_FILES:
                raise FullBackupError("تعداد اجزای داخل فایل بک‌آپ غیرمجاز است.")
            names = [item.filename for item in infos]
            if len(names) != len(set(names)):
                raise FullBackupError("نام تکراری در فایل بک‌آپ وجود دارد.")
            allowed = {
                ARCHIVE_MANIFEST, ARCHIVE_DB_MANAGER, ARCHIVE_DB_USER_BOT,
                ARCHIVE_PANEL_ENV, ARCHIVE_USER_BOT_CONFIG,
            }
            if set(names) - allowed:
                raise FullBackupError("فایل ناشناخته یا مسیر غیرمجاز در بک‌آپ وجود دارد.")
            if not {ARCHIVE_MANIFEST, ARCHIVE_DB_MANAGER, ARCHIVE_DB_USER_BOT, ARCHIVE_PANEL_ENV}.issubset(names):
                raise FullBackupError("بک‌آپ کامل ناقص است و اجزای ضروری را ندارد.")
            members: dict[str, bytes] = {}
            total = 0
            for info in infos:
                if info.is_dir() or info.file_size < 0 or info.file_size > MAX_BACKUP_BYTES:
                    raise FullBackupError("اندازه یا نوع یکی از اجزای فایل بک‌آپ معتبر نیست.")
                # Reject Unix symlinks and other non-regular file types.
                mode = (info.external_attr >> 16) & 0xFFFF
                if stat.S_IFMT(mode) not in (0, stat.S_IFREG):
                    raise FullBackupError("فایل بک‌آپ نباید شامل پیوند نمادین یا فایل ویژه باشد.")
                total += info.file_size
                if total > MAX_BACKUP_BYTES:
                    raise FullBackupError("حجم بازشدهٔ اجزای بک‌آپ از حد مجاز بیشتر است.")
                members[info.filename] = archive.read(info)
    except FullBackupError:
        raise
    except (OSError, zipfile.BadZipFile, RuntimeError) as exc:
        raise FullBackupError("ساختار آرشیو داخلی بک‌آپ معتبر نیست.") from exc

    try:
        manifest = json.loads(members[ARCHIVE_MANIFEST].decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise FullBackupError("فهرست اجزای بک‌آپ قابل خواندن نیست.") from exc
    if (
        not isinstance(manifest, dict)
        or manifest.get("format") != "iranstock-full-instance"
        or manifest.get("version") != BACKUP_VERSION
        or not isinstance(manifest.get("files"), dict)
    ):
        raise FullBackupError("قالب یا نسخهٔ داخلی بک‌آپ پشتیبانی نمی‌شود.")
    listed = manifest["files"]
    if set(listed) != set(members) - {ARCHIVE_MANIFEST}:
        raise FullBackupError("فهرست اجزای بک‌آپ با فایل‌های واقعی مطابقت ندارد.")
    for name, data in members.items():
        if name == ARCHIVE_MANIFEST:
            continue
        details = listed.get(name)
        if (
            not isinstance(details, dict)
            or details.get("size") != len(data)
            or not isinstance(details.get("sha256"), str)
            or not hmac.compare_digest(
                hashlib.sha256(data).hexdigest(), details["sha256"]
            )
        ):
            raise FullBackupError(f"صحت جزء {name} از بک‌آپ تأیید نشد.")
    return members


def _validate_database(path: Path, required_tables: set[str], label: str) -> None:
    try:
        con = sqlite3.connect(str(path), timeout=10)
        try:
            result = con.execute("PRAGMA integrity_check").fetchone()
            if not result or result[0] != "ok":
                raise FullBackupError(f"سلامت دیتابیس {label} تأیید نشد.")
            tables = {
                row[0] for row in con.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            if not required_tables.issubset(tables):
                raise FullBackupError(f"ساختار دیتابیس {label} با این نسخه سازگار نیست.")
        finally:
            con.close()
    except FullBackupError:
        raise
    except sqlite3.Error as exc:
        raise FullBackupError(f"دیتابیس {label} قابل خواندن نیست.") from exc


def _write_bytes_atomic(path: Path, data: bytes, *, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise FullBackupError("مسیر مقصد بک‌آپ نباید پیوند نمادین باشد.")
    fd, temp_name = tempfile.mkstemp(prefix=".iranstock-restore-", dir=str(path.parent))
    temp_path = Path(temp_name)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_path, path)
        os.chmod(path, mode)
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        temp_path.unlink(missing_ok=True)
        raise


def _prepare_manager_database(data: bytes, path: Path) -> bytes:
    with tempfile.TemporaryDirectory(prefix="iranstock-restore-manager-") as temp_dir:
        staged = Path(temp_dir) / "manager.sqlite3"
        staged.write_bytes(data)
        _validate_database(staged, MANAGER_TABLES, "پنل مدیر")
        con = sqlite3.connect(str(staged), timeout=20)
        try:
            con.execute(
                """UPDATE deliveries
                   SET status='skipped', attempts=attempts+1, next_attempt=0,
                       last_error='Pending delivery suppressed during full restore.'
                   WHERE status='pending'"""
            )
            con.execute(
                """INSERT INTO state(key,value) VALUES('monitor_enabled','false')
                   ON CONFLICT(key) DO UPDATE SET value='false'"""
            )
            con.commit()
            con.execute("PRAGMA journal_mode=DELETE")
        finally:
            con.close()
        _validate_database(staged, MANAGER_TABLES, "پنل مدیر")
        return staged.read_bytes()


def _prepare_user_bot_database(data: bytes) -> bytes:
    with tempfile.TemporaryDirectory(prefix="iranstock-restore-userbot-") as temp_dir:
        staged = Path(temp_dir) / "user-bot.sqlite3"
        staged.write_bytes(data)
        _validate_database(staged, USER_BOT_TABLES, "ربات کاربران")
        con = sqlite3.connect(str(staged), timeout=20)
        try:
            con.execute(
                """UPDATE user_bot_deliveries
                   SET status='skipped', attempts=attempts+1, next_attempt=0,
                       last_error='Pending delivery suppressed during full restore.'
                   WHERE status='pending'"""
            )
            con.execute("UPDATE user_bot_users SET access_state='pending'")
            con.execute("DELETE FROM user_bot_memberships")
            con.execute("DELETE FROM user_bot_symbol_candidates")
            con.execute("DELETE FROM user_bot_user_state")
            con.commit()
            con.execute("PRAGMA journal_mode=DELETE")
        finally:
            con.close()
        _validate_database(staged, USER_BOT_TABLES, "ربات کاربران")
        return staged.read_bytes()


def _systemd_quote(value: str) -> str:
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise FullBackupError("مقدار تنظیم محیطی قابل بازیابی امن نیست.")
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _repoint_user_bot_database_config(data: bytes, database_path: Path) -> bytes:
    try:
        lines = data.decode("utf-8").splitlines()
    except UnicodeDecodeError as exc:
        raise FullBackupError("فایل تنظیمات ربات کاربران با UTF-8 معتبر نیست.") from exc
    output = []
    replaced = False
    for line in lines:
        if line.startswith("USER_BOT_DB_PATH="):
            if replaced:
                raise FullBackupError("مسیر دیتابیس در فایل تنظیمات ربات تکراری است.")
            output.append("USER_BOT_DB_PATH=" + str(database_path))
            replaced = True
        else:
            output.append(line)
    if not replaced:
        output.append("USER_BOT_DB_PATH=" + str(database_path))
    return ("\n".join(output) + "\n").encode("utf-8")


def _render_recovery_environment(
    raw: bytes,
    *,
    manager_db_path: Path,
    user_bot_db_path: Path,
    current_environment: Mapping[str, object] | None,
) -> bytes:
    try:
        values = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise FullBackupError("تنظیمات ورود مدیر در بک‌آپ معتبر نیست.") from exc
    if not isinstance(values, dict) or set(values) - set(PANEL_ENV_KEYS):
        raise FullBackupError("متغیرهای محیطی داخل بک‌آپ شامل فیلد غیرمجاز هستند.")
    normalized = {str(key): str(value) for key, value in values.items()}
    for required in ("ADMIN_USER", "ADMIN_PASSWORD_HASH", "SESSION_SECRET"):
        if not normalized.get(required):
            raise FullBackupError(f"بک‌آپ مقدار ضروری {required} را ندارد.")
    # Keep the new host's data paths; never redirect a restore to an old host path.
    normalized["DATA_DIR"] = str(manager_db_path.parent)
    normalized["DB_PATH"] = str(manager_db_path)
    if "USER_BOT_DB_PATH" in normalized:
        normalized["USER_BOT_DB_PATH"] = str(user_bot_db_path)
    current = current_environment or {}
    if "APP_PORT" not in normalized and current.get("APP_PORT") is not None:
        normalized["APP_PORT"] = str(current["APP_PORT"])
    if "PANEL_PATH" not in normalized and current.get("PANEL_PATH") is not None:
        normalized["PANEL_PATH"] = str(current["PANEL_PATH"])
    if "TZ" not in normalized:
        normalized["TZ"] = "Asia/Tehran"

    lines = []
    for key in PANEL_ENV_KEYS:
        if key not in normalized:
            continue
        if not _SAFE_ENV_RE.fullmatch(key):
            raise FullBackupError("نام متغیر محیطی بازیابی معتبر نیست.")
        value = normalized[key]
        if len(value) > MAX_ENV_VALUE_LENGTH:
            raise FullBackupError(f"مقدار متغیر محیطی {key} بیش از حد طولانی است.")
        lines.append(f"{key}={_systemd_quote(value)}")
    return ("\n".join(lines) + "\n").encode("utf-8")


def restore_full_backup(
    raw_backup: bytes,
    *,
    manager_db_path: str | Path,
    user_bot_db_path: str | Path,
    user_bot_config_path: str | Path,
    key_path: str | Path,
    recovery_dir: str | Path,
    current_environment: Mapping[str, object] | None = None,
) -> dict[str, str | int]:
    """Restore persistent data atomically per file; runtime services stay untouched."""
    key = _load_key(key_path)
    members = _decrypt_archive(raw_backup, key)

    manager_path = Path(manager_db_path)
    user_bot_path = Path(user_bot_db_path)
    config_path = Path(user_bot_config_path)
    recovery_path = Path(recovery_dir)
    if any(path.is_symlink() for path in (manager_path, user_bot_path, config_path, recovery_path)):
        raise FullBackupError("مسیر یکی از فایل‌های مقصد پیوند نمادین است.")

    # Keep one encrypted rollback point for any existing destination before replacement.
    recovery_path.mkdir(parents=True, exist_ok=True)
    pre_restore_path = recovery_path / "pre-restore.iransbackup"
    if manager_path.is_file() and user_bot_path.is_file():
        safety_backup = create_full_backup(
            manager_db_path=manager_path,
            user_bot_db_path=user_bot_path,
            user_bot_config_path=config_path,
            key_path=key_path,
            environment=current_environment,
        )
        _write_bytes_atomic(pre_restore_path, safety_backup, mode=0o600)

    manager_data = _prepare_manager_database(members[ARCHIVE_DB_MANAGER], manager_path)
    user_bot_data = _prepare_user_bot_database(members[ARCHIVE_DB_USER_BOT])
    recovered_environment = _render_recovery_environment(
        members[ARCHIVE_PANEL_ENV],
        manager_db_path=manager_path,
        user_bot_db_path=user_bot_path,
        current_environment=current_environment,
    )
    config_data = members.get(ARCHIVE_USER_BOT_CONFIG)
    if config_data is not None:
        config_data = _repoint_user_bot_database_config(config_data, user_bot_path)

    # Stage every destination before replacing any live file.
    manager_path.parent.mkdir(parents=True, exist_ok=True)
    user_bot_path.parent.mkdir(parents=True, exist_ok=True)
    recovery_path.mkdir(parents=True, exist_ok=True)
    staged_files: list[tuple[Path, Path]] = []
    try:
        for destination, data in (
            (manager_path, manager_data),
            (user_bot_path, user_bot_data),
            (recovery_path / "iranstock-watcher.env", recovered_environment),
        ):
            fd, temp_name = tempfile.mkstemp(prefix=".iranstock-full-", dir=str(destination.parent))
            temp_path = Path(temp_name)
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.chmod(temp_path, 0o600)
            staged_files.append((temp_path, destination))

        config_temp = None
        if config_data is not None:
            fd, temp_name = tempfile.mkstemp(prefix=".iranstock-full-", dir=str(config_path.parent))
            config_temp = Path(temp_name)
            with os.fdopen(fd, "wb") as stream:
                stream.write(config_data)
                stream.flush()
                os.fsync(stream.fileno())
            os.chmod(config_temp, 0o600)

        # Remove stale SQLite sidecars only after all replacement files are ready.
        for database_path in (manager_path, user_bot_path):
            for suffix in ("-wal", "-shm"):
                sidecar = Path(str(database_path) + suffix)
                if sidecar.is_symlink():
                    raise FullBackupError("فایل جانبی SQLite نباید پیوند نمادین باشد.")
                sidecar.unlink(missing_ok=True)

        for temp_path, destination in staged_files:
            os.replace(temp_path, destination)
        if config_temp is not None:
            os.replace(config_temp, config_path)
        else:
            config_path.unlink(missing_ok=True)
        os.chmod(manager_path, 0o600)
        os.chmod(user_bot_path, 0o600)
        if config_path.exists():
            os.chmod(config_path, 0o600)
        os.chmod(recovery_path / "iranstock-watcher.env", 0o600)
    except Exception as exc:
        for temp_path, _ in staged_files:
            temp_path.unlink(missing_ok=True)
        if "config_temp" in locals() and config_temp is not None:
            config_temp.unlink(missing_ok=True)
        if isinstance(exc, FullBackupError):
            raise
        raise FullBackupError("بازیابی کامل در مرحله جایگزینی فایل‌ها ناموفق بود.") from exc

    try:
        manifest = json.loads(members[ARCHIVE_MANIFEST].decode("utf-8"))
    except Exception:
        manifest = {}
    return {
        "manager_environment_path": str(recovery_path / "iranstock-watcher.env"),
        "app_version": str(manifest.get("app_version", "")),
        "created_at": str(manifest.get("created_at", "")),
        "pre_restore_path": str(pre_restore_path) if pre_restore_path.exists() else "",
    }
