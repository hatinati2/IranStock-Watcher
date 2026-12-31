import tempfile
import unittest
from pathlib import Path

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
