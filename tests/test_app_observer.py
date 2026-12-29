import tempfile
import unittest
from pathlib import Path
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


    def test_tsetmc_changed_api_id_is_deduplicated_but_distinct_tickers_are_kept(self):
        today = jdatetime.date.today()
        publish_text = (
            panel_app.jalali_text(today.togregorian()) + " 11:33:26"
        ).translate(panel_app.PERSIAN_DIGITS)
        original_db_path = panel_app.DB_PATH
        settings = {"telegram_token": ""}

        with tempfile.TemporaryDirectory(prefix="panel-tsetmc-fingerprint-") as directory:
            try:
                panel_app.DB_PATH = Path(directory) / "iranstock.db"
                panel_app.init_db()

                # Simulate a row written by the old release with a provider ID.
                panel_app.record_message(
                    "tsetmc",
                    "legacy-api-id-1",
                    "فولاد",
                    "توقف نماد معاملاتی (فولاد)",
                    "متن اطلاعیه شرکت ك",
                    publish_text,
                    "",
                    settings,
                )

                # The API ID changes and harmless Persian/Arabic character
                # differences appear, but this is the same notice.
                same_notice_new_id = {
                    "id": 998877,
                    "date": today.strftime("%Y-%m-%d"),
                    "time": "11:33:26",
                    "title": "توقف نماد معاملاتی (فولاد)",
                    "message": "متن اطلاعیه شرکت ک",
                }
                panel_app.store_tsetmc({"symbol": "فولاد"}, same_notice_new_id, settings)

                # Same second and same text, but a disjoint ticker is a separate notice.
                other_ticker = dict(same_notice_new_id, id=998878)
                panel_app.store_tsetmc({"symbol": "فملی"}, other_ticker, settings)

                # Same ticker and publication second, but different body is also distinct.
                different_body = dict(
                    same_notice_new_id,
                    id=998879,
                    message="متن متفاوت اطلاعیه",
                )
                panel_app.store_tsetmc({"symbol": "فولاد"}, different_body, settings)

                with panel_app.db_connect() as con:
                    rows = con.execute(
                        "SELECT external_id,symbol,title,body FROM messages WHERE source='tsetmc' ORDER BY id"
                    ).fetchall()

                self.assertEqual(len(rows), 3)
                self.assertEqual(rows[0]["external_id"], "legacy-api-id-1")
                self.assertEqual(rows[0]["symbol"], "فولاد")
                self.assertEqual(rows[1]["symbol"], "فملی")
                self.assertEqual(rows[2]["body"], "متن متفاوت اطلاعیه")
            finally:
                panel_app.DB_PATH = original_db_path


if __name__ == "__main__":
    unittest.main()
