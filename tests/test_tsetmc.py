import unittest
from unittest.mock import patch

from user_bot.tsetmc import (
    SEARCH_CONNECT_TIMEOUT_SECONDS,
    SEARCH_READ_TIMEOUT_SECONDS,
    _SEARCH_CACHE,
    search_symbols,
)


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self.payload


class FakeSession:
    def __init__(self, rows=None):
        self.rows = rows if rows is not None else [{
            "insCode": "123456789",
            "lastDate": 20261219,
            "lVal18AFC": "فولاد",
            "lVal30": "فولاد مبارکه",
            "flowTitle": "بورس",
        }]
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if "/Instrument/GetInstrumentSearch/" in url:
            return FakeResponse({"instrumentSearch": self.rows})
        raise AssertionError(f"Unexpected TSETMC URL: {url}")


class TsetmcSearchTests(unittest.TestCase):
    def setUp(self):
        _SEARCH_CACHE.clear()

    def test_search_uses_bounded_connect_and_read_timeouts(self):
        session = FakeSession()

        results = search_symbols("فولاد", session=session)

        self.assertEqual(len(results), 1)
        self.assertIn("/Instrument/GetInstrumentSearch/", session.calls[0][0])
        self.assertEqual(
            session.calls[0][1]["timeout"],
            (SEARCH_CONNECT_TIMEOUT_SECONDS, SEARCH_READ_TIMEOUT_SECONDS),
        )
        self.assertEqual(session.calls[0][1]["timeout"], (3, 5))
        self.assertEqual(len(session.calls), 1)

    def test_search_filters_deleted_rows_using_last_date_not_market_code(self):
        session = FakeSession(rows=[
            {
                "insCode": "22276798221643766",
                "lastDate": 0,
                "lVal18AFC": "تفارس",
                "lVal30": "تامين سرمايه خليج فارس",
                "flowTitle": "بازار پایه فرابورس",
                "cComVal": "7",
            },
            {
                "insCode": "50022794283500020",
                "lastDate": "0",
                "lVal18AFC": "تفارس-پذيره",
                "lVal30": "تامين سرمايه خليج فارس-پذيره",
                "flowTitle": "بازار فرابورس",
                "cComVal": "5",
            },
            {
                "insCode": "31400839654504249",
                "lastDate": 20261219,
                "lVal18AFC": "تفارس",
                "lVal30": "تامين سرمايه خليج فارس",
                "flowTitle": "بازار فرابورس",
                "cComVal": "3",
            },
        ])

        results = search_symbols("تفارس", session=session)

        self.assertEqual(
            [item["ins_code"] for item in results],
            ["31400839654504249"],
        )
        self.assertEqual(results[0]["symbol"], "تفارس")

    def test_market_classification_code_does_not_override_last_date(self):
        session = FakeSession(rows=[
            {
                "insCode": "valid-code",
                "lastDate": 20261219,
                "lVal18AFC": "نماد",
                "lVal30": "نام نماد",
                "flowTitle": "بورس",
                "cComVal": "4",
            },
        ])

        results = search_symbols("نماد", session=session)

        self.assertEqual([item["ins_code"] for item in results], ["valid-code"])

    def test_null_or_empty_last_date_is_deleted_when_field_is_present(self):
        session = FakeSession(rows=[
            {
                "insCode": "null-date",
                "lastDate": None,
                "lVal18AFC": "نمادقدیمی۱",
                "lVal30": "نماد قدیمی اول",
            },
            {
                "insCode": "empty-date",
                "lastDate": "",
                "lVal18AFC": "نمادقدیمی۲",
                "lVal30": "نماد قدیمی دوم",
            },
        ])

        self.assertEqual(search_symbols("نماد", session=session), [])

    def test_missing_or_unparseable_last_date_fails_open(self):
        session = FakeSession(rows=[
            {
                "insCode": "missing-date",
                "lVal18AFC": "نماداول",
                "lVal30": "نام نماد اول",
                "flowTitle": "بورس",
            },
            {
                "insCode": "invalid-date",
                "lastDate": "unknown",
                "lVal18AFC": "نماددوم",
                "lVal30": "نام نماد دوم",
                "flowTitle": "بورس",
            },
        ])

        results = search_symbols("نماد", session=session)

        self.assertEqual(
            [item["ins_code"] for item in results],
            ["missing-date", "invalid-date"],
        )

    def test_filters_old_rows_before_applying_result_limit(self):
        session = FakeSession(rows=[
            {
                "insCode": "old-code",
                "lastDate": 0,
                "lVal18AFC": "نمادقدیمی",
                "lVal30": "نماد قدیمی",
            },
            {
                "insCode": "active-one",
                "lastDate": 20261219,
                "lVal18AFC": "نمادفعال۱",
                "lVal30": "نماد فعال اول",
            },
            {
                "insCode": "active-two",
                "lastDate": 20261219,
                "lVal18AFC": "نمادفعال۲",
                "lVal30": "نماد فعال دوم",
            },
        ])

        results = search_symbols("نماد", session=session, limit=2)

        self.assertEqual(
            [item["ins_code"] for item in results],
            ["active-one", "active-two"],
        )

    def test_default_network_search_caches_filtered_results_briefly(self):
        query = "نماد آزمایشی کش"
        key = (query.casefold(), 10)
        _SEARCH_CACHE.pop(key, None)

        def fake_get(url, **kwargs):
            if "/Instrument/GetInstrumentSearch/" in url:
                return FakeResponse({"instrumentSearch": [
                    {
                        "insCode": "old-code",
                        "lastDate": 0,
                        "lVal18AFC": "نمادقدیمی",
                        "lVal30": "نماد قدیمی",
                    },
                    {
                        "insCode": "cache-code",
                        "lastDate": 20261219,
                        "lVal18AFC": "نماد",
                        "lVal30": "نام نماد",
                        "flowTitle": "بورس",
                    },
                ]})
            raise AssertionError(f"Unexpected TSETMC URL: {url}")

        with patch("user_bot.tsetmc.requests.get", side_effect=fake_get) as get:
            first = search_symbols(query)
            second = search_symbols(query)

        self.assertEqual(get.call_count, 1)
        self.assertEqual(first, second)
        self.assertIsNot(first, second)
        self.assertEqual([item["ins_code"] for item in first], ["cache-code"])
        self.assertEqual(first[0]["symbol"], "نماد")


if __name__ == "__main__":
    unittest.main()
