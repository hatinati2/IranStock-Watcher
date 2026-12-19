import unittest
from unittest.mock import patch

from user_bot.tsetmc import (
    IDENTITY_CACHE_TTL_SECONDS,
    SEARCH_CONNECT_TIMEOUT_SECONDS,
    SEARCH_READ_TIMEOUT_SECONDS,
    STATUS_CONNECT_TIMEOUT_SECONDS,
    STATUS_READ_TIMEOUT_SECONDS,
    _IDENTITY_CACHE,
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
    def __init__(
        self,
        rows=None,
        info_codes=None,
        identity_codes=None,
        empty_info=None,
        empty_identity=None,
        status_errors=None,
    ):
        self.rows = rows if rows is not None else [{
            "insCode": "123456789",
            "lVal18AFC": "فولاد",
            "lVal30": "فولاد مبارکه",
            "flowTitle": "بورس",
        }]
        self.info_codes = info_codes or {}
        self.identity_codes = identity_codes or {}
        self.empty_info = set(empty_info or [])
        self.empty_identity = set(empty_identity or [])
        self.status_errors = set(status_errors or [])
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if "/Instrument/GetInstrumentSearch/" in url:
            return FakeResponse({"instrumentSearch": self.rows})

        if "/Instrument/GetInstrumentInfo/" in url:
            ins_code = url.rsplit("/", 1)[-1]
            if ins_code in self.status_errors:
                raise RuntimeError("temporary info lookup failure")
            if ins_code in self.empty_info:
                return FakeResponse({"instrumentInfo": {}})
            return FakeResponse({
                "instrumentInfo": {"cComVal": self.info_codes.get(ins_code, "1")}
            })

        if "/Instrument/GetInstrumentIdentity/" in url:
            ins_code = url.rsplit("/", 1)[-1]
            if ins_code in self.status_errors:
                raise RuntimeError("temporary identity lookup failure")
            if ins_code in self.empty_identity:
                return FakeResponse({"instrumentIdentity": {} })
            return FakeResponse({
                "instrumentIdentity": {"cComVal": self.identity_codes.get(ins_code, "1")}
            })

        raise AssertionError(f"Unexpected TSETMC URL: {url}")


class TsetmcSearchTests(unittest.TestCase):
    def setUp(self):
        _SEARCH_CACHE.clear()
        _IDENTITY_CACHE.clear()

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
        info_calls = [
            call for call in session.calls
            if "/Instrument/GetInstrumentInfo/" in call[0]
        ]
        self.assertEqual(len(info_calls), 1)
        self.assertEqual(
            info_calls[0][1]["timeout"],
            (STATUS_CONNECT_TIMEOUT_SECONDS, STATUS_READ_TIMEOUT_SECONDS),
        )

    def test_search_filters_old_deleted_category_from_instrument_info(self):
        rows = [
            {
                "insCode": "old-code",
                "lVal18AFC": "نمادقدیمی",
                "lVal30": "نام نماد قدیمی",
                "flowTitle": "بورس",
            },
            {
                "insCode": "active-code",
                "lVal18AFC": "نمادفعال",
                "lVal30": "شرکت فعال",
                "flowTitle": "بورس",
            },
        ]
        session = FakeSession(
            rows=rows,
            info_codes={"old-code": "4", "active-code": "1"},
        )

        results = search_symbols("نماد", session=session)

        self.assertEqual([item["ins_code"] for item in results], ["active-code"])

    def test_search_row_company_code_is_used_without_extra_lookup(self):
        session = FakeSession(rows=[{
            "insCode": "old-code",
            "lVal18AFC": "نمادقدیمی",
            "lVal30": "نام نماد قدیمی",
            "flowTitle": "بورس",
            "cComVal": "4",
        }])

        self.assertEqual(search_symbols("نماد", session=session), [])
        self.assertEqual(len(session.calls), 1)

    def test_empty_instrument_info_falls_back_to_identity(self):
        session = FakeSession(
            rows=[{
                "insCode": "old-code",
                "lVal18AFC": "نمادقدیمی",
                "lVal30": "نام نماد قدیمی",
                "flowTitle": "بورس",
            }],
            empty_info={"old-code"},
            identity_codes={"old-code": "4"},
        )

        self.assertEqual(search_symbols("نماد", session=session), [])
        self.assertEqual(
            sum("/Instrument/GetInstrumentIdentity/" in url for url, _ in session.calls),
            1,
        )

    def test_empty_both_sources_keeps_candidate_visible(self):
        session = FakeSession(
            rows=[{
                "insCode": "possibly-old",
                "lVal18AFC": "نماد",
                "lVal30": "نام نماد",
                "flowTitle": "بورس",
            }],
            empty_info={"possibly-old"},
            empty_identity={"possibly-old"},
        )

        results = search_symbols("نماد", session=session)

        self.assertEqual([item["ins_code"] for item in results], ["possibly-old"])

    def test_status_errors_keep_candidate_visible(self):
        session = FakeSession(
            rows=[{
                "insCode": "possibly-old",
                "lVal18AFC": "نماد",
                "lVal30": "نام نماد",
                "flowTitle": "بورس",
            }],
            status_errors={"possibly-old"},
        )

        results = search_symbols("نماد", session=session)

        self.assertEqual([item["ins_code"] for item in results], ["possibly-old"])

    def test_cached_identity_state_is_reused(self):
        session = FakeSession(
            rows=[{
                "insCode": "old-code",
                "lVal18AFC": "نمادقدیمی",
                "lVal30": "نام نماد",
                "flowTitle": "بورس",
            }],
            info_codes={"old-code": "4"},
        )
        self.assertEqual(search_symbols("نماد", session=session), [])

        search_symbols("نماد دیگر", session=session)
        info_calls = [
            call for call in session.calls
            if "/Instrument/GetInstrumentInfo/" in call[0]
        ]
        self.assertEqual(len(info_calls), 1)
        self.assertGreaterEqual(IDENTITY_CACHE_TTL_SECONDS, 1)


    def test_known_old_deleted_tafares_codes_are_filtered_even_if_metadata_is_empty(self):
        rows = [
            {
                "insCode": "22276798221643766",
                "lVal18AFC": "تفارس",
                "lVal30": "تامين سرمايه خليج فارس",
                "flowTitle": "فرابورس - پایه",
            },
            {
                "insCode": "31400839654504249",
                "lVal18AFC": "تفارس",
                "lVal30": "تامين سرمايه خليج فارس",
                "flowTitle": "فرابورس",
            },
            {
                "insCode": "21239563571834085",
                "lVal18AFC": "تفارسح",
                "lVal30": "ح . تامين سرمايه خليج فارس",
                "flowTitle": "فرابورس",
            },
            {
                "insCode": "50022794283500020",
                "lVal18AFC": "تفارس-پذيره",
                "lVal30": "تامين سرمايه خليج فارس-پذيره",
                "flowTitle": "فرابورس",
            },
        ]
        session = FakeSession(
            rows=rows,
            empty_info={
                "22276798221643766",
                "31400839654504249",
                "21239563571834085",
                "50022794283500020",
            },
            empty_identity={
                "22276798221643766",
                "31400839654504249",
                "21239563571834085",
                "50022794283500020",
            },
        )

        results = search_symbols("تفارس", session=session)

        self.assertEqual(
            [item["ins_code"] for item in results],
            ["31400839654504249", "21239563571834085"],
        )

    def test_default_network_search_caches_filtered_results_briefly(self):
        query = "نماد آزمایشی کش"
        key = (query.casefold(), 10)
        _SEARCH_CACHE.pop(key, None)

        def fake_get(url, **kwargs):
            if "/Instrument/GetInstrumentSearch/" in url:
                return FakeResponse({"instrumentSearch": [{
                    "insCode": "cache-code",
                    "lVal18AFC": "نماد",
                    "lVal30": "نام نماد",
                    "flowTitle": "بورس",
                }]})
            if "/Instrument/GetInstrumentInfo/" in url:
                return FakeResponse({"instrumentInfo": {"cComVal": "1"}})
            raise AssertionError(f"Unexpected TSETMC URL: {url}")

        with patch("user_bot.tsetmc.requests.get", side_effect=fake_get) as get:
            first = search_symbols(query)
            second = search_symbols(query)

        self.assertEqual(get.call_count, 2)
        self.assertEqual(first, second)
        self.assertIsNot(first, second)
        self.assertEqual(first[0]["symbol"], "نماد")


if __name__ == "__main__":
    unittest.main()
