"""live_numbers.py: company value, P/E, yields and the saved indicators follow the live price. No database and no internet:
the maths, the rules for "today" and the SQL text are checked here; the SQL itself was also run against MariaDB."""
import unittest
from datetime import date, datetime, timedelta, timezone
from unittest import mock

import _path  # noqa: F401
import live_numbers as ln
import scheduler


class TheMathsMatchesTheChart(unittest.TestCase):
    """The Price Chart tab (dashboard.html: indRSI, indMACD, indSMA) gives the same numbers for these closes."""
    closes = [100.0, 101.0, 99.5, 102.0, 103.5, 102.5, 104.0, 105.5, 104.5, 106.0, 107.5, 106.5, 108.0, 107.0, 109.0, 110.5,
              109.5, 111.0, 112.5, 111.5, 113.0, 112.0, 114.0, 115.5, 114.5, 116.0, 117.5, 116.5, 118.0, 117.0, 119.0, 118.5,
              120.0, 121.5, 120.5, 122.0]

    def test_rsi_is_wilders(self):
        # 73.46 is what the chart's indRSI gives for these closes (run in node); a simple 14-day average would give 76.32
        self.assertAlmostEqual(ln.rsi(self.closes), 73.464046, places=5)
        self.assertEqual(ln.rsi([1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16]), 100.0)
        self.assertIsNone(ln.rsi(self.closes[:14]))

    def test_moving_averages_and_macd(self):
        self.assertAlmostEqual(ln.sma(self.closes, 5), sum(self.closes[-5:]) / 5)
        self.assertIsNone(ln.sma(self.closes, 50))
        m, s, h = ln.macd(self.closes)
        self.assertIsNotNone(m)
        self.assertAlmostEqual(h, round(m - s, 4), places=3)

    def test_the_indicator_set(self):
        closes = [100 + i * 0.5 for i in range(260)]
        ind = ln.indicators(closes, [1e6] * 100 + [2e6] * 63)
        self.assertTrue(ind["golden_cross"]); self.assertFalse(ind["death_cross"])
        self.assertEqual(ind["avg_volume"], 2_000_000)                                 # the last 3 months
        self.assertGreater(ind["volatility"], 0)
        self.assertIsNone(ln.indicators([100, 101], []))


class Today(unittest.TestCase):
    days = [date(2026, 12, 7), date(2026, 12, 8), date(2026, 12, 9)]                  # Mon, Tue, Wed
    closes = [10.0, 11.0, 12.0]

    def test_a_new_trading_day_adds_the_live_price(self):
        thursday_noon_ny = datetime(2026, 12, 10, 17, 0)                              # UTC
        self.assertEqual(ln.with_today(self.days, self.closes, 13.0, thursday_noon_ny), [10, 11, 12, 13])

    def test_the_same_day_replaces_the_last_close(self):
        self.assertEqual(ln.with_today(self.days, self.closes, 12.5, datetime(2026, 12, 9, 20, 0)), [10, 11, 12.5])

    def test_late_evening_in_new_york_is_still_that_day(self):
        # 01:00 UTC on Thursday is 20:00 on Wednesday in New York: after-hours, not a new day
        self.assertEqual(ln.with_today(self.days, self.closes, 12.5, datetime(2026, 12, 10, 1, 0)), [10, 11, 12.5])

    def test_a_weekend_or_unknown_time_changes_nothing(self):
        self.assertEqual(ln.with_today(self.days, self.closes, 12.0, datetime(2026, 12, 8, 21, 0)), [10, 11, 12])
        self.assertEqual(ln.with_today(self.days, self.closes, 13.0, None), [10, 11, 12])


class YahoosAnswers(unittest.TestCase):
    def test_a_quote_becomes_the_starting_point(self):
        b = ln.bases_from_quote({"regularMarketPrice": 200, "marketCap": 3e12, "trailingPE": 30, "forwardPE": 25, "priceToBook": 40})
        self.assertEqual(b, {"base_price": 200, "base_cap": 3e12, "base_pe": 30, "base_fpe": 25, "base_pb": 40, "base_ps": None})

    def test_negative_earnings_mean_no_pe_and_missing_values_keep_moving(self):
        b = ln.bases_from_quote({"regularMarketPrice": 10, "epsTrailingTwelveMonths": -0.5})
        self.assertEqual((b["base_pe"], b["base_cap"]), ("none", None))
        self.assertIsNone(ln.bases_from_quote({"marketCap": 5}))

    def test_saving_carries_the_missing_values_to_the_new_price(self):
        cur = mock.Mock()
        ln.save_bases(cur, "AAPL", {"base_price": 220.0, "base_cap": None, "base_pe": "none", "base_fpe": 28.0, "base_pb": None, "base_ps": None})
        sql, params = cur.execute.call_args[0]
        self.assertLess(sql.index("base_cap ="), sql.index("base_price ="))                # scaled with the OLD price
        self.assertEqual(params[0], None); self.assertEqual(params[2], "none"); self.assertEqual(params[-1], "AAPL")

    def test_the_daily_download_runs_once_after_the_close(self):
        h = ln.History()
        self.assertTrue(ln.due_for_download(h))
        h.loaded_on = date(2026, 12, 9)
        self.assertFalse(ln.due_for_download(h, datetime(2026, 12, 10, 15, 0, tzinfo=timezone.utc)))
        self.assertTrue(ln.due_for_download(h, datetime(2026, 12, 10, 21, 30, tzinfo=timezone.utc)))
        h.loaded_on = date(2026, 12, 10)
        self.assertFalse(ln.due_for_download(h, datetime(2026, 12, 10, 22, 0, tzinfo=timezone.utc)))


class TheRefreshStatements(unittest.TestCase):
    def test_every_price_based_number_is_covered(self):
        sql = " ".join(ln.REFRESH_SQL)
        for piece in ("market_cap = ROUND(base_cap", "f.pe_ratio", "f.forward_pe", "f.pb_ratio", "f.ps_ratio", "d.dividend_yield",
                      "a.upside_pct", "relative_volume", "market_cap_category"):
            self.assertIn(piece, sql)

    def test_a_missing_column_skips_only_that_statement(self):
        conn = mock.Mock()
        cur = conn.cursor.return_value
        calls = []

        def run(sql, *a):
            calls.append(sql)
            if "market_cap_category" in sql:
                raise Exception("1054 Unknown column 'f.market_cap_category'")
        cur.execute.side_effect = run
        ln._skip.clear()
        self.assertEqual(ln.refresh(conn, log=lambda m: None), len(ln.REFRESH_SQL) - 1)
        self.assertEqual(ln.refresh(conn, log=lambda m: None), len(ln.REFRESH_SQL) - 1)
        self.assertEqual(sum("market_cap_category" in c for c in calls), 1)                  # not tried again
        ln._skip.clear()


class ThePriceWorker(unittest.TestCase):
    def test_spark_keeps_when_the_price_was_traded(self):
        row = scheduler.spark_to_row({"response": [{"meta": {"regularMarketPrice": 10, "chartPreviousClose": 9,
                                                              "regularMarketTime": 1_796_900_000}}]})
        self.assertEqual(row["market_time"], datetime.fromtimestamp(1_796_900_000, timezone.utc).replace(tzinfo=None))
        row = scheduler.spark_to_row({"symbol": "X", "close": [9.5, 10], "chartPreviousClose": 9, "timestamp": [1, 1_796_900_000]})
        self.assertIsNotNone(row["market_time"])

    def test_prices_still_save_without_the_new_columns(self):
        conn = mock.Mock()
        row = {k: 1 for k in ("current_price", "price_change", "price_change_pct", "open_price", "high", "low", "prev_close",
                              "volume", "market_cap", "week_52_high", "week_52_low")}
        with mock.patch.object(ln, "_ready", [False]):
            scheduler.save_rows(conn, [("AAPL", row)])
        sql, params = conn.cursor.return_value.executemany.call_args[0]
        self.assertNotIn("market_time", sql)
        self.assertEqual(len(params[0]), sql.count("%s"))
        with mock.patch.object(ln, "_ready", [True]):
            scheduler.save_rows(conn, [("AAPL", {**row, "market_time": datetime(2026, 12, 10)})])
        sql, params = conn.cursor.return_value.executemany.call_args[0]
        self.assertIn("market_time", sql)
        self.assertEqual(len(params[0]), sql.count("%s"))


class FiftyTwoWeekChange(unittest.TestCase):
    def test_the_close_a_year_ago_is_the_last_trading_day_on_or_before_that_date(self):
        days = [date(2025, 12, 8), date(2025, 12, 9), date(2025, 12, 11), date(2026, 6, 1), date(2026, 12, 9)]
        closes = [100.0, 101.0, 102.0, 150.0, 180.0]
        self.assertEqual(ln.year_ago(days, closes, date(2026, 12, 10)), 101.0)              # 2025-12-10 had no trading
        self.assertEqual(ln.year_ago(days[2:], closes[2:], date(2026, 12, 10)), 102.0)       # history starts a day after
        self.assertIsNone(ln.year_ago([date(2026, 6, 1)], [150.0], date(2026, 12, 10)))      # listed half a year ago

    def test_it_is_saved_with_the_indicators(self):
        h = ln.History()
        today = datetime.now(ln.NEW_YORK).date()
        days = [today - timedelta(days=400 - i * 2) for i in range(200)]
        h.data = {"AAPL": (days, [100.0] * 200, [1e6] * 200)}
        conn = mock.Mock()
        cur = conn.cursor.return_value
        cur.fetchall.return_value = [("AAPL", 125.0, None)]
        self.assertEqual(ln.refresh_indicators(conn, h, log=lambda *_: None), 1)
        sql, rows = cur.executemany.call_args_list[0][0]                  # the 52-week change is saved first
        self.assertIn("change_52w", sql)
        self.assertEqual(rows[0][1:], (25.0, 100.0, "AAPL"))


class DebtToEquityIsARatio(unittest.TestCase):
    def test_yahoos_percentage_becomes_the_plain_ratio(self):
        import screener
        self.assertEqual(screener.as_ratio({"debt_to_equity": 1.986})["debt_to_equity"], 0.0199)   # Palantir: 2% of equity
        self.assertEqual(screener.as_ratio({"debt_to_equity": 198.6})["debt_to_equity"], 1.986)
        self.assertEqual(screener.as_ratio({"debt_to_equity": None}), {"debt_to_equity": None})

    def test_the_ai_is_told_what_it_means(self):
        import agent
        self.assertIn("2% of shareholders' equity; low", agent._de({"debt_to_equity": 0.0199}))
        self.assertIn("high", agent._de({"debt_to_equity": 1.986}))
        self.assertEqual(agent._de({}), "N/A")
        text = agent.format_stock({"ticker": "PLTR", "current_price": 185.05, "debt_to_equity": 0.0199, "pe_ratio": 149.8,
                                   "profit_margin": 0.503, "revenue_growth": 0.959, "beta": 1.637})
        self.assertIn("Debt/Equity: 0.02×", text); self.assertIn("Profit Margin: 50.3%", text)
        self.assertIn("+95.9%", text); self.assertIn("149.8×", text)

    def test_a_screener_filter_on_it_is_in_the_ratio_too(self):
        import screener
        conn = mock.Mock(); cur = conn.cursor.return_value; cur.fetchall.return_value = []
        with mock.patch.object(screener, "get_db_connection", return_value=conn):
            screener.screen_stocks({"debt_to_equity": {"max": 0.5}})
        self.assertIn(50.0, cur.execute.call_args[0][1])


class SavedDuringTheDownload(unittest.TestCase):
    """The biggest stocks' numbers are saved early, so the Home chart doesn't wait for the whole download."""

    def test_saves_after_the_first_ones_and_then_every_so_often(self):
        h = ln.History()
        h.download = lambda t: ([date(2025, 1, 1)], [1.0], [1])
        saved_at = []
        tickers = ["^GSPC", "GC=F"] + [f"S{i}" for i in range(450)]
        h.load_all(tickers, log=lambda *_: None, pause=0, on_progress=lambda: saved_at.append(len(h.data)))
        self.assertEqual(saved_at, [ln.SAVE_FIRST_AFTER, 200, 400])
        self.assertEqual(len(h.data), 450)                      # indices and commodities are not downloaded

    def test_a_failed_save_does_not_stop_the_download(self):
        h = ln.History()
        h.download = lambda t: ([date(2025, 1, 1)], [1.0], [1])
        def boom():
            raise RuntimeError("db down")
        h.load_all([f"S{i}" for i in range(60)], log=lambda *_: None, pause=0, on_progress=boom)
        self.assertEqual(len(h.data), 60)


if __name__ == "__main__":
    unittest.main()


class BusyDatabase(unittest.TestCase):
    """The price loop writes stocks_live every minute; a clash with it must not lose the 52-week change."""

    def _err(self, errno):
        e = Exception("busy"); e.errno = errno
        return e

    def test_a_deadlock_is_tried_again(self):
        cur, conn = mock.Mock(), mock.Mock()
        cur.executemany.side_effect = [self._err(1213), None]
        with mock.patch.object(ln.time, "sleep"):
            lost = ln._save_in_pieces(conn, cur, "SQL", [(1,)] * 50)
        self.assertEqual(lost, 0)
        self.assertEqual(cur.executemany.call_count, 2)

    def test_one_busy_piece_does_not_stop_the_others(self):
        cur, conn = mock.Mock(), mock.Mock()
        cur.executemany.side_effect = [self._err(1205)] * 3 + [None]
        with mock.patch.object(ln.time, "sleep"):
            lost = ln._save_in_pieces(conn, cur, "SQL", [(1,)] * 150)
        self.assertEqual(lost, 100)
        self.assertEqual(cur.executemany.call_count, 4)

    def test_a_real_error_is_reported(self):
        cur, conn = mock.Mock(), mock.Mock()
        cur.executemany.side_effect = self._err(1054)          # unknown column
        with self.assertRaises(Exception):
            ln._save_in_pieces(conn, cur, "SQL", [(1,)])
