"""Secure API-provider registry for the panel and user-bot collectors.

Provider order is scoped to interchangeable data groups. Secrets are stored
server-side in this owner-only JSON file and are never exposed to templates.
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import stat
import tempfile
import time
from contextlib import contextmanager

import requests
from pathlib import Path

DEFAULT_API_PROVIDERS_PATH = Path(
    os.environ.get(
        "IRANSTOCK_API_PROVIDERS_PATH",
        "/opt/iranstock-watcher/data/api-providers.json",
    )
)
BRsAPI_CODAL_URL = "https://api.brsapi.ir/Codal/v2/Announcement.php"
BRsAPI_OBSERVER_URL = "https://api.brsapi.ir/Tsetmc/Exclusive/ObserverMessage.php"
BRsAPI_MIN_REQUEST_GAP_SECONDS = 0.36
BRsAPI_REQUEST_GATE_PATH = DEFAULT_API_PROVIDERS_PATH.with_name("brsapi-request-gate.lock")

CODAL_PROVIDER_IDS = (
    "brsapi_codal",
    "codal_search",
    "tsetmc_prepared_symbol",
    "tsetmc_prepared_global",
)

PROVIDER_METADATA = {
    "brsapi_codal": {
        "title": "BrsApi · Codal V2",
        "group": "codal",
        "description": "دریافت سراسری اطلاعیه‌های کدال از BrsApi؛ هر صفحه حداکثر ۲۰ اطلاعیه.",
        "requires_key": True,
    },
    "codal_search": {
        "title": "Codal · جست‌وجوی مستقیم",
        "group": "codal",
        "description": "جست‌وجوی اطلاعیه‌ها به تفکیک نماد از سرویس مستقیم کدال.",
        "requires_key": False,
    },
    "tsetmc_prepared_symbol": {
        "title": "TSETMC · فهرست نمادمحور",
        "group": "codal",
        "description": "منبع جایگزین اطلاعیه‌های آماده‌شده برای هر نماد.",
        "requires_key": False,
    },
    "tsetmc_prepared_global": {
        "title": "TSETMC · فهرست عمومی",
        "group": "codal",
        "description": "منبع پشتیبان عمومی TSETMC برای اطلاعیه‌های نمادهای باقی‌مانده.",
        "requires_key": False,
    },
}

DEFAULT_SETTINGS = {
    "version": 1,
    "codal_order": list(CODAL_PROVIDER_IDS),
    "codal_enabled": [
        "codal_search",
        "tsetmc_prepared_symbol",
        "tsetmc_prepared_global",
    ],
    "brsapi_api_key": "",
    "brsapi_observer_api_key": "",
    "brsapi_pages_per_cycle": 10,
}


@contextmanager
def brsapi_request_slot(
    path: str | Path = BRsAPI_REQUEST_GATE_PATH,
    *,
    minimum_gap_seconds: float = BRsAPI_MIN_REQUEST_GAP_SECONDS,
):
    """Serialize BrsApi requests across the panel and user-bot processes.

    The lock file stores only the timestamp of the last completed request. It
    contains no API key or request data and is created with mode 0600.
    """
    gate_path = Path(path)
    gate_path.parent.mkdir(mode=0o750, parents=True, exist_ok=True)
    if gate_path.is_symlink():
        raise ApiProviderConfigurationError("فایل قفل درخواست BrsApi نباید پیوند نمادین باشد.")
    flags = os.O_RDWR | os.O_CREAT
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(gate_path, flags, 0o600)
    except OSError as exc:
        raise ApiProviderConfigurationError("ساخت قفل مشترک درخواست BrsApi ناموفق بود.") from exc

    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ApiProviderConfigurationError("مسیر قفل درخواست BrsApi باید فایل عادی باشد.")
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "r+", encoding="ascii") as handle:
            fd = -1
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                handle.seek(0)
                raw_timestamp = handle.read(64).strip()
                try:
                    last_finished = float(raw_timestamp) if raw_timestamp else 0.0
                except ValueError:
                    last_finished = 0.0
                remaining = max(
                    0.0,
                    float(minimum_gap_seconds) - (time.time() - last_finished),
                )
                if remaining:
                    time.sleep(remaining)
                # Persist the request start before network I/O so a hard
                # process termination still leaves a safe next-request time.
                handle.seek(0)
                handle.truncate()
                handle.write(f"{time.time():.6f}\n")
                handle.flush()
                os.fsync(handle.fileno())
                try:
                    yield
                finally:
                    handle.seek(0)
                    handle.truncate()
                    handle.write(f"{time.time():.6f}\n")
                    handle.flush()
                    os.fsync(handle.fileno())
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    finally:
        if fd >= 0:
            os.close(fd)


def fetch_brsapi_observer_messages(
    api_key: str,
    *,
    session=None,
    timeout=(5, 25),
    gate_path: str | Path | None = None,
) -> list[dict]:
    """Fetch the latest market-supervisor messages from the dedicated BrsApi API.

    The API key is sent only as a query parameter and is never included in
    raised error messages or structured logs.
    """
    key = str(api_key or "").strip()
    if not key:
        raise RuntimeError("کلید API پیام ناظر BrsApi ثبت نشده است.")
    client = session or requests
    request_gate_path = gate_path or BRsAPI_REQUEST_GATE_PATH
    try:
        with brsapi_request_slot(
            request_gate_path,
            minimum_gap_seconds=BRsAPI_MIN_REQUEST_GAP_SECONDS,
        ):
            response = client.get(
                BRsAPI_OBSERVER_URL,
                params={"key": key},
                timeout=timeout,
                headers={
                    "User-Agent": "Mozilla/5.0",
                    "Accept": "application/json",
                },
            )
    except requests.RequestException as exc:
        raise RuntimeError(
            "ارتباط با API پیام ناظر BrsApi برقرار نشد ("
            + type(exc).__name__ + ")."
        ) from None
    except Exception as exc:
        # Keep secret-bearing request URLs out of error text and logs.
        if "key" in str(exc).lower() or isinstance(exc, (ValueError, OSError)):
            raise RuntimeError(
                "درخواست API پیام ناظر BrsApi ناموفق بود ("
                + type(exc).__name__ + ")."
            ) from None
        raise

    if int(getattr(response, "status_code", 0) or 0) != 200:
        raise RuntimeError(
            "API پیام ناظر BrsApi پاسخ HTTP "
            + str(int(getattr(response, "status_code", 0) or 0))
            + " برگرداند."
        )
    try:
        payload = response.json()
    except (ValueError, TypeError):
        raise RuntimeError("پاسخ API پیام ناظر BrsApi، JSON معتبر نیست.") from None
    if not isinstance(payload, list):
        raise RuntimeError("ساختار پاسخ API پیام ناظر BrsApi معتبر نیست.")
    return [item for item in payload if isinstance(item, dict)]


class ApiProviderConfigurationError(ValueError):
    """Raised when API-provider settings are invalid or unsafe."""


def _validate_api_key(value: str) -> str:
    key = str(value or "").strip()
    if not key:
        return ""
    if (
        len(key) > 512
        or any(ord(char) < 33 or ord(char) > 126 for char in key)
        or any(ord(char) in {34, 35, 39, 92} for char in key)
    ):
        raise ApiProviderConfigurationError("قالب کلید API معتبر نیست.")
    return key


def _normalize_provider_list(values, *, label: str) -> list[str]:
    if not isinstance(values, (list, tuple)):
        raise ApiProviderConfigurationError(f"ساختار {label} معتبر نیست.")
    result = [str(value) for value in values]
    if len(result) != len(set(result)):
        raise ApiProviderConfigurationError(f"مقادیر تکراری در {label} مجاز نیست.")
    if any(value not in CODAL_PROVIDER_IDS for value in result):
        raise ApiProviderConfigurationError(f"یک منبع ناشناخته در {label} وجود دارد.")
    return result


def read_api_provider_settings(path: str | Path = DEFAULT_API_PROVIDERS_PATH) -> dict:
    file_path = Path(path)
    if file_path.is_symlink():
        raise ApiProviderConfigurationError("فایل تنظیمات API نباید پیوند نمادین باشد.")
    values = dict(DEFAULT_SETTINGS)
    values["codal_order"] = list(DEFAULT_SETTINGS["codal_order"])
    values["codal_enabled"] = list(DEFAULT_SETTINGS["codal_enabled"])
    if not file_path.exists():
        return values
    if not file_path.is_file() or file_path.stat().st_size > 32 * 1024:
        raise ApiProviderConfigurationError("فایل تنظیمات API معتبر نیست.")
    try:
        stored = json.loads(file_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ApiProviderConfigurationError("خواندن تنظیمات API ناموفق بود.") from exc
    if not isinstance(stored, dict) or set(stored) - set(DEFAULT_SETTINGS):
        raise ApiProviderConfigurationError("ساختار فایل تنظیمات API معتبر نیست.")
    values.update(stored)
    order = _normalize_provider_list(values["codal_order"], label="ترتیب منابع کدال")
    enabled = _normalize_provider_list(values["codal_enabled"], label="منابع فعال کدال")
    if set(order) != set(CODAL_PROVIDER_IDS) or len(order) != len(CODAL_PROVIDER_IDS):
        raise ApiProviderConfigurationError("ترتیب منابع کدال باید همهٔ منابع را دقیقاً یک‌بار داشته باشد.")
    if not enabled:
        raise ApiProviderConfigurationError("حداقل یک منبع کدال باید فعال باشد.")
    values["codal_order"] = order
    values["codal_enabled"] = enabled
    values["brsapi_api_key"] = _validate_api_key(values.get("brsapi_api_key", ""))
    values["brsapi_observer_api_key"] = _validate_api_key(
        values.get("brsapi_observer_api_key", "")
    )
    try:
        pages_per_cycle = int(values.get("brsapi_pages_per_cycle", 10))
    except (TypeError, ValueError):
        raise ApiProviderConfigurationError("تعداد صفحات BrsApi باید عددی بین ۲ تا ۱۰۰ باشد.")
    if not 2 <= pages_per_cycle <= 100:
        raise ApiProviderConfigurationError("تعداد صفحات BrsApi باید بین ۲ تا ۱۰۰ باشد.")
    values["brsapi_pages_per_cycle"] = pages_per_cycle
    if "brsapi_codal" in enabled and not values["brsapi_api_key"]:
        raise ApiProviderConfigurationError("برای فعال‌کردن BrsApi ابتدا کلید API را ثبت کن.")
    values["version"] = 1
    return values


def save_api_provider_settings(
    path: str | Path = DEFAULT_API_PROVIDERS_PATH,
    *,
    codal_order,
    codal_enabled,
    brsapi_api_key: str = "",
    clear_brsapi_api_key: bool = False,
    brsapi_observer_api_key: str = "",
    clear_brsapi_observer_api_key: bool = False,
    brsapi_pages_per_cycle: int | None = None,
) -> dict:
    file_path = Path(path)
    previous = read_api_provider_settings(file_path)
    order = _normalize_provider_list(codal_order, label="ترتیب منابع کدال")
    enabled = _normalize_provider_list(codal_enabled, label="منابع فعال کدال")
    if set(order) != set(CODAL_PROVIDER_IDS) or len(order) != len(CODAL_PROVIDER_IDS):
        raise ApiProviderConfigurationError("اولویت‌ها باید از ۱ تا ۴، بدون تکرار و برای همهٔ منابع تعیین شوند.")
    if not enabled:
        raise ApiProviderConfigurationError("حداقل یک منبع کدال باید فعال باشد.")
    supplied_key = str(brsapi_api_key or "").strip()
    if clear_brsapi_api_key:
        saved_key = ""
    elif supplied_key:
        saved_key = _validate_api_key(supplied_key)
    else:
        saved_key = previous["brsapi_api_key"]
    if "brsapi_codal" in enabled and not saved_key:
        raise ApiProviderConfigurationError("برای فعال‌کردن BrsApi ابتدا کلید API را وارد کن.")
    supplied_observer_key = str(brsapi_observer_api_key or "").strip()
    if clear_brsapi_observer_api_key:
        saved_observer_key = ""
    elif supplied_observer_key:
        saved_observer_key = _validate_api_key(supplied_observer_key)
    else:
        saved_observer_key = previous["brsapi_observer_api_key"]
    try:
        pages_per_cycle = (
            previous["brsapi_pages_per_cycle"]
            if brsapi_pages_per_cycle is None
            else int(brsapi_pages_per_cycle)
        )
    except (TypeError, ValueError):
        raise ApiProviderConfigurationError("تعداد صفحات BrsApi باید عددی بین ۲ تا ۱۰۰ باشد.")
    if not 2 <= pages_per_cycle <= 100:
        raise ApiProviderConfigurationError("تعداد صفحات BrsApi باید بین ۲ تا ۱۰۰ باشد.")

    values = {
        "version": 1,
        "codal_order": order,
        "codal_enabled": enabled,
        "brsapi_api_key": saved_key,
        "brsapi_observer_api_key": saved_observer_key,
        "brsapi_pages_per_cycle": pages_per_cycle,
    }
    file_path.parent.mkdir(mode=0o750, parents=True, exist_ok=True)
    if file_path.is_symlink():
        raise ApiProviderConfigurationError("فایل تنظیمات API نباید پیوند نمادین باشد.")
    fd, temporary_name = tempfile.mkstemp(
        prefix=f".{file_path.name}.", suffix=".tmp", dir=str(file_path.parent)
    )
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(values, handle, ensure_ascii=False, sort_keys=True)
            handle.write("\n")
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


def public_api_provider_settings(values: dict) -> dict:
    enabled = set(values.get("codal_enabled", []))
    order = list(values.get("codal_order", CODAL_PROVIDER_IDS))
    providers = []
    for provider_id in order:
        metadata = PROVIDER_METADATA[provider_id]
        providers.append({
            "id": provider_id,
            **metadata,
            "enabled": provider_id in enabled,
            "priority": order.index(provider_id) + 1,
            "key_configured": bool(
                values.get("brsapi_api_key") if provider_id == "brsapi_codal" else True
            ),
        })
    return {
        "providers": providers,
        "brsapi_key_configured": bool(values.get("brsapi_api_key")),
        "brsapi_observer_key_configured": bool(values.get("brsapi_observer_api_key")),
        "brsapi_pages_per_cycle": int(values.get("brsapi_pages_per_cycle", 10)),
        "codal_enabled_count": len(enabled),
        "config_path": str(DEFAULT_API_PROVIDERS_PATH),
    }
