"""The AI Stock Finder's short answer cards: numbers and their plain meaning come from our data; the AI only writes two
short sentences; nothing is made up."""
import unittest
from datetime import date
from unittest import mock

import _path  # noqa: F401
import agent
import finder_cards as fc

NVDA = {"ticker": "NVDA", "company_name": "NVIDIA Corporation", "sector": "Technology", "industry": "Semiconductors",
        "current_price": 126.45, "price_change_pct": 0.62, "revenue_growth": 0.62, "profit_margin": 0.53, "pe_ratio": 39.2,
        "beta": 1.7, "buy_signal": "BUY", "target_1m": 131.5, "risk_level": "High", "analyst_rating": "buy",
        "target_price": 160.0, "upside_pct": 26.5, "num_analysts": 50, "institutional_ownership": 0.68,
        "next_earnings_date": date(2027, 2, 25)}
EMPTY = {"ticker": "NEWC", "company_name": "New Co Inc.", "industry": None, "sector": None, "current_price": 24.1}
POSITIONS = {"Increased Positions": {"holders": 1900}, "New Positions": {"holders": 200},
             "Decreased Positions": {"holders": 1500}, "Sold Out Positions": {"holders": 100}}


class TheBoxes(unittest.TestCase):
    def test_each_number_with_what_it_means(self):
        g, p, pr, r = fc.growth_box(NVDA), fc.profit_box(NVDA), fc.price_box(NVDA), fc.risk_box(NVDA)
        self.assertEqual((g["value"], g["line"]), ("+62% sales", "Sales are growing very fast."))
        self.assertEqual((p["value"], p["line"]), ("53¢ per $1", "Keeps a big share of what it sells. Excellent."))
        self.assertEqual((pr["value"], pr["line"]), ("P/E 39", "Pricier than most. Buyers expect growth."))
        self.assertEqual((r["value"], r["line"]), ("High", "Moves more than the market."))
        self.assertTrue(all(b["tip"] for b in (g, p, pr, r)))                            # every box has its "?" explanation

    def test_losses_no_profit_and_missing_numbers_are_said_plainly(self):
        self.assertEqual(fc.profit_box({"profit_margin": -0.2})["value"], "Losing money")
        self.assertEqual(fc.price_box({"pe_ratio": -5})["value"], "No P/E")
        self.assertEqual(fc.price_box({"pe_ratio": None, "profit_margin": -0.3})["value"], "No P/E")     # losing money
        missing = fc.price_box({"pe_ratio": None, "profit_margin": 0.27})                                 # profitable, P/E just missing
        self.assertEqual(missing["value"], "Not available"); self.assertNotIn("profit", missing["line"])
        self.assertEqual(fc.price_box(EMPTY)["value"], "Not available")
        self.assertEqual(fc.growth_box({"revenue_growth": -0.1})["line"], "Sales are shrinking.")
        for box in (fc.growth_box(EMPTY), fc.profit_box(EMPTY), fc.risk_box(EMPTY)):
            self.assertEqual(box["value"], "Not available")
        self.assertEqual(fc.risk_box({"beta": 0.6})["value"], "Low")                     # no model risk: from how it moves


class TheOtherParts(unittest.TestCase):
    def test_big_investors_from_funds_and_analysts(self):
        lines = fc.big_investors(NVDA, POSITIONS)
        self.assertEqual(lines[0], "Large funds own 68% of the shares, and more of them bought than sold last quarter.")
        self.assertEqual(lines[1], "Wall Street analysts: Buy on average, target $160 (about 26% above today).")
        self.assertEqual(fc.big_investors(EMPTY, {}), [])

    def test_before_you_trade_names_the_next_results_only_if_still_ahead(self):
        tips = fc.before_you_trade(NVDA, today=date(2026, 12, 13))
        self.assertEqual(tips[0], "Next results on 25 Feb: the price often jumps or drops on that day.")
        self.assertEqual(len(tips), 3)
        self.assertEqual(len(fc.before_you_trade(NVDA, today=date(2027, 3, 1))), 2)

    def test_our_model(self):
        self.assertEqual(fc.model_line(NVDA), {"signal": "BUY", "text": "1-month forecast +4%"})
        self.assertEqual(fc.model_line(EMPTY), {"signal": None, "text": "No forecast yet."})


class Building(unittest.TestCase):
    def query_db(self, sql, params):
        return [r for r in (NVDA, EMPTY) if r["ticker"] in params]

    def test_cards_in_order_with_the_ai_sentences(self):
        llm = mock.Mock(return_value='{"intro": "Nvidia is a big, fast-growing chip maker.", "stocks": {"NVDA": '
                                     '{"does": "makes the chips that power AI", "in_short": "A strong, fast-growing company that can swing a lot."}}}')
        out = fc.build("Is Nvidia a good buy?", ["NVDA"], self.query_db, llm, today=date(2026, 12, 13))
        self.assertEqual(out["intro"], "Nvidia is a big, fast-growing chip maker.")
        c = out["cards"][0]
        self.assertEqual((c["ticker"], c["does"], c["in_short"]), ("NVDA", "makes the chips that power AI", "A strong, fast-growing company that can swing a lot."))
        self.assertEqual([b["key"] for b in c["boxes"]], ["growth", "profit", "price", "risk"])
        self.assertNotIn("fact_line", c)
        prompt = llm.call_args[0][0]
        self.assertIn("Never write a number", prompt)
        self.assertIn("Growth: +62% sales", prompt)                                       # the AI sees exactly our facts

    def test_without_the_ai_the_cards_still_show(self):
        out = fc.build("q", ["NVDA", "NEWC"], self.query_db, mock.Mock(side_effect=RuntimeError("down")))
        self.assertEqual([c["ticker"] for c in out["cards"]], ["NVDA", "NEWC"])
        self.assertEqual((out["intro"], out["cards"][0]["in_short"], out["cards"][0]["does"]), ("", "", "Semiconductors"))

    def test_at_most_three_cards(self):
        many = [dict(NVDA, ticker=f"T{i}") for i in range(6)]
        out = fc.build("q", [r["ticker"] for r in many], lambda sql, p: [r for r in many if r["ticker"] in p], mock.Mock(return_value="{}"))
        self.assertEqual(len(out["cards"]), 3)

    def test_big_funds_buying_and_what_it_does_come_from_nasdaq(self):
        nasdaq = mock.Mock()
        nasdaq.holders.return_value = {"positions": POSITIONS}
        nasdaq.profile.return_value = {"description": "NVIDIA designs graphics processors."}
        llm = mock.Mock(return_value="{}")
        out = fc.build("q", ["NVDA"], self.query_db, llm, nasdaq=nasdaq)
        self.assertIn("more of them bought than sold", out["cards"][0]["big_investors"][0])
        self.assertIn("NVIDIA designs graphics processors.", llm.call_args[0][0])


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
