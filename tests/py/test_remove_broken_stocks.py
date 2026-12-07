"""
remove_broken_stocks.py: a stock goes when it has no real current price, no price history reaching this week, too
little history, or a current price far off its own last close (a dead ticker's mixed-up data, like CYCN's -85.71%).
Anything Yahoo couldn't be asked about is never judged, and nothing is removed when the check looks unreliable.
"""
import unittest
from datetime import date, datetime
from unittest import mock

import pandas as pd

import _path  # noqa: F401
import remove_broken_stocks as rbs

TODAY = date(2026, 12, 4)
NOW = datetime(2026, 12, 4, 17, 0)


def hist(end, days=120, close=10.0):
    return {"days": days, "last_date": end, "last_close": close}


class Judging(unittest.TestCase):
    def row(self, price=10.0, updated=NOW):
        return {"current_price": price, "last_updated": updated}

    def test_a_healthy_stock(self):
        self.assertIsNone(rbs.judge(self.row(), hist(date(2026, 12, 3)), TODAY))
        self.assertIsNone(rbs.judge(self.row(), hist(date(2026, 11, 27)), TODAY))      # a holiday week is fine

    def test_broken_stocks(self):
        self.assertIn("history stops on 08 Sep 2026", rbs.judge(self.row(3.36), hist(date(2026, 9, 8), close=3.36), TODAY))
        self.assertIn("no real current price", rbs.judge(self.row(0.0001), hist(date(2026, 12, 3)), TODAY))
        self.assertIn("no real current price", rbs.judge(self.row(None), hist(date(2026, 12, 3)), TODAY))
        self.assertIn("not updated since", rbs.judge(self.row(updated=datetime(2026, 10, 16)), hist(date(2026, 12, 3)), TODAY))
        self.assertIn("no price history", rbs.judge(self.row(), {"days": 0, "last_date": None, "last_close": None}, TODAY))
        self.assertIn("only 5 days", rbs.judge(self.row(), hist(date(2026, 12, 3), days=5), TODAY))
        self.assertIn("doesn't match its last close", rbs.judge(self.row(3.36), hist(date(2026, 12, 3), close=23.5), TODAY))


class AskingYahoo(unittest.TestCase):
    def test_an_empty_batch_is_never_judged_and_a_missing_column_is_not_either(self):
        idx = pd.bdate_range(end="2026-12-03", periods=30)
        good = pd.concat({"AAA": pd.DataFrame({"Close": [1.0] * 30}, index=idx),
                          "DEAD": pd.DataFrame({"Close": [float("nan")] * 30}, index=idx)}, axis=1)
        yf = mock.Mock()
        yf.download.side_effect = lambda part, **kw: good if "AAA" in part else pd.DataFrame()
        with mock.patch.object(rbs, "BATCH", 3):
            got, unchecked = rbs.history_summaries(["AAA", "DEAD", "GONE", "X1", "X2", "X3"], yf=yf, pause=0)
        self.assertEqual(got["AAA"]["days"], 30)
        self.assertEqual(got["DEAD"]["days"], 0)                    # Yahoo answered: it has no prices
        self.assertEqual(unchecked, {"GONE", "X1", "X2", "X3"})     # not answered at all: kept


class Removing(unittest.TestCase):
    def run_main(self, rows, summaries, unchecked=()):
        dict_cur, plain = mock.Mock(), mock.Mock()
        dict_cur.fetchall.return_value = rows
        plain.description = [("ticker",)]
        plain.fetchall.return_value = []
        conn = mock.Mock()
        conn.cursor.side_effect = lambda dictionary=False: dict_cur if dictionary else plain
        with mock.patch.object(rbs, "get_db", return_value=conn), \
             mock.patch.object(rbs, "history_summaries", return_value=(summaries, set(unchecked))), \
             mock.patch.object(rbs, "tables_present", return_value=set(rbs.STOCK_TABLES)), \
             mock.patch.object(rbs, "held_by_users", return_value={}), \
             mock.patch("builtins.open", mock.mock_open()):
            code = rbs.main(["--delete"], today=TODAY)
        deletes = [c for c in plain.execute.call_args_list if c.args[0].startswith("DELETE")]
        return code, deletes, conn

    def many(self, n, broken):
        rows = [{"ticker": f"T{i}", "company_name": "", "current_price": 10.0, "last_updated": NOW} for i in range(n)]
        summ = {r["ticker"]: hist(date(2026, 12, 3)) for r in rows}
        for i in range(broken):
            summ[f"T{i}"] = hist(date(2026, 9, 8))
        return rows, summ

    def test_removes_only_the_broken(self):
        rows, summ = self.many(100, 3)
        rows.append({"ticker": "GC=F", "company_name": "Gold", "current_price": None, "last_updated": None})  # never touched
        code, deletes, conn = self.run_main(rows, summ)
        self.assertEqual(code, 0)
        removed = {t for c in deletes for t in c.args[1]}
        self.assertEqual(removed, {"T0", "T1", "T2"})
        conn.commit.assert_called_once()

    def test_nothing_goes_when_too_much_couldnt_be_checked(self):
        rows, summ = self.many(100, 3)
        code, deletes, _ = self.run_main(rows, summ, unchecked=[f"T{i}" for i in range(50, 70)])
        self.assertEqual((code, deletes), (1, []))

    def test_nothing_goes_when_too_much_looks_broken(self):
        rows, summ = self.many(100, 30)
        code, deletes, _ = self.run_main(rows, summ)
        self.assertEqual((code, deletes), (1, []))


if __name__ == "__main__":
    unittest.main()
