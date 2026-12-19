import unittest
from unittest.mock import patch

from user_bot.tsetmc import (
    SEARCH_CONNECT_TIMEOUT_SECONDS,
    SEARCH_READ_TIMEOUT_SECONDS,
    _SEARCH_CACHE,
    search_symbols,
)


class FakeResponse:
    def __init__(self, rows=None):
        self.payload = {
            "instrumentSearch": rows if rows is not None else [{
                "insCode": "123456789",
                "lVal18AFC": "فولاد",
                "lVal30": "فولاد مبارکه",
                "flowTitle": "بورس",
            }]
        }

    def raise_for_status(self):
        return None

    def json(self):
        return self.payload


class FakeSession:
    def __init__(self):
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return FakeResponse()


class TsetmcSearchTests(unittest.TestCase):
    def test_search_uses_bounded_connect_and_read_timeouts(self):
        session = FakeSession()

        results = search_symbols("فولاد", session=session)

        self.assertEqual(len(results), 1)
        self.assertEqual(
            session.calls[0][1]["timeout"],
            (SEARCH_CONNECT_TIMEOUT_SECONDS, SEARCH_READ_TIMEOUT_SECONDS),
        )
        self.assertEqual(session.calls[0][1]["timeout"], (4, 7))

    def test_default_network_search_caches_results_briefly(self):
        query = "نماد آزمایشی کش"
        key = (query.casefold(), 10)
        _SEARCH_CACHE.pop(key, None)
        with patch("user_bot.tsetmc.requests.get", return_value=FakeResponse()) as get:
            first = search_symbols(query)
            second = search_symbols(query)

        self.assertEqual(get.call_count, 1)
        self.assertEqual(first, second)
        self.assertIsNot(first, second)
        self.assertEqual(first[0]["symbol"], "فولاد")


if __name__ == "__main__":
    unittest.main()
