"""The weekday fundamentals job also refreshes the analyst rating and price target."""
import unittest
from unittest import mock

import _path  # noqa: F401
import fetch_fundamentals as ff


class AnalystTargets(unittest.TestCase):
    def test_saved_with_upside_from_the_price(self):
        cur, conn = mock.Mock(), mock.Mock()
        ff.save_analyst("AAPL", {"regularMarketPrice": 200.0},
                        {"targetMeanPrice": 250.0, "recommendationKey": "buy", "numberOfAnalystOpinions": 40}, cur, conn)
        sql, args = cur.execute.call_args[0]
        self.assertIn("stocks_analyst", sql)
        self.assertEqual(args[:5], ("AAPL", "buy", 250.0, 40, 25.0))
        conn.commit.assert_called_once()

    def test_nothing_from_yahoo_keeps_the_old_row(self):
        cur, conn = mock.Mock(), mock.Mock()
        ff.save_analyst("XYZ", {}, {}, cur, conn)
        cur.execute.assert_not_called()

    def test_a_database_error_does_not_stop_the_job(self):
        cur, conn = mock.Mock(), mock.Mock()
        cur.execute.side_effect = RuntimeError("db")
        ff.save_analyst("AAPL", {"regularMarketPrice": 0}, {"targetMeanPrice": 250.0}, cur, conn)
        conn.rollback.assert_called_once()


if __name__ == "__main__":
    unittest.main()
