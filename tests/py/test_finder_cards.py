"""The AI Stock Finder's short answer cards: numbers and their plain meaning come from our data and Yahoo's reports; the AI only
writes the short sentences, without numbers; nothing is made up."""
import json
import unittest
from datetime import date, datetime, timedelta
from unittest import mock

import _path  # noqa: F401
import agent
import finder_cards as fc

TODAY = date(2026, 12, 13)
HISTORY = json.dumps([{"date": (TODAY - timedelta(days=364 - i * 7)).isoformat(), "price": p}
                      for i, p in enumerate([100.0, 96.0, 92.5] + [110.0 + i for i in range(48)] + [126.0])])
NVDA = {"ticker": "NVDA", "company_name": "NVIDIA Corporation", "sector": "Technology", "industry": "Semiconductors",
        "current_price": 182.4, "price_change_pct": 0.62, "revenue_growth": 0.62, "profit_margin": 0.53, "net_income": 73_000_000_000,
        "beta": 1.7, "risk_level": "High", "price_history": HISTORY, "analyst_rating": "buy",
        "target_price": 210.0, "upside_pct": 15.1, "num_analysts": 41, "institutional_ownership": 0.68,
        "next_earnings_date": date(2027, 2, 25)}
EMPTY = {"ticker": "NEWC", "company_name": "New Co Inc.", "industry": None, "sector": None, "current_price": 24.1}
POSITIONS = {"Increased Positions": {"holders": 1900}, "New Positions": {"holders": 200},
             "Decreased Positions": {"holders": 1500}, "Sold Out Positions": {"holders": 100}}
QUARTER = {"amount": 31_910_000_000, "date": "2026-10-26"}
NEWS = {"ticker": "NVDA", "headlines": json.dumps([{"title": "Nvidia shares jump as AI chip demand stays strong"},
                                                     {"title": "Export limits on chips to China weigh on Nvidia"}]),
        "headlines_at": datetime(2026, 12, 10, 9, 0)}


class TheBoxes(unittest.TestCase):
    def test_growth_profit_analysts_and_risk_in_plain_words(self):
        g, p, a, r = fc.growth_box(NVDA), fc.profit_box(NVDA, QUARTER), fc.analysts_box(NVDA), fc.risk_box(NVDA)
        self.assertEqual((g["label"], g["value"], g["line"]), ("Growth", "+62%", "Sold 62% more than a year ago. Growing very fast."))
        self.assertEqual((p["value"], p["line"]), ("$31.9B", "Profit in the latest 3 months (to 26 Oct 2026). $73.0B over the past year."))
        self.assertEqual((a["value"], a["line"]), ("Buy", "41 analysts. They expect about $210 in a year, 15% above today's price."))
        self.assertEqual((r["value"], r["line"]), ("High", "Its price swings more than most stocks. Bigger ups and downs."))
        self.assertEqual([b["key"] for b in (g, p, a, r)], ["growth", "profit", "analysts", "risk"])
        self.assertTrue(all(b["tip"] for b in (g, p, a, r)))                             # every box has its "?" explanation
        self.assertNotIn("P/E", str((g, p, a, r)))

    def test_amounts_read_like_people_say_them(self):
        self.assertEqual([fc.money(v) for v in (31_910_000_000, 850_000_000, 12_340_000, 1.2e12, -1_250_000_000, 250_000_000_000, 5000)],
                         ["$31.9B", "$850M", "$12.3M", "$1.2T", "−$1.2B", "$250B", "$5,000"])

    def test_losses_and_missing_numbers_are_said_plainly(self):
        loss = fc.profit_box({"net_income": -3_400_000_000}, {"amount": -1_200_000_000, "date": "2026-09-30"})
        self.assertEqual((loss["value"], loss["line"]), ("−$1.2B", "A loss in the latest 3 months (to 30 Sep 2026). Lost $3.4B over the past year."))
        year_only = fc.profit_box(NVDA, None)                                              # Yahoo's quarterly report unavailable
        self.assertEqual((year_only["value"], year_only["line"]), ("$73.0B", "Over the past year. The latest 3 months aren't available."))
        self.assertEqual(fc.growth_box({"revenue_growth": -0.1})["line"], "Sold 10% less than a year ago. Sales are shrinking.")
        self.assertEqual(fc.analysts_box({"analyst_rating": "hold", "num_analysts": 1})["line"], "One analyst on average.")
        self.assertEqual(fc.analysts_box({"analyst_rating": "underperform", "num_analysts": 9, "target_price": 40, "upside_pct": -12.2})["value"], "Sell")
        self.assertEqual(fc.analysts_box(EMPTY)["value"], "No view yet")
        for box in (fc.growth_box(EMPTY), fc.profit_box(EMPTY), fc.risk_box(EMPTY)):
            self.assertEqual(box["value"], "Not available")
        self.assertEqual(fc.risk_box({"beta": 0.6})["value"], "Low")                     # no model risk: from how it moves


class TheOtherParts(unittest.TestCase):
    def test_the_past_year_from_the_saved_prices(self):
        self.assertEqual(fc.past_year(NVDA, TODAY), "Up 82% over the past year, from $100.00 to $182.40. Lowest $92.50, highest $182.40.")
        fell = dict(NVDA, current_price=80.0)
        self.assertTrue(fc.past_year(fell, TODAY).startswith("Down 20% over the past year"))
        young = dict(NVDA, price_history=json.dumps([{"date": (TODAY - timedelta(days=60 - i)).isoformat(), "price": 10 + i} for i in range(40)]))
        self.assertTrue(fc.past_year(young, TODAY).startswith("Up "))
        self.assertIn("since October 2026", fc.past_year(young, TODAY))                    # a new listing: since it started
        self.assertEqual(fc.past_year(EMPTY, TODAY), "")
        self.assertEqual(fc.past_year(dict(NVDA, price_history="not json"), TODAY), "")

    def test_headlines_only_when_recent(self):
        row = dict(NVDA, **NEWS)
        self.assertEqual(fc.headlines(row, TODAY), ["Nvidia shares jump as AI chip demand stays strong", "Export limits on chips to China weigh on Nvidia"])
        self.assertEqual(fc.headlines(dict(row, headlines_at=datetime(2026, 10, 1)), TODAY), [])

    def test_big_investors_from_funds(self):
        self.assertEqual(fc.big_investors(NVDA, POSITIONS), ["Large funds own 68% of the shares, and more of them bought than sold last quarter."])
        self.assertEqual(fc.big_investors(EMPTY, {}), [])

    def test_before_you_trade_names_the_next_results_only_if_still_ahead(self):
        tips = fc.before_you_trade(NVDA, today=TODAY)
        self.assertEqual(tips[0], "Next results on 25 Feb: the price often jumps or drops on that day.")
        self.assertEqual(len(tips), 3)
        self.assertEqual(len(fc.before_you_trade(NVDA, today=date(2027, 3, 1))), 2)


class Building(unittest.TestCase):
    def query_db(self, sql, params):
        if "stocks_sentiment" in sql:
            return [NEWS] if "NVDA" in params else []
        return [r for r in (NVDA, EMPTY) if r["ticker"] in params]

    def test_cards_in_order_with_the_ai_sentences(self):
        llm = mock.Mock(return_value='{"intro": "Nvidia is a big, fast-growing chip maker.", "stocks": {"NVDA": '
                                     '{"does": "makes the chips that power AI", "why_moves": "Its price jumps on news about AI demand.",'
                                     ' "in_short": "A strong, fast-growing company that can swing a lot."}}}')
        out = fc.build("Is Nvidia a good buy?", ["NVDA"], self.query_db, llm, today=TODAY, quarter=lambda t: QUARTER)
        self.assertEqual(out["intro"], "Nvidia is a big, fast-growing chip maker.")
        c = out["cards"][0]
        self.assertEqual((c["ticker"], c["does"], c["why_moves"], c["in_short"]),
                         ("NVDA", "makes the chips that power AI", "Its price jumps on news about AI demand.", "A strong, fast-growing company that can swing a lot."))
        self.assertEqual([b["key"] for b in c["boxes"]], ["growth", "profit", "analysts", "risk"])
        self.assertEqual(c["boxes"][1]["value"], "$31.9B")
        self.assertTrue(c["past_year"].startswith("Up 82% over the past year"))
        self.assertNotIn("fact_line", c)
        self.assertNotIn("model", c)
        prompt = llm.call_args[0][0]
        self.assertIn("Do not write any numbers", prompt)
        self.assertIn("Growth: +62%", prompt)                                             # the AI sees exactly our facts
        self.assertIn("Export limits on chips to China", prompt)                         # and the news, to explain the swings
        self.assertIn("Past year: Up 82%", prompt)

    def test_without_the_ai_or_yahoo_the_cards_still_show(self):
        out = fc.build("q", ["NVDA", "NEWC"], self.query_db, mock.Mock(side_effect=RuntimeError("down")),
                       quarter=mock.Mock(side_effect=RuntimeError("yahoo down")))
        self.assertEqual([c["ticker"] for c in out["cards"]], ["NVDA", "NEWC"])
        c = out["cards"][0]
        self.assertEqual((out["intro"], c["in_short"], c["why_moves"], c["does"]), ("", "", "", "Semiconductors"))
        self.assertEqual(c["boxes"][1]["value"], "$73.0B")                                # the past year's profit instead

    def test_missing_news_table_never_stops_the_cards(self):
        def db(sql, params):
            if "stocks_sentiment" in sql:
                raise RuntimeError("Table 'stocks_sentiment' doesn't exist")
            return [NVDA]
        out = fc.build("q", ["NVDA"], db, mock.Mock(return_value="{}"))
        self.assertEqual(len(out["cards"]), 1)

    def test_at_most_three_cards(self):
        many = [dict(NVDA, ticker=f"T{i}") for i in range(6)]
        out = fc.build("q", [r["ticker"] for r in many], lambda sql, p: [] if "sentiment" in sql else [r for r in many if r["ticker"] in p],
                       mock.Mock(return_value="{}"))
        self.assertEqual(len(out["cards"]), 3)

    def test_big_funds_buying_and_what_it_does_come_from_nasdaq(self):
        nasdaq = mock.Mock()
        nasdaq.holders.return_value = {"positions": POSITIONS}
        nasdaq.profile.return_value = {"description": "NVIDIA designs graphics processors."}
        llm = mock.Mock(return_value="{}")
        out = fc.build("q", ["NVDA"], self.query_db, llm, nasdaq=nasdaq)
        self.assertIn("more of them bought than sold", out["cards"][0]["big_investors"][0])
        self.assertIn("NVIDIA designs graphics processors.", llm.call_args[0][0])


class TheLatestQuarter(unittest.TestCase):
    def test_the_newest_quarter_from_yahoos_quarterly_report(self):
        report = {"columns": [{"label": "2026", "date": "2026-10-26", "current": True}, {"label": "10/26/2026", "date": "2026-10-26", "current": False},
                              {"label": "7/27/2026", "date": "2026-07-27", "current": False}],
                  "rows": [{"key": "TotalRevenue", "values": [1, 2, 3]}, {"key": "NetIncomeCommonStockholders", "values": [99, 31_910_000_000, 26_400_000_000]}]}
        with mock.patch("statements.get", return_value=report):
            self.assertEqual(fc.latest_quarter_profit("NVDA"), QUARTER)
        report["rows"][1]["values"][1] = None                                            # the newest quarter has no figure: say nothing
        with mock.patch("statements.get", return_value=report):
            self.assertIsNone(fc.latest_quarter_profit("NVDA"))


class TheFinderAsksForCards(unittest.TestCase):
    def test_a_stock_question_gets_a_card_and_no_long_text(self):
        with mock.patch.object(agent, "smart_route", return_value={"intent": "specific_stock", "company_name": "Nvidia", "ticker_hint": "NVDA"}), \
                mock.patch.object(agent, "find_ticker_in_db", return_value="NVDA"), \
                mock.patch.object(agent, "get_stock_snapshot", return_value={"ticker": "NVDA"}), \
                mock.patch.object(agent, "generate_single_stock_response") as long_text, \
                mock.patch.object(agent, "finder_cards", return_value={"intro": "A big chip maker.", "cards": [{"ticker": "NVDA"}]}):
            out = agent.run_agent("Is Nvidia a good buy?", simple=True)
        long_text.assert_not_called()
        self.assertEqual((out["recommendation"], out["cards"]), ("A big chip maker.", [{"ticker": "NVDA"}]))

    def test_bounty_and_other_answers_are_unchanged(self):
        with mock.patch.object(agent, "smart_route", return_value={"intent": "specific_stock", "company_name": "Nvidia", "ticker_hint": "NVDA"}), \
                mock.patch.object(agent, "find_ticker_in_db", return_value="NVDA"), \
                mock.patch.object(agent, "get_stock_snapshot", return_value={"ticker": "NVDA"}), \
                mock.patch.object(agent, "generate_single_stock_response", return_value="Long answer.") as long_text, \
                mock.patch.object(agent, "finder_cards") as cards:
            out = agent.run_agent("Is Nvidia a good buy?")
        long_text.assert_called_once()
        cards.assert_not_called()
        self.assertNotIn("cards", out)

    def test_a_concept_question_stays_a_short_text(self):
        with mock.patch.object(agent, "smart_route", return_value={"intent": "education", "answer": "P/E is the price for $1 of profit."}), \
                mock.patch.object(agent, "finder_cards") as cards:
            out = agent.run_agent("what is P/E?", simple=True)
        cards.assert_not_called()
        self.assertEqual(out["recommendation"], "P/E is the price for $1 of profit.")


if __name__ == "__main__":
    unittest.main()
