"""Basic's 3 free AI Stock Finder questions a day: counted on the server, given back when an answer fails, never for the
manual filter search, and shown on the page and the plan cards."""
import json
import re
import unittest
from datetime import datetime
from unittest import mock

import _path  # noqa: F401
from _accounts import AccountsTestCase, signed_in_client
import ai_quota
import api
import tiers

REAL = {n: t for n, t in tiers.TIERS.items() if n <= 6}
OK = {"status": "success", "query": "q", "intent": "filter_stocks", "stocks_found": 0, "recommendation": "Fine.", "top_stocks": [], "all_stocks": []}


class ThePlanRules(unittest.TestCase):
    def test_basic_gets_three_finder_questions_a_day_and_nobody_else_needs_them(self):
        self.assertEqual(tiers.daily_tries(2, "ai_stock_finder"), 3)
        self.assertIsNone(tiers.daily_tries(1, "ai_stock_finder"))                    # Free: none
        self.assertIsNone(tiers.daily_tries(3, "ai_stock_finder"))                    # Pro and up: the whole feature
        self.assertEqual(tiers.try_for(2, "POST", "/agent/recommend"), ("ai_stock_finder", 3))
        self.assertEqual(tiers.try_for(2, "POST", "/agent/explain-stock"), ("ai_stock_finder", 3))
        self.assertIsNone(tiers.try_for(2, "POST", "/api/screener"))                  # the manual filters stay Pro
        self.assertIsNone(tiers.try_for(2, "POST", "/agent/recommend/stream"))        # Bounty stays Pro Plus

    def test_the_basic_plan_card_says_so(self):
        basic = next(c for c in tiers.plan_cards() if c["name"] == "Basic")
        self.assertIn("AI stock finder: 3 questions a day", basic["points"])
        self.assertEqual(next(c for c in tiers.catalog() if c["name"] == "Basic")["tries"], ["AI stock finder: 3 questions a day"])
        self.assertNotIn("AI stock finder: 3 questions a day", next(c for c in tiers.plan_cards() if c["name"] == "Pro")["points"])


class TheCounter(unittest.TestCase):
    def setUp(self):
        p = mock.patch.object(ai_quota, "store", ai_quota.MemoryStore()); p.start(); self.addCleanup(p.stop)

    def test_three_a_day_then_none_and_a_new_day_starts_again(self):
        day1, day2 = datetime(2026, 12, 13, 10, tzinfo=ai_quota.DAY_ZONE), datetime(2026, 12, 14, 0, 1, tzinfo=ai_quota.DAY_ZONE)
        self.assertEqual([ai_quota.take(7, "ai_stock_finder", 3, day1) for _ in range(4)], [(True, 2), (True, 1), (True, 0), (False, 0)])
        self.assertEqual(ai_quota.left(7, "ai_stock_finder", 3, day1), 0)
        self.assertEqual(ai_quota.take(7, "ai_stock_finder", 3, day2), (True, 2))
        self.assertEqual(ai_quota.left(8, "ai_stock_finder", 3, day1), 3)              # each account has its own

    def test_a_try_given_back(self):
        ai_quota.take(7, "ai_stock_finder", 3); ai_quota.give_back(7, "ai_stock_finder")
        self.assertEqual(ai_quota.left(7, "ai_stock_finder", 3), 3)

    def test_the_day_is_the_uk_day(self):
        late = datetime(2026, 12, 13, 23, 30, tzinfo=ai_quota.ZoneInfo("America/New_York"))   # already the 14th in London
        self.assertEqual(str(ai_quota.today(late)), "2026-12-14")


class OnTheServer(AccountsTestCase, unittest.TestCase):
    def setUp(self):
        super().setUp()
        mock.patch.dict(tiers.TIERS, REAL, clear=True).start()
        mock.patch.object(ai_quota, "store", ai_quota.MemoryStore()).start()

    def ask(self, client, path="/agent/recommend", body=None):
        return client.post(path, json=body or {"query": "cheap tech stocks", "simple": True})

    def test_basic_asks_three_times_a_day_then_is_told_politely(self):
        c = signed_in_client(5, tier=2, raise_server_exceptions=False)
        with mock.patch.object(api, "recommend_payload", return_value=OK):
            answers = [self.ask(c) for _ in range(3)]
            self.assertEqual([r.status_code for r in answers], [200, 200, 200])
            self.assertEqual([r.headers["X-Free-Tries-Left"] for r in answers], ["2", "1", "0"])
            r = self.ask(c)
        self.assertEqual(r.status_code, 403)
        self.assertEqual((r.json()["code"], r.json()["tries_left"], r.json()["required_name"]), ("daily_limit", 0, "Pro"))
        self.assertIn("midnight UK time", r.json()["message"])

    def test_explaining_another_stock_counts_too(self):
        c = signed_in_client(5, tier=2, raise_server_exceptions=False)
        with mock.patch.object(api, "recommend_payload", return_value=OK), \
                mock.patch.object(api.agent, "finder_cards", return_value={"intro": "", "cards": [{"ticker": "AAPL"}]}):
            self.assertEqual(self.ask(c).headers["X-Free-Tries-Left"], "2")
            self.assertEqual(self.ask(c, "/agent/explain-stock", {"ticker": "AAPL", "simple": True}).headers["X-Free-Tries-Left"], "1")

    def test_a_failed_answer_does_not_use_one_up(self):
        c = signed_in_client(5, tier=2, raise_server_exceptions=False)
        with mock.patch.object(api, "recommend_payload", side_effect=RuntimeError("AI down")):
            r = self.ask(c)
        self.assertGreaterEqual(r.status_code, 500)
        self.assertEqual(r.headers["X-Free-Tries-Left"], "3")
        self.assertEqual(ai_quota.left(5, "ai_stock_finder", 3), 3)

    def test_a_conversation_still_needs_pro_plus_and_gives_its_try_back(self):
        c = signed_in_client(5, tier=2, raise_server_exceptions=False)
        r = self.ask(c, body={"query": "and the next?", "chat_history": [{"role": "user", "content": "hi"}]})
        self.assertEqual((r.status_code, r.json()["code"]), (403, "upgrade_required"))
        self.assertEqual(ai_quota.left(5, "ai_stock_finder", 3), 3)

    def test_the_manual_filters_and_free_accounts_get_nothing_and_pro_is_not_counted(self):
        basic, free, pro = (signed_in_client(n, tier=t, raise_server_exceptions=False) for n, t in ((5, 2), (6, 1), (7, 3)))
        self.assertEqual(basic.post("/api/screener", json={"filters": {}}).status_code, 403)
        self.assertEqual(self.ask(free).json()["code"], "upgrade_required")
        with mock.patch.object(api, "recommend_payload", return_value=OK):
            for _ in range(5):
                r = self.ask(pro)
                self.assertEqual(r.status_code, 200)
                self.assertNotIn("X-Free-Tries-Left", r.headers)

    def test_the_page_tells_basic_how_many_are_left(self):
        c = signed_in_client(5, tier=2, raise_server_exceptions=False)
        with mock.patch.object(api, "recommend_payload", return_value=OK):
            self.ask(c)
        page = c.get("/").text
        tries = json.loads(re.search(r'name="smp-tries" content="([^"]*)"', page).group(1).replace("&quot;", '"'))
        self.assertEqual(tries, {"ai_stock_finder": {"a_day": 3, "left": 2, "resets": "midnight UK time"}})
        pro = signed_in_client(7, tier=3).get("/").text
        self.assertIn('name="smp-tries" content="{}"', pro)


if __name__ == "__main__":
    unittest.main()
