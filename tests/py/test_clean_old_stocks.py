"""
clean_old_stocks.py removes the database's old stocks: not in tickers.py AND not updated for a week. Anything a user
holds, watches, has an alert on or wishes for is kept; only the stock-data tables are touched; without --delete
nothing changes.
"""
import os
import tempfile
import unittest
from unittest import mock

import _path  # noqa: F401
import clean_old_stocks as cos


class FakeCursor:
    def __init__(self, stale, held):
        self.stale, self.held, self.sql, self.description = stale, held, [], [("ticker",)]
        self.rowcount = 1
        self._rows = []

    def execute(self, sql, params=None):
        self.sql.append((sql, params))
        if sql.startswith("SHOW TABLES"):
            self._rows = [(t,) for t in cos.STOCK_TABLES + ["portfolio", "watchlist", "user_wishlist"]]
        elif sql.startswith("SELECT ticker FROM stocks_live"):
            self._rows = [(t,) for t in self.stale]
        elif sql.startswith("SELECT DISTINCT"):
            table = sql.split(" FROM ")[1].split()[0]
            self._rows = [(t,) for t in self.held.get(table, [])]
        elif sql.startswith("UPDATE"):                                     # a move: the old ticker is no longer held there
            table = sql.split()[1]
            self.held[table] = [params[0] if t.upper() == params[1] else t for t in self.held.get(table, [])]
            self._rows = []
        elif sql.startswith("SELECT user_id FROM portfolio"):
            self._rows = []
        elif sql.startswith("SELECT COUNT"):
            self._rows = [(len(params),)]
        else:
            self._rows = [(p,) for p in (params or [])]

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return self._rows[0]


class Cleaning(unittest.TestCase):
    def run_it(self, argv, stale, held):
        cur = FakeCursor(stale, held)
        conn = mock.Mock(cursor=lambda: cur)
        with mock.patch.object(cos, "get_db", return_value=conn), mock.patch.object(cos.tickers, "ALL_TICKERS", ["AAPL", "MSFT", "XYZ"]):
            cwd = os.getcwd()
            with tempfile.TemporaryDirectory() as d:
                os.chdir(d)
                try:
                    cos.main(argv)
                finally:
                    os.chdir(cwd)
        return cur, conn

    def deleted(self, cur):
        return sorted({p for s, ps in cur.sql if s.startswith("DELETE FROM stocks") for p in ps})

    def test_looking_changes_nothing(self):
        cur, conn = self.run_it([], ["AAON2", "CYCN"], {})
        self.assertFalse([s for s, _ in cur.sql if s.startswith("DELETE")])
        conn.commit.assert_not_called()

    def test_only_old_untracked_stocks_nobody_holds_are_removed(self):
        cur, conn = self.run_it(["--delete"], ["AAON2", "CYCN", "ATVI", "AAPL"], {"watchlist": ["atvi"]})
        self.assertEqual(self.deleted(cur), ["AAON2", "CYCN"])                # AAPL is tracked, ATVI is on a watchlist
        tables = {s.split()[2] for s, _ in cur.sql if s.startswith("DELETE")}
        self.assertTrue(tables <= set(cos.STOCK_TABLES))                       # never a user table
        conn.commit.assert_called_once()

    def test_a_wished_for_stock_is_kept(self):
        cur, _ = self.run_it(["--delete"], ["CYCN"], {"user_wishlist": ["CYCN"]})
        self.assertEqual(self.deleted(cur), [])


class Renames(unittest.TestCase):
    def test_what_counts_as_another_name(self):
        tracked = {"XYZ", "ZM", "AMAT", "KRSA", "DVN"}
        self.assertEqual(cos.renamed_to("SQ", tracked), "XYZ")                # a plain rename
        self.assertEqual(cos.renamed_to("ZOOM", tracked), "ZM")               # a name written instead of the ticker
        self.assertEqual(cos.renamed_to("AMAT2", tracked), "AMAT")            # a numbered duplicate
        self.assertIsNone(cos.renamed_to("AAON2", tracked))                   # its base isn't tracked
        for merged in cos.MERGED:                                             # different share counts: never moved
            self.assertIsNone(cos.renamed_to(merged, tracked | {v.split()[0] for v in cos.MERGED.values()}))

    def test_no_ticker_is_both_renamed_and_merged(self):
        self.assertFalse(set(cos.RENAMED) & set(cos.MERGED))


class Moving(Cleaning):
    def test_a_renamed_holding_moves_and_the_old_stock_goes(self):
        cur, _ = self.run_it(["--delete"], ["SQ", "CYCN"], {"watchlist": ["SQ"], "portfolio": ["CYCN"]})
        moves = [(s, p) for s, p in cur.sql if s.startswith("UPDATE watchlist")]
        self.assertEqual(moves[0][1][:2], ("XYZ", "SQ"))
        self.assertEqual(self.deleted(cur), ["SQ"])                           # CYCN stays: it became KRSA in a merger

    def test_looking_moves_nothing(self):
        cur, _ = self.run_it([], ["SQ"], {"watchlist": ["SQ"]})
        self.assertFalse([s for s, _ in cur.sql if s.startswith(("UPDATE", "DELETE"))])


if __name__ == "__main__":
    unittest.main()
