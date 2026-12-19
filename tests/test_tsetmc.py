import unittest
from unittest.mock import patch

from user_bot.tsetmc import (
    IDENTITY_CACHE_TTL_SECONDS,
    SEARCH_CONNECT_TIMEOUT_SECONDS,
    SEARCH_READ_TIMEOUT_SECONDS,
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
    def __init__(self, rows=None, identities=None, identity_errors=None):
        self.rows = rows if rows is not None else [{
            "insCode": "123456789",
            "lVal18AFC": "فولاد",
            "lVal30": "فولاد مبارکه",
            "flowTitle": "بورس",
        }]
        self.identities = identities or {}
        self.identity_errors = set(identity_errors or [])
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if "/Instrument/GetInstrumentSearch/" in url:
            return FakeResponse({"instrumentSearch": self.rows})
        if "/Instrument/GetInstrumentIdentity/" in url:
            ins_code = url.rsplit("/", 1)[-1]
            if ins_code in self.identity_errors:
                raise RuntimeError("temporary identity lookup failure")
            return FakeResponse({
                "instrumentIdentity": {"cComVal": self.identities.get(ins_code, "1")}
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
        identity_calls = [
            call for call in session.calls
            if "/Instrument/GetInstrumentIdentity/" in call[0]
        ]
        self.assertEqual(len(identity_calls), 1)
        self.assertEqual(identity_calls[0][1]["timeout"], (2, 3))

    def test_search_filters_only_the_tsetmc_old_deleted_category(self):
        rows = [
            {
                "insCode": "old-code",
                "lVal18AFC": "نمادقدیمی",
                "lVal30": "نماد قدیمی حذف شده",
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
            identities={"old-code": "4", "active-code": "1"},
        )

        results = search_symbols("نماد", session=session)

        self.assertEqual([item["ins_code"] for item in results], ["active-code"])

    def test_identity_lookup_failure_keeps_candidate_visible(self):
        rows = [{
            "insCode": "possibly-old",
            "lVal18AFC": "نماد",
            "lVal30": "نام نماد",
            "flowTitle": "بورس",
        }]
        session = FakeSession(rows=rows, identity_errors={"possibly-old"})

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
            identities={"old-code": "4"},
        )
        # First search discovers and caches the authoritative old/deleted state.
        self.assertEqual(search_symbols("نماد", session=session), [])
        calls_after_first_search = len(session.calls)

        # A second search with the same query still performs search itself but
        # does not need another identity request for the same insCode.
        search_symbols("نماد دیگر", session=session)
        identity_calls = [
            call for call in session.calls
            if "/Instrument/GetInstrumentIdentity/" in call[0]
        ]
        self.assertEqual(len(identity_calls), 1)
        self.assertGreaterEqual(IDENTITY_CACHE_TTL_SECONDS, 1)
        self.assertLessEqual(calls_after_first_search, len(session.calls))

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
            if "/Instrument/GetInstrumentIdentity/" in url:
                return FakeResponse({"instrumentIdentity": {"cComVal": "1"}})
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
