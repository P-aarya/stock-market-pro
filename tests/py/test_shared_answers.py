"""The big market answers (stock list, search directory, earnings calendar) are built once a minute and shared, so that many open
dashboards asking at once do not each build their own copy in memory. No database: query() is replaced."""
import json
import threading
import time
import unittest
from unittest import mock

from fastapi.testclient import TestClient

import _path  # noqa: F401
from _accounts import AccountsTestCase, signed_in_client
import api

ROW = {"ticker": "AAPL", "company_name": "Apple Inc.", "current_price": 190.5, "market_cap": 3.0e12, "last_updated": "2026-11-30 16:00:00"}


class SharedAnswers(AccountsTestCase, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.calls = []
        self.rows = [dict(ROW)]
        mock.patch.object(api, "query", side_effect=lambda sql, params=None: self.calls.append(list(params or [])) or [dict(r) for r in self.rows]).start()
        mock.patch.object(api, "_has_year_change", return_value=False).start()   # its own one-off column check isn't the list
        self.c = signed_in_client(1)

    def get(self, path):
        r = self.c.get(path)
        self.assertEqual(r.status_code, 200, path)
        self.assertEqual(r.headers["content-type"], "application/json")
        return r.json()

    def test_the_stock_list_is_read_once_and_everyone_gets_the_same_answer(self):
        first = self.get("/api/stocks?limit=1000")
        self.assertEqual(first, [ROW])
        self.assertEqual(signed_in_client(2).get("/api/stocks?limit=1000").json(), first)
        self.assertEqual(self.get("/api/stocks"), first)                          # the same request, spelled shorter
        self.assertEqual(len(self.calls), 1)

    def test_it_is_read_again_after_a_minute(self):
        self.get("/api/stocks")
        self.rows = [dict(ROW, current_price=200.0)]
        self.assertEqual(self.get("/api/stocks")[0]["current_price"], 190.5)
        later = time.time() + api._SHARED_TTL + 1
        with mock.patch.object(api.time, "time", return_value=later):
            self.assertEqual(self.get("/api/stocks")[0]["current_price"], 200.0)
        self.assertEqual(len(self.calls), 2)

    def test_different_questions_are_not_mixed_up_and_searches_are_always_read_fresh(self):
        self.get("/api/stocks?limit=1000"); self.get("/api/stocks?limit=5")
        self.assertEqual([c[-2] for c in self.calls], [1000, 5])
        for path in ("/api/stocks?search=app", "/api/stocks?sector=Technology", "/api/stocks?offset=50"):
            self.get(path); self.get(path)
        self.assertEqual(len(self.calls), 8)
        self.assertLessEqual(len(api._shared), 2)

    def test_the_earnings_calendar_and_the_directory_are_shared_too(self):
        self.get("/api/earnings/calendar?limit=500"); self.get("/api/earnings/calendar?limit=500")
        self.assertEqual(len(self.calls), 1)
        with mock.patch.object(api, "_stock_directory", return_value=[dict(ROW, sector="Technology", price_change_pct=1.0)]) as read:
            a, b = self.get("/api/stocks/directory"), self.get("/api/stocks/directory")
        self.assertEqual((a, read.call_count, a["stocks"][0][0]), (b, 1, "AAPL"))

    def test_an_empty_answer_is_not_kept(self):
        self.rows = []
        self.assertEqual(self.get("/api/stocks"), [])
        self.rows = [dict(ROW)]
        self.assertEqual(self.get("/api/stocks"), [ROW])

    def test_a_failed_read_is_not_kept_either(self):
        with mock.patch.object(api, "query", side_effect=RuntimeError("database down")), self.assertRaises(RuntimeError):
            self.c.get("/api/stocks")
        self.assertEqual(self.get("/api/stocks"), [ROW])

    def test_a_kept_answer_is_still_only_for_people_who_are_signed_in(self):
        self.get("/api/stocks"); self.get("/api/earnings/calendar")
        stranger = TestClient(api.app, follow_redirects=False)
        for path in ("/api/stocks", "/api/earnings/calendar"):
            r = stranger.get(path)
            self.assertEqual(r.status_code, 401, path)
            self.assertNotIn("Apple", r.text, path)

    def test_many_asking_at_once_cause_one_read(self):
        def slow(sql, params=None):
            self.calls.append(1); time.sleep(0.2)
            return [dict(ROW)]
        got = []
        with mock.patch.object(api, "query", side_effect=slow):
            threads = [threading.Thread(target=lambda: got.append(json.loads(api.get_stocks(sector=None, search=None, limit=1000, offset=0).body))) for _ in range(12)]
            for t in threads: t.start()
            for t in threads: t.join()
        self.assertEqual((len(self.calls), len(got)), (1, 12))
        self.assertTrue(all(g == [ROW] for g in got))


if __name__ == "__main__":
    unittest.main()
