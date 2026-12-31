import tempfile
import unittest
from pathlib import Path

import requests
from unittest.mock import patch

from user_bot.market_data import TSETMCStateRoutingAdapter
from user_bot.daily_report import (
    DailySymbolReportWorker,
    build_daily_symbol_report,
)
from user_bot.database import UserBotDatabase


PRICE = {
    "insCode": "46348559193224090",
    "dEven": 20261230,
    "priceYesterday": 6560.0,
    "pDrCotVal": 6480.0,
    "pClosing": 6520.0,
    "qTotTran5J": 1955329185.0,
    "qTotCap": 12751462777180.0,
}
CLIENTS = {
    "insCode": "46348559193224090",
    "recDate": 20261230,
    "buy_I_Volume": 1136475768.0,
    "buy_N_Volume": 818853417.0,
    "buy_I_Value": 7415093312770.0,
    "buy_N_Value": 5336369464410.0,
    "buy_N_Count": 59,
    "sell_I_Volume": 1475315905.0,
    "sell_N_Volume": 480013280.0,
    "sell_I_Value": 9636339361530.0,
    "sell_N_Value": 3115123415650.0,
    "sell_N_Count": 60,
    "buy_I_Count": 10312.0,
    "sell_I_Count": 6349.0,
}


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self.payload


class FakeMarketSession:
    def __init__(self):
        self.headers = {}
        self.calls = []
        self.closed = False

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if "ClosingPrice/GetClosingPriceDailyList/" in url:
            return FakeResponse({"closingPriceDaily": [dict(PRICE)]})
        if "ClientType/GetClientTypeHistory/" in url:
            return FakeResponse({"clientType": [dict(CLIENTS)]})
        raise AssertionError("Unexpected URL: " + url)

    def close(self):
        self.closed = True


class FakeTelegramAPI:
    def __init__(self):
        self.messages = []

    def send_message(self, chat_id, text, reply_markup=None):
        self.messages.append((chat_id, text, reply_markup))
        return {"message_id": len(self.messages)}


class DailySymbolReportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="iranstock-daily-report-")
        self.db = UserBotDatabase(Path(self.temp.name) / "user-bot.sqlite3")
        self.db.initialize()

    def tearDown(self):
        self.temp.cleanup()

    def test_report_contains_requested_trading_and_investor_metrics(self):
        session = FakeMarketSession()
        report = build_daily_symbol_report(
            session,
            None,
            ins_code="46348559193224090",
            symbol="فولاد",
            name="فولاد مبارکه اصفهان",
        )

        self.assertIn("نماد: فولاد", report)
        self.assertIn("شرکت: فولاد مبارکه اصفهان", report)
        self.assertIn("تاریخ معاملاتی: 1405/10/09", report)
        self.assertIn("خالص پول حقیقی", report)
        self.assertIn("-2,221.2 میلیارد ریال", report)
        self.assertIn("خالص پول حقوقی", report)
        self.assertIn("+2,221.2 میلیارد ریال", report)
        self.assertIn("سهم حقیقی از خرید: ⁦58.15%⁩", report)
        self.assertIn("سهم حقوقی از خرید: ⁦41.85%⁩", report)
        self.assertIn("سهم حقیقی از فروش: ⁦75.57%⁩", report)
        self.assertIn("میانگین حجم خرید حقیقی: ⁦110,209⁩", report)
        self.assertIn("میانگین حجم خرید حقوقی: ⁦13,878,871⁩", report)
        self.assertIn("قدرت خرید حقیقی بر اساس ارزش سرانه: ⁦0.47⁩", report)
        self.assertIn("آخرین معامله: ⁦6,480⁩ ریال", report)
        self.assertIn("درصد تغییر آخرین معامله: ⁦-1.22%⁩", report)
        self.assertIn("قیمت پایانی: ⁦6,520⁩ ریال", report)
        self.assertIn("درصد تغییر پایانی: ⁦-0.61%⁩", report)
        self.assertIn("حجم معاملات: ⁦1,955,329,185⁩ سهم", report)
        self.assertIn("ارزش معاملات: ⁦12,751.5 میلیارد ریال⁩", report)
        self.assertLess(len(report), 3900)
        self.assertEqual(len(session.calls), 2)
        for non_ascii_numeric in "۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩٬٫−٪":
            self.assertNotIn(non_ascii_numeric, report)

    def test_report_retries_all_four_routes_after_temporary_http_errors(self):
        routes = list(TSETMCStateRoutingAdapter.ROUTES)

        class FakeRouteAdapter:
            def __init__(self):
                self.forced = None
                self.last = None

            def routes_in_random_order(self):
                return list(routes)

            def set_route(self, route):
                self.forced = tuple(route)
                self.last = tuple(route)

            def clear_route(self):
                self.forced = None

            def last_route(self):
                return self.last

        route_adapter = FakeRouteAdapter()

        class RetryMarketSession(FakeMarketSession):
            def __init__(self):
                super().__init__()
                self.price_routes = []

            def get(self, url, **kwargs):
                self.calls.append((url, kwargs))
                if "ClosingPrice/GetClosingPriceDailyList/" in url:
                    self.price_routes.append(route_adapter.forced)
                    if len(self.price_routes) <= 3:
                        response = requests.Response()
                        response.status_code = 503
                        response.url = url
                        response.request = requests.Request("GET", url).prepare()
                        raise requests.HTTPError(
                            "temporary upstream failure", response=response
                        )
                    return FakeResponse({"closingPriceDaily": [dict(PRICE)]})
                if "ClientType/GetClientTypeHistory/" in url:
                    return FakeResponse({"clientType": [dict(CLIENTS)]})
                raise AssertionError("Unexpected URL: " + url)

        session = RetryMarketSession()
        report = build_daily_symbol_report(
            session,
            None,
            ins_code="46348559193224090",
            symbol="فولاد",
            route_adapter=route_adapter,
        )

        self.assertIn("گزارش ورود و خروج پول", report)
        self.assertEqual(session.price_routes, routes)
        self.assertEqual(len(session.calls), 5)
        self.assertIsNone(route_adapter.forced)

    def test_route_adapter_pins_ip_for_client_type_history_endpoint(self):
        host = "cdn.tsetmc.com"
        ip = "86.104.39.108"
        adapter = TSETMCStateRoutingAdapter()
        adapter.set_route(("IP-" + ip, ip))
        prepared = requests.Request(
            "GET",
            "https://cdn.tsetmc.com/api/ClientType/GetClientTypeHistory/123",
        ).prepare()
        sentinel = object()

        try:
            with patch.object(
                adapter.poolmanager,
                "connection_from_host",
                return_value=sentinel,
            ) as connection_from_host:
                connection = adapter.get_connection_with_tls_context(
                    prepared, verify=True, proxies=None, cert=None
                )

            self.assertIs(connection, sentinel)
            kwargs = connection_from_host.call_args.kwargs
            self.assertEqual(kwargs["host"], ip)
            self.assertEqual(kwargs["pool_kwargs"]["server_hostname"], host)
            self.assertEqual(kwargs["pool_kwargs"]["assert_hostname"], host)
            self.assertEqual(prepared.headers["Host"], host)
        finally:
            adapter.close()

    def test_route_adapter_prefers_last_successful_route_then_forgets_on_failure(self):
        adapter = TSETMCStateRoutingAdapter()
        routes = list(adapter.ROUTES)
        preferred = routes[2]

        adapter.set_route(preferred)
        adapter.mark_route_success()

        with patch.object(
            adapter, "routes_in_random_order",
            return_value=[routes[0], routes[1], routes[3], preferred],
        ):
            self.assertEqual(adapter.routes_with_preferred()[0], preferred)

        adapter.mark_route_failure()
        with patch.object(
            adapter, "routes_in_random_order",
            return_value=[routes[0], routes[1], routes[3], preferred],
        ):
            self.assertNotEqual(adapter.routes_with_preferred()[0], preferred)

        adapter.close()

    def test_worker_mounts_four_route_adapter_on_its_own_http_session(self):
        session = requests.Session()
        worker = DailySymbolReportWorker(
            self.db, FakeTelegramAPI(), session=session
        )
        try:
            self.assertIsInstance(worker.route_adapter, TSETMCStateRoutingAdapter)
            self.assertIs(
                session.get_adapter("https://cdn.tsetmc.com/api/"),
                worker.route_adapter,
            )
            self.assertEqual(len(worker.route_adapter.ROUTES), 4)
            self.assertEqual(
                sum(1 for _name, ip in worker.route_adapter.ROUTES if ip is None),
                1,
            )
        finally:
            session.close()

    def test_report_handles_missing_per_investor_count_without_division_by_zero(self):
        clients = dict(CLIENTS)
        clients["buy_I_Count"] = 0
        session = FakeMarketSession()
        session.get = lambda url, **kwargs: (
            FakeResponse({"closingPriceDaily": [dict(PRICE)]})
            if "ClosingPrice/" in url
            else FakeResponse({"clientType": [clients]})
        )

        report = build_daily_symbol_report(
            session, None, ins_code="46348559193224090",
            symbol="فولاد", name="فولاد مبارکه",
        )
        self.assertIn("میانگین حجم خرید حقیقی: ناموجود", report)
        self.assertIn("قدرت خرید حقیقی بر اساس ارزش سرانه: ناموجود", report)

    def test_worker_queue_deduplicates_same_users_symbol(self):
        self.db.upsert_user(user_id=10101, chat_id=10101)
        self.db.add_symbol(
            user_id=10101, ins_code="46348559193224090",
            symbol="فولاد", name="فولاد مبارکه",
        )
        worker = DailySymbolReportWorker(
            self.db, FakeTelegramAPI(), session=FakeMarketSession()
        )
        instrument = self.db.get_user_symbols(10101)[0]

        first = worker.enqueue(user_id=10101, chat_id=10101, instrument=instrument)
        second = worker.enqueue(user_id=10101, chat_id=10101, instrument=instrument)

        self.assertEqual(first, "queued")
        self.assertEqual(second, "duplicate")
        self.assertEqual(worker._queue.qsize(), 1)

    def test_worker_applies_ten_second_cooldown_per_user(self):
        worker = DailySymbolReportWorker(
            self.db,
            FakeTelegramAPI(),
            session=FakeMarketSession(),
            cooldown_seconds=10,
        )
        first_instrument = {
            "ins_code": "ins-first",
            "symbol": "خودرو",
            "name": "ایران خودرو",
        }
        next_instrument = {
            "ins_code": "ins-next",
            "symbol": "خساپا",
            "name": "سایپا",
        }

        first = worker.enqueue(
            user_id=10111, chat_id=10111, instrument=first_instrument
        )
        duplicate = worker.enqueue(
            user_id=10111, chat_id=10111, instrument=first_instrument
        )
        blocked = worker.enqueue(
            user_id=10111, chat_id=10111, instrument=next_instrument
        )
        remaining = worker.cooldown_remaining(10111)

        other_user = worker.enqueue(
            user_id=20211, chat_id=20211, instrument=next_instrument
        )
        worker._last_enqueued_at[10111] -= 10
        after_wait = worker.enqueue(
            user_id=10111, chat_id=10111, instrument=next_instrument
        )

        self.assertEqual(first, "queued")
        self.assertEqual(duplicate, "duplicate")
        self.assertEqual(blocked, "cooldown")
        self.assertGreater(remaining, 0)
        self.assertLessEqual(remaining, 10)
        self.assertEqual(other_user, "queued")
        self.assertEqual(after_wait, "queued")
        self.assertEqual(worker._queue.qsize(), 3)

    def test_worker_rechecks_user_symbol_subscription_before_fetch(self):
        self.db.upsert_user(user_id=10102, chat_id=10102)
        self.db.add_symbol(
            user_id=10102, ins_code="46348559193224090",
            symbol="فولاد", name="فولاد مبارکه",
        )
        session = FakeMarketSession()
        api = FakeTelegramAPI()
        worker = DailySymbolReportWorker(self.db, api, session=session)

        self.db.remove_symbol(user_id=10102, ins_code="46348559193224090")
        worker._process({
            "user_id": 10102,
            "chat_id": 10102,
            "ins_code": "46348559193224090",
            "symbol": "فولاد",
            "name": "فولاد مبارکه",
        })

        self.assertEqual(session.calls, [])
        self.assertEqual(api.messages, [])

    def test_worker_fetches_and_sends_report_in_its_own_processing_path(self):
        self.db.upsert_user(user_id=10103, chat_id=10103)
        self.db.add_symbol(
            user_id=10103, ins_code="46348559193224090",
            symbol="فولاد", name="فولاد مبارکه",
        )
        session = FakeMarketSession()
        api = FakeTelegramAPI()
        worker = DailySymbolReportWorker(self.db, api, session=session)

        worker._process({
            "user_id": 10103,
            "chat_id": 10103,
            "ins_code": "46348559193224090",
            "symbol": "فولاد",
            "name": "فولاد مبارکه",
        })

        self.assertEqual(len(session.calls), 2)
        self.assertEqual(len(api.messages), 1)
        self.assertIn("📊 گزارش ورود و خروج پول", api.messages[0][1])
        self.assertEqual(api.messages[0][0], 10103)


if __name__ == "__main__":
    unittest.main()
