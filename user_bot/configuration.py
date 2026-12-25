"""Secure, isolated configuration for the end-user Telegram bot.

The bot token is stored only in a dedicated systemd EnvironmentFile, never in
the manager database or a template response. Values are deliberately restricted
to keep the EnvironmentFile format unambiguous and injection-safe.
"""
from __future__ import annotations

import base64
import os
import re
import tempfile
from pathlib import Path
from urllib.parse import urlsplit


class UserBotConfigurationError(ValueError):
    """Raised when an admin-supplied bot setting is invalid."""


_PROXY_ENV_KEY = "USER_BOT_TELEGRAM_PROXY_B64"


def _validate_proxy_snapshot(value: str) -> str:
    proxy = str(value or "")
    if len(proxy) > 32768:
        raise UserBotConfigurationError("مجموع تنظیمات پراکسی تلگرام بیش از اندازه مجاز است.")
    entries = []
    for line in proxy.splitlines():
        item = line.strip()
        if not item or item.startswith("#"):
            continue
        if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in item):
            raise UserBotConfigurationError("هر لینک پراکسی باید در یک خط و بدون فاصله اضافی باشد.")
        entries.append(item)
    if len(entries) > 8:
        raise UserBotConfigurationError("حداکثر ۸ پراکسی تلگرام قابل تعریف است.")
    return "\n".join(entries)


def decode_telegram_proxy_b64(value: str) -> str:
    encoded = str(value or "").strip()
    if not encoded:
        return ""
    if len(encoded) > 16384:
        raise UserBotConfigurationError("تنظیم پراکسی رمزگذاری‌شده بیش از اندازه مجاز است.")
    try:
        decoded = base64.b64decode(
            encoded.encode("ascii"), altchars=b"-_", validate=True
        ).decode("utf-8")
    except (ValueError, UnicodeError) as exc:
        raise UserBotConfigurationError("تنظیم پراکسی ربات قابل خواندن نیست.") from exc
    return _validate_proxy_snapshot(decoded)


DEFAULTS = {
    "token": "",
    "required_channel": "",
    "join_url": "",
    "tsetmc_interval": "45",
    "tsetmc_state_interval": "60",
    "codal_interval": "180",
    "database_path": "",
    "log_level": "INFO",
    "telegram_proxy": "",
}

_ENV_TO_FIELD = {
    "USER_BOT_TOKEN": "token",
    "USER_BOT_REQUIRED_CHANNEL": "required_channel",
    "USER_BOT_JOIN_URL": "join_url",
    "USER_BOT_TSETMC_INTERVAL": "tsetmc_interval",
    "USER_BOT_TSETMC_STATE_INTERVAL": "tsetmc_state_interval",
    "USER_BOT_CODAL_INTERVAL": "codal_interval",
    "USER_BOT_DB_PATH": "database_path",
    "USER_BOT_LOG_LEVEL": "log_level",
}
_FIELD_TO_ENV = {value: key for key, value in _ENV_TO_FIELD.items()}

_TOKEN_RE = re.compile(r"^[0-9]{5,}:[A-Za-z0-9_-]{6,}$")
_CHANNEL_RE = re.compile(r"^(?:-100[0-9]{5,}|@[A-Za-z0-9_]{5,32})$")
_JOIN_PATH_RE = re.compile(
    r"^/(?:[A-Za-z0-9_]{5,32}|\+[A-Za-z0-9_-]{10,}|joinchat/[A-Za-z0-9_-]{10,})$"
)


def _validate_token(value: str) -> str:
    token = str(value or "").strip()
    if token and not _TOKEN_RE.fullmatch(token):
        raise UserBotConfigurationError("قالب توکن ربات معتبر نیست.")
    return token


def _validate_channel(value: str) -> str:
    channel = str(value or "").strip()
    if not _CHANNEL_RE.fullmatch(channel):
        raise UserBotConfigurationError(
            "شناسه کانال باید به‌شکل @username یا شناسه عددی -100... باشد."
        )
    return channel


def _validate_join_url(value: str) -> str:
    url = str(value or "").strip()
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or parsed.netloc.lower() != "t.me"
        or parsed.query
        or parsed.fragment
        or parsed.username
        or parsed.password
        or not _JOIN_PATH_RE.fullmatch(parsed.path)
    ):
        raise UserBotConfigurationError(
            "لینک عضویت باید یک پیوند معتبر و مستقیم HTTPS از دامنه t.me باشد."
        )
    return url


def _validate_interval(value: str, field: str, minimum: int, maximum: int) -> str:
    raw = str(value or "").strip()
    try:
        number = int(raw)
    except (TypeError, ValueError) as exc:
        raise UserBotConfigurationError("فاصله بررسی باید عدد صحیح باشد.") from exc
    if not minimum <= number <= maximum:
        raise UserBotConfigurationError(
            f"فاصله {field} باید بین {minimum} و {maximum} ثانیه باشد."
        )
    return str(number)


def read_user_bot_configuration(path: str | Path) -> dict[str, str]:
    """Read only the known key/value pairs from the independent env file."""
    file_path = Path(path)
    values = dict(DEFAULTS)
    if file_path.is_symlink():
        raise UserBotConfigurationError("فایل تنظیمات ربات نباید پیوند نمادین باشد.")
    if not file_path.exists():
        return values

    seen = set()
    try:
        raw_lines = file_path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise UserBotConfigurationError("خواندن فایل تنظیمات ربات ناموفق بود.") from exc

    for line in raw_lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        key, separator, raw_value = stripped.partition("=")
        if not separator or (key not in _ENV_TO_FIELD and key != _PROXY_ENV_KEY) or key in seen:
            raise UserBotConfigurationError("ساختار فایل تنظیمات ربات معتبر نیست.")
        # Accept systemd-compatible quoted values from a legacy env file.
        if raw_value != raw_value.strip():
            raise UserBotConfigurationError("مقدار نامعتبر در فایل تنظیمات ربات وجود دارد.")
        if len(raw_value) >= 2 and raw_value[0] == raw_value[-1] and raw_value[0] in {"'", '"'}:
            raw_value = raw_value[1:-1]
        if any(ch in raw_value for ch in "\r\n\x00\"'\\"):
            raise UserBotConfigurationError("مقدار نامعتبر در فایل تنظیمات ربات وجود دارد.")
        seen.add(key)
        if key == _PROXY_ENV_KEY:
            values["telegram_proxy"] = decode_telegram_proxy_b64(raw_value)
        else:
            values[_ENV_TO_FIELD[key]] = raw_value

    values["token"] = _validate_token(values["token"])
    if values["required_channel"]:
        values["required_channel"] = _validate_channel(values["required_channel"])
    if values["join_url"]:
        values["join_url"] = _validate_join_url(values["join_url"])
    values["tsetmc_interval"] = _validate_interval(
        values["tsetmc_interval"], "TSETMC", 20, 600
    )
    values["tsetmc_state_interval"] = _validate_interval(
        values["tsetmc_state_interval"], "تغییر وضعیت نماد", 20, 600
    )
    values["codal_interval"] = _validate_interval(
        values["codal_interval"], "کدال", 120, 3600
    )
    database_path = values["database_path"]
    if database_path and (
        not database_path.startswith("/")
        or any(ch.isspace() for ch in database_path)
        or any(ch in {"\x00", '"', "'", "=", "\\"} for ch in database_path)
        or ".." in Path(database_path).parts
    ):
        raise UserBotConfigurationError("مسیر دیتابیس مستقل ربات معتبر نیست.")
    log_level = str(values["log_level"]).upper()
    if log_level not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
        raise UserBotConfigurationError("سطح لاگ ربات معتبر نیست.")
    values["log_level"] = log_level
    return values


def save_user_bot_configuration(
    path: str | Path,
    *,
    token: str,
    required_channel: str,
    join_url: str,
    tsetmc_interval: str,
    codal_interval: str,
    tsetmc_state_interval: str = "60",
    clear_token: bool = False,
    telegram_proxy: str | None = None,
) -> dict[str, str]:
    """Atomically save the bot env file with owner-only permissions.

    An empty password field preserves an existing token. Clearing it requires
    the explicit clear_token switch.
    """
    file_path = Path(path)
    previous = read_user_bot_configuration(file_path)
    supplied_token = str(token or "").strip()
    if clear_token:
        saved_token = ""
    elif supplied_token:
        saved_token = _validate_token(supplied_token)
    else:
        saved_token = previous["token"]

    values = {
        "token": saved_token,
        "required_channel": _validate_channel(required_channel),
        "join_url": _validate_join_url(join_url),
        "tsetmc_interval": _validate_interval(tsetmc_interval, "TSETMC", 20, 600),
        "tsetmc_state_interval": _validate_interval(
            tsetmc_state_interval, "تغییر وضعیت نماد", 20, 600
        ),
        "codal_interval": _validate_interval(codal_interval, "کدال", 120, 3600),
        "database_path": previous["database_path"],
        "log_level": previous["log_level"],
        "telegram_proxy": _validate_proxy_snapshot(
            previous["telegram_proxy"] if telegram_proxy is None else telegram_proxy
        ),
    }

    file_path.parent.mkdir(mode=0o750, parents=True, exist_ok=True)
    if file_path.is_symlink():
        raise UserBotConfigurationError("فایل تنظیمات ربات نباید پیوند نمادین باشد.")

    lines = []
    for field in (
        "token", "required_channel", "join_url", "tsetmc_interval",
        "tsetmc_state_interval", "codal_interval", "database_path", "log_level"
    ):
        value = values[field]
        if field in {"token", "database_path"} and not value:
            continue
        lines.append(f"{_FIELD_TO_ENV[field]}={value}")
    if values["telegram_proxy"]:
        proxy_b64 = base64.urlsafe_b64encode(
            values["telegram_proxy"].encode("utf-8")
        ).decode("ascii")
        lines.append(f"{_PROXY_ENV_KEY}={proxy_b64}")
    payload = "\n".join(lines) + "\n"

    fd, temporary_name = tempfile.mkstemp(
        prefix=f".{file_path.name}.", suffix=".tmp", dir=str(file_path.parent)
    )
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_name, file_path)
        os.chmod(file_path, 0o600)
        try:
            directory_fd = os.open(file_path.parent, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        except OSError:
            pass
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        try:
            os.unlink(temporary_name)
        except OSError:
            pass
        raise

    return values


def public_user_bot_configuration(values: dict[str, str]) -> dict:
    token = values.get("token", "")
    masked = ""
    if token:
        masked = token[:3] + "••••••" + token[-4:]
    ready = bool(token and values.get("required_channel") and values.get("join_url"))
    return {
        "token_configured": bool(token),
        "token_masked": masked,
        "required_channel": values.get("required_channel", ""),
        "join_url": values.get("join_url", ""),
        "tsetmc_interval": values.get("tsetmc_interval", "45"),
        "tsetmc_state_interval": values.get("tsetmc_state_interval", "60"),
        "codal_interval": values.get("codal_interval", "180"),
        "ready": ready,
    }
