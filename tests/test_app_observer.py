import unittest
from unittest.mock import patch

import jdatetime

# Reuse the web-test module's fully configured isolated Flask app. Importing
# app directly here would initialize it before test_web sets its admin/session
# environment, causing unrelated login tests to fail during discovery.
from test_web import watcher as panel_app


class PanelBrsApiObserverTests(unittest.TestCase):
    def test_failed_message_store_does_not_advance_symbol_cursor(self):
        today = jdatetime.date.today()
        start_text = today.strftime("%Y/%m/%d")
        notice = {
            "id": 288658,
            "date": today.strftime("%Y-%m-%d"),
            "time": "11:33:26",
            "title": "توقف نماد معاملاتی (فولاد)",
            "message": "توضیحات پیام ناظر",
        }
        watchlist = [{"ins_code": "ins-panel-brs", "symbol": "فولاد"}]
        settings = {
            "start_date": start_text,
            "include_keywords": "",
            "exclude_keywords": "",
            "send_history": "1",
        }
        seen_key = "tsetmc_seen_ins-panel-brs"
        history_key = "tsetmc_history_done_ins-panel-brs_" + today.togregorian().isoformat()

        with patch.object(
            panel_app, "fetch_brsapi_observer_messages", return_value=[notice]
        ), patch.object(
            panel_app, "store_tsetmc", side_effect=RuntimeError("simulated storage error")
        ):
            with self.assertRaisesRegex(RuntimeError, "simulated storage error"):
                panel_app.poll_brsapi_observer(settings, watchlist, "observer-key")

        self.assertIsNone(panel_app.state_get(seen_key, None))
        self.assertFalse(panel_app.state_get(history_key, False))

        with patch.object(
            panel_app, "fetch_brsapi_observer_messages", return_value=[notice]
        ), patch.object(panel_app, "store_tsetmc", return_value=123):
            result = panel_app.poll_brsapi_observer(settings, watchlist, "observer-key")

        self.assertEqual(result["new_messages"], 1)
        self.assertIn("288658", panel_app.state_get(seen_key, []))
        self.assertTrue(panel_app.state_get(history_key, False))


if __name__ == "__main__":
    unittest.main()
