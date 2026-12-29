import json
import os
import stat
import tempfile
import time
import unittest
from datetime import timedelta
from pathlib import Path

import jdatetime

from user_bot.api_providers import (
    CODAL_PROVIDER_IDS,
    ApiProviderConfigurationError,
    read_api_provider_settings,
    save_api_provider_settings,
    public_api_provider_settings,
    BRsAPI_CODAL_URL,
    BRsAPI_OBSERVER_URL,
    fetch_brsapi_observer_messages,
)
from user_bot.database import UserBotDatabase
from user_bot.market_data import UserMarketCollector, TEHRAN_TZ
from datetime import datetime


class ApiProviderSettingsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="iranstock-api-providers-")
        self.path = Path(self.temp.name) / "api-providers.json"

    def tearDown(self):
        self.temp.cleanup()

    def test_defaults_keep_legacy_codal_sources_active_until_brsapi_is_configured(self):
        values = read_api_provider_settings(self.path)
        self.assertEqual(values["codal_order"], list(CODAL_PROVIDER_IDS))
        self.assertNotIn("brsapi_codal", values["codal_enabled"])
        public = public_api_provider_settings(values)
        self.assertFalse(public["brsapi_key_configured"])
        self.assertNotIn("brsapi_api_key", public)

    def test_observer_api_key_is_stored_separately_and_can_be_cleared(self):
        saved = save_api_provider_settings(
            self.path,
            codal_order=list(CODAL_PROVIDER_IDS),
            codal_enabled=["brsapi_codal", "codal_search"],
            brsapi_api_key="codal-key-123456789",
            brsapi_observer_api_key="observer-key-987654321",
        )
        self.assertEqual(saved["brsapi_api_key"], "codal-key-123456789")
        self.assertEqual(saved["brsapi_observer_api_key"], "observer-key-987654321")
        public = public_api_provider_settings(saved)
        self.assertTrue(public["brsapi_key_configured"])
        self.assertTrue(public["brsapi_observer_key_configured"])
        self.assertNotIn("brsapi_api_key", public)
        self.assertNotIn("brsapi_observer_api_key", public)
        self.assertNotIn("observer-key-987654321", str(public))

        preserved = save_api_provider_settings(
            self.path,
            codal_order=list(CODAL_PROVIDER_IDS),
            codal_enabled=["brsapi_codal", "codal_search"],
            brsapi_api_key="",
            brsapi_observer_api_key="",
        )
        self.assertEqual(preserved["brsapi_api_key"], "codal-key-123456789")
        self.assertEqual(preserved["brsapi_observer_api_key"], "observer-key-987654321")

        cleared = save_api_provider_settings(
            self.path,
            codal_order=list(CODAL_PROVIDER_IDS),
            codal_enabled=["brsapi_codal", "codal_search"],
            clear_brsapi_observer_api_key=True,
        )
        self.assertEqual(cleared["brsapi_api_key"], "codal-key-123456789")
        self.assertEqual(cleared["brsapi_observer_api_key"], "")

    def test_observer_api_fetch_uses_its_own_endpoint_and_redacts_key(self):
        payload = [{
            "id": 288658,
            "date": "1405-10-08",
            "time": "11:33:26",
            "title": "توقف نماد (فولاد)",
            "message": "متن اطلاعیه",
        }]

        class Response:
            status_code = 200
            def json(self):
                return payload

        class Session:
            def __init__(self):
                self.calls = []
            def get(self, url, **kwargs):
                self.calls.append((url, kwargs))
                return Response()

        session = Session()
        messages = fetch_brsapi_observer_messages(
            "observer-key-secret",
            session=session,
            gate_path=self.path.with_name("observer-gate.lock"),
        )
        self.assertEqual(messages, payload)
        self.assertEqual(session.calls[0][0], BRsAPI_OBSERVER_URL)
        self.assertEqual(
            session.calls[0][1]["params"], {"key": "observer-key-secret"}
        )
        self.assertEqual(session.calls[0][1]["timeout"], (5, 25))

    def test_brsapi_pages_per_cycle_defaults_to_ten_and_can_be_increased(self):
        defaults = read_api_provider_settings(self.path)
        self.assertEqual(defaults["brsapi_pages_per_cycle"], 10)

        saved = save_api_provider_settings(
            self.path,
            codal_order=list(CODAL_PROVIDER_IDS),
            codal_enabled=["brsapi_codal"],
            brsapi_api_key="test-key_123456789",
            brsapi_pages_per_cycle=25,
        )
        self.assertEqual(saved["brsapi_pages_per_cycle"], 25)
        self.assertEqual(
            public_api_provider_settings(saved)["brsapi_pages_per_cycle"], 25
        )
        self.assertEqual(
            read_api_provider_settings(self.path)["brsapi_pages_per_cycle"], 25
        )

    def test_brsapi_pages_per_cycle_must_be_between_two_and_one_hundred(self):
        for value in (0, 1, 101):
            with self.subTest(value=value):
                with self.assertRaises(ApiProviderConfigurationError):
                    save_api_provider_settings(
                        self.path,
                        codal_order=list(CODAL_PROVIDER_IDS),
                        codal_enabled=["codal_search"],
                        brsapi_pages_per_cycle=value,
                    )

    def test_api_key_is_saved_with_owner_only_permissions_and_never_exposed(self):
        values = save_api_provider_settings(
            self.path,
            codal_order=list(CODAL_PROVIDER_IDS),
            codal_enabled=["brsapi_codal", "codal_search"],
            brsapi_api_key="test-key_123456789",
        )
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        self.assertEqual(values["brsapi_api_key"], "test-key_123456789")
        public = public_api_provider_settings(values)
        self.assertTrue(public["brsapi_key_configured"])
        self.assertNotIn("brsapi_api_key", public)
        self.assertNotIn("test-key_123456789", str(public))

    def test_empty_password_preserves_existing_key_and_explicit_clear_removes_it(self):
        save_api_provider_settings(
            self.path,
            codal_order=list(CODAL_PROVIDER_IDS),
            codal_enabled=["brsapi_codal", "codal_search"],
            brsapi_api_key="test-key_123456789",
        )
        preserved = save_api_provider_settings(
            self.path,
            codal_order=list(reversed(CODAL_PROVIDER_IDS)),
            codal_enabled=["brsapi_codal", "codal_search"],
            brsapi_api_key="",
        )
        self.assertEqual(preserved["brsapi_api_key"], "test-key_123456789")
        cleared = save_api_provider_settings(
            self.path,
            codal_order=list(reversed(CODAL_PROVIDER_IDS)),
            codal_enabled=["codal_search"],
            clear_brsapi_api_key=True,
        )
        self.assertEqual(cleared["brsapi_api_key"], "")

    def test_brsapi_cannot_be_enabled_without_a_key(self):
        with self.assertRaises(ApiProviderConfigurationError):
            save_api_provider_settings(
                self.path,
                codal_order=list(CODAL_PROVIDER_IDS),
                codal_enabled=["brsapi_codal", "codal_search"],
            )

    def test_duplicate_or_unknown_providers_are_rejected(self):
        with self.assertRaises(ApiProviderConfigurationError):
            save_api_provider_settings(
                self.path,
                codal_order=["brsapi_codal", "brsapi_codal", "tsetmc_prepared_symbol", "tsetmc_prepared_global"],
                codal_enabled=["codal_search"],
            )

    def test_key_format_rejects_spaces_and_control_characters(self):
        with self.assertRaises(ApiProviderConfigurationError):
            save_api_provider_settings(
                self.path,
                codal_order=list(CODAL_PROVIDER_IDS),
                codal_enabled=["brsapi_codal"],
                brsapi_api_key="bad key with spaces",
            )


class FakeBrsApiResponse:
    def __init__(self, payload, status_code=200):
        self.payload = payload
        self.status_code = status_code
        self.content = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    def json(self):
        return self.payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class FakeBrsApiSession:
    def __init__(self, pages):
        self.pages = pages
        self.calls = []
        self.call_times = []

    def get(self, url, **kwargs):
        self.call_times.append(time.monotonic())
        self.calls.append((url, kwargs))
        self.assert_secret_not_logged = True
        if url != BRsAPI_CODAL_URL:
            raise AssertionError("Unexpected provider endpoint: " + url)
        params = kwargs.get("params", {})
        page = int(params["page"])
        return FakeBrsApiResponse(self.pages[page])


def _api_record(tracing_no, symbol, title, dt):
    jalali = jdatetime.datetime.fromgregorian(datetime=dt.astimezone(TEHRAN_TZ))
    return {
        "tracing_no": str(tracing_no),
        "l18": symbol,
        "l30": "شرکت آزمایشی",
        "title": title,
        "date_publish": jalali.strftime("%Y-%m-%d"),
        "time_publish": jalali.strftime("%H:%M:%S"),
        "link": "https://www.codal.ir/ReportList.aspx?search&TracingNo=" + str(tracing_no),
    }


def _api_payload(data, *, page=1, count_pages=1, used=1):
    return {
        "code_http": 200,
        "successful": True,
        "status": "success" if data else "no_data",
        "message_error": "",
        "count_announcement": len(data),
        "count_page": count_pages,
        "page": page,
        "data": data,
        "account": {
            "usage_today": used,
            "usage_today_limit": 1000,
            "usage_5min": used,
            "usage_5min_limit": 300,
        },
    }


class BrsApiCodalCollectorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="iranstock-brsapi-test-")
        self.root = Path(self.temp.name)
        self.db = UserBotDatabase(self.root / "user-bot.sqlite3")
        self.db.initialize()
        self.api_config = self.root / "api-providers.json"
        save_api_provider_settings(
            self.api_config,
            codal_order=list(CODAL_PROVIDER_IDS),
            codal_enabled=["brsapi_codal"],
            brsapi_api_key="local-test-key-123456",
        )
        self.db.upsert_user(user_id=151515, chat_id=151515)
        self.db.add_symbol(user_id=151515, ins_code="ins-151515", symbol="فولاد")

    def tearDown(self):
        self.temp.cleanup()

    def test_baseline_suppresses_existing_feed_then_new_tracing_no_is_queued_once(self):
        old_time = datetime.now(TEHRAN_TZ) - timedelta(seconds=20)
        new_time = datetime.now(TEHRAN_TZ) + timedelta(seconds=60)
        old_record = _api_record("10001", "فولاد", "اطلاعیه قدیمی", old_time)
        new_record = _api_record("10002", "فولاد", "اطلاعیه جدید", new_time)
        session = FakeBrsApiSession({
            1: _api_payload([old_record]),
        })
        collector = UserMarketCollector(
            self.db,
            session=session,
            api_providers_config_path=str(self.api_config),
            api_providers_gate_path=str(self.root / "brsapi-request.lock"),
            tsetmc_pause_seconds=0,
            codal_pause_seconds=1,
        )

        first = collector.poll_brsapi_codal()
        self.assertEqual(first["new_reports"], 0)
        self.assertEqual(self.db.get_pending_deliveries(), [])
        self.assertEqual(self.db.get_state("brsapi_codal_seen_ids"), ["10001"])

        session.pages[1] = _api_payload([new_record, old_record], used=2)
        second = collector.poll_brsapi_codal()
        self.assertEqual(second["new_reports"], 1)
        self.assertEqual(second["deliveries_queued"], 1)
        pending = self.db.get_pending_deliveries(limit=10)
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["title"], "اطلاعیه جدید")
        self.assertEqual(pending[0]["source"], "codal")
        self.assertEqual(pending[0]["url"], new_record["link"])

        repeated = collector.poll_brsapi_codal()
        self.assertEqual(repeated["new_reports"], 0)
        self.assertEqual(repeated["deliveries_queued"], 0)
        self.assertEqual(len(self.db.get_pending_deliveries(limit=10)), 1)

    def test_head_scan_continues_after_known_ids_on_the_first_page(self):
        old_time = datetime.now(TEHRAN_TZ) - timedelta(seconds=90)
        known_records = [
            _api_record(f"old-{index}", "فولاد", f"اطلاعیه قبلی {index}", old_time)
            for index in range(20)
        ]
        new_record = _api_record(
            "30001",
            "فولاد",
            "اطلاعیه تازه در صفحه دوم",
            datetime.now(TEHRAN_TZ) + timedelta(seconds=90),
        )
        self.db.set_state("brsapi_codal_baseline_epoch", time.time() - 300)
        self.db.set_state(
            "brsapi_codal_seen_ids",
            [item["tracing_no"] for item in known_records],
        )
        session = FakeBrsApiSession({
            1: _api_payload(known_records, page=1, count_pages=2),
            2: _api_payload([new_record], page=2, count_pages=2, used=2),
        })
        collector = UserMarketCollector(
            self.db,
            session=session,
            api_providers_config_path=str(self.api_config),
            api_providers_gate_path=str(self.root / "brsapi-request.lock"),
            tsetmc_pause_seconds=0,
            codal_pause_seconds=1,
        )

        result = collector.poll_brsapi_codal()

        self.assertEqual(result["pages_read"], 2)
        self.assertEqual(result["new_reports"], 1)
        self.assertEqual(result["deliveries_queued"], 1)
        self.assertEqual(
            self.db.get_pending_deliveries(limit=10)[0]["title"],
            "اطلاعیه تازه در صفحه دوم",
        )

    def test_known_fifth_head_page_does_not_consume_extra_catchup_quota(self):
        old_time = datetime.now(TEHRAN_TZ) - timedelta(seconds=90)
        known_records = [
            _api_record(f"known-{index}", "فولاد", f"اطلاعیه دیده‌شده {index}", old_time)
            for index in range(100)
        ]
        self.db.set_state("brsapi_codal_baseline_epoch", time.time() - 300)
        self.db.set_state(
            "brsapi_codal_seen_ids",
            [item["tracing_no"] for item in known_records],
        )
        pages = {}
        for page_number in range(1, 6):
            start = (page_number - 1) * 20
            pages[page_number] = _api_payload(
                known_records[start:start + 20],
                page=page_number,
                count_pages=8,
                used=page_number,
            )
        # These later pages exist, but must not be fetched after the fifth
        # head page has reached the already-seen boundary.
        for page_number in range(6, 9):
            pages[page_number] = _api_payload(
                [], page=page_number, count_pages=8, used=page_number
            )
        session = FakeBrsApiSession(pages)
        collector = UserMarketCollector(
            self.db,
            session=session,
            api_providers_config_path=str(self.api_config),
            api_providers_gate_path=str(self.root / "brsapi-request.lock"),
            tsetmc_pause_seconds=0,
            codal_pause_seconds=1,
        )

        result = collector.poll_brsapi_codal()

        self.assertEqual(result["pages_read"], 5)
        self.assertFalse(result["backfill_pending"])
        self.assertEqual(
            [int(call[1]["params"]["page"]) for call in session.calls],
            [1, 2, 3, 4, 5],
        )

    def test_genuinely_new_fifth_head_page_triggers_bounded_catchup(self):
        publish_time = datetime.now(TEHRAN_TZ) + timedelta(seconds=90)
        records = [
            _api_record(f"burst-{index}", "فولاد", f"اطلاعیه تازه {index}", publish_time)
            for index in range(150)
        ]
        self.db.set_state("brsapi_codal_baseline_epoch", time.time() - 300)
        pages = {}
        for page_number in range(1, 9):
            start = (page_number - 1) * 20
            pages[page_number] = _api_payload(
                records[start:start + 20],
                page=page_number,
                count_pages=8,
                used=page_number,
            )
        session = FakeBrsApiSession(pages)
        collector = UserMarketCollector(
            self.db,
            session=session,
            api_providers_config_path=str(self.api_config),
            api_providers_gate_path=str(self.root / "brsapi-request.lock"),
            tsetmc_pause_seconds=0,
            codal_pause_seconds=1,
        )

        result = collector.poll_brsapi_codal()

        self.assertEqual(result["pages_read"], 8)
        self.assertEqual(result["new_reports"], 150)
        self.assertEqual(result["deliveries_queued"], 150)
        self.assertFalse(result["backfill_pending"])
        self.assertEqual(
            [int(call[1]["params"]["page"]) for call in session.calls],
            list(range(1, 9)),
        )

    def test_request_parameters_use_jalali_publish_filter_and_hide_secret_from_url(self):
        future_record = _api_record(
            "20001", "فولاد", "اطلاعیه آزمایش", datetime.now(TEHRAN_TZ) + timedelta(seconds=60)
        )
        session = FakeBrsApiSession({1: _api_payload([future_record])})
        collector = UserMarketCollector(
            self.db,
            session=session,
            api_providers_config_path=str(self.api_config),
            api_providers_gate_path=str(self.root / "brsapi-request.lock"),
            tsetmc_pause_seconds=0,
            codal_pause_seconds=1,
        )
        collector.poll_brsapi_codal()
        url, kwargs = session.calls[0]
        self.assertEqual(url, BRsAPI_CODAL_URL)
        self.assertEqual(kwargs["params"]["key"], "local-test-key-123456")
        self.assertEqual(kwargs["params"]["date_field"], "date_publish")
        self.assertRegex(kwargs["params"]["date_start"], r"^\d{4}-\d{2}-\d{2}$")
        self.assertRegex(kwargs["params"]["date_end"], r"^\d{4}-\d{2}-\d{2}$")
        self.assertNotIn("local-test-key-123456", url)

    def test_saved_provider_priority_runs_brsapi_before_the_legacy_codal_endpoint(self):
        session = FakeBrsApiSession({1: _api_payload([])})
        collector = UserMarketCollector(
            self.db,
            session=session,
            api_providers_config_path=str(self.api_config),
            api_providers_gate_path=str(self.root / "brsapi-request.lock"),
            tsetmc_pause_seconds=0,
            codal_pause_seconds=1,
        )
        result = collector.poll_codal_with_fallback()
        self.assertEqual(
            [entry["provider"] for entry in result["provider_attempts"]],
            ["brsapi_codal"],
        )
        self.assertEqual(result["fallback_source"], "brsapi_codal")
        self.assertEqual(len(session.calls), 1)

    def test_reordered_providers_only_retry_symbols_left_pending(self):
        db = UserBotDatabase(self.root / "ordered-user-bot.sqlite3")
        db.initialize()
        db.upsert_user(user_id=18181, chat_id=18181)
        db.add_symbol(user_id=18181, ins_code="ins-A", symbol="A")
        db.upsert_user(user_id=18182, chat_id=18182)
        db.add_symbol(user_id=18182, ins_code="ins-B", symbol="B")

        save_api_provider_settings(
            self.api_config,
            codal_order=[
                "tsetmc_prepared_symbol",
                "codal_search",
                "tsetmc_prepared_global",
                "brsapi_codal",
            ],
            codal_enabled=[
                "tsetmc_prepared_symbol",
                "codal_search",
                "tsetmc_prepared_global",
            ],
        )

        class OrderedFallbackSession:
            def __init__(self):
                self.prepared_ins_codes = []
                self.codal_symbols = []

            def get(self, url, **kwargs):
                if "GetPreparedDataByInsCode/" in url:
                    ins_code = url.rstrip("/").split("/")[-1]
                    self.prepared_ins_codes.append(ins_code)
                    if ins_code == "ins-B":
                        return FakeBrsApiResponse({}, status_code=503)
                    return FakeBrsApiResponse({"preparedData": []})
                if "search.codal.ir" in url:
                    symbol = kwargs["params"]["Symbol"]
                    self.codal_symbols.append(symbol)
                    return FakeBrsApiResponse({"Letters": [], "Total": "0"})
                raise AssertionError("Unexpected fallback URL: " + url)

        session = OrderedFallbackSession()
        collector = UserMarketCollector(
            db,
            session=session,
            api_providers_config_path=str(self.api_config),
            api_providers_gate_path=str(self.root / "ordered-brsapi-request.lock"),
            tsetmc_pause_seconds=0,
            codal_pause_seconds=1,
        )
        result = collector.poll_codal_with_fallback()

        self.assertEqual(session.prepared_ins_codes, ["ins-A", "ins-B"])
        self.assertEqual(session.codal_symbols, ["B"])
        self.assertEqual(
            [item["provider"] for item in result["provider_attempts"]],
            ["tsetmc_prepared_symbol", "codal_search"],
        )
        self.assertEqual(result["failed_symbols"], ["B"])
        self.assertEqual(result["unresolved_symbols"], [])
        self.assertEqual(result["fallback_source"], "codal_search")
        self.assertEqual(result["fallback_errors"], 0)

    def test_configured_page_budget_allows_more_than_ten_pages_per_cycle(self):
        save_api_provider_settings(
            self.api_config,
            codal_order=list(CODAL_PROVIDER_IDS),
            codal_enabled=["brsapi_codal"],
            brsapi_api_key="local-test-key-123456",
            brsapi_pages_per_cycle=12,
        )
        future = jdatetime.date.today() + timedelta(days=1)
        records = [
            _api_record(
                f"budget-{index}",
                "فولاد",
                f"اطلاعیه {index}",
                datetime.combine(future.togregorian(), datetime.min.time()).replace(
                    hour=12, tzinfo=TEHRAN_TZ
                ),
            )
            for index in range(260)
        ]
        pages = {}
        for page_number in range(1, 14):
            start = (page_number - 1) * 20
            pages[page_number] = _api_payload(
                records[start:start + 20],
                page=page_number,
                count_pages=13,
                used=page_number,
            )
        self.db.set_state("brsapi_codal_baseline_epoch", time.time() - 300)
        session = FakeBrsApiSession(pages)
        collector = UserMarketCollector(
            self.db,
            session=session,
            api_providers_config_path=str(self.api_config),
            api_providers_gate_path=str(self.root / "brsapi-request.lock"),
            tsetmc_pause_seconds=0,
            codal_pause_seconds=1,
        )

        result = collector.poll_brsapi_codal()

        self.assertEqual(result["page_budget"], 12)
        self.assertEqual(result["pages_read"], 12)
        self.assertEqual(
            [int(call[1]["params"]["page"]) for call in session.calls],
            list(range(1, 13)),
        )
        self.assertTrue(result["pagination_truncated"])

    def test_provider_requests_are_separated_by_at_least_360_milliseconds(self):
        session = FakeBrsApiSession({
            1: _api_payload([], page=1, count_pages=2),
            2: _api_payload([], page=2, count_pages=2, used=2),
        })
        collector = UserMarketCollector(
            self.db,
            session=session,
            api_providers_config_path=str(self.api_config),
            api_providers_gate_path=str(self.root / "brsapi-request.lock"),
            tsetmc_pause_seconds=0,
            codal_pause_seconds=1,
        )
        collector._brsapi_get_page(
            api_key="local-test-key-123456",
            page=1,
            date_start="1405-09-28",
            date_end="1405-10-01",
        )
        # A second collector instance shares the same on-disk request gate.
        second_collector = UserMarketCollector(
            self.db,
            session=session,
            api_providers_config_path=str(self.api_config),
            api_providers_gate_path=str(self.root / "brsapi-request.lock"),
            tsetmc_pause_seconds=0,
            codal_pause_seconds=1,
        )
        second_collector._brsapi_get_page(
            api_key="local-test-key-123456",
            page=2,
            date_start="1405-09-28",
            date_end="1405-10-01",
        )
        self.assertGreaterEqual(
            session.call_times[1] - session.call_times[0],
            0.35,
        )


if __name__ == "__main__":
    unittest.main()
