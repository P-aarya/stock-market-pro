"""The Financials tab's statements: Yahoo's numbers, the current year, the reserves and debt to equity."""
import unittest
from datetime import date, datetime, timezone
from unittest import mock

import pandas as pd

import _path  # noqa: F401
import statements as st


def frame(cols):
    """{date: {key: value}} -> a DataFrame shaped like yfinance's (rows: keys, columns: dates)."""
    return pd.DataFrame({pd.Timestamp(d): v for d, v in cols.items()})


YEARS = {date(2025, 12, 31): {"TotalRevenue": 3.9e9, "CostOfRevenue": 0.7e9, "GrossProfit": 3.2e9, "OperatingIncome": 0.9e9,
                              "NetIncomeCommonStockholders": 1.6e9, "NetIncome": 1.6e9, "BasicEPS": 0.69, "EBITDA": 1.0e9},
         date(2024, 12, 31): {"TotalRevenue": 2.9e9, "OperatingIncome": 0.3e9, "NetIncomeCommonStockholders": 0.46e9, "BasicEPS": 0.21}}
TTM = {date(2026, 9, 30): {"TotalRevenue": 4.4e9, "OperatingIncome": 1.3e9, "NetIncomeCommonStockholders": 1.9e9, "BasicEPS": 0.8}}
BALANCE = {date(2025, 12, 31): {"TotalAssets": 8.9e9, "TotalLiabilitiesNetMinorityInterest": 1.6e9, "TotalEquityGrossMinorityInterest": 7.3e9,
                                "StockholdersEquity": 7.2e9, "RetainedEarnings": -4.1e9, "GainsLossesNotAffectingRetainedEarnings": 0.02e9,
                                "TotalDebt": 0.24e9, "CapitalStock": 11.2e9}}


class FakeTicker:
    def __init__(self, t):
        pass

    def get_income_stmt(self, freq):
        return frame(TTM if freq == "trailing" else YEARS)

    def get_balance_sheet(self, freq):
        return frame(BALANCE)

    def get_cash_flow(self, freq):
        return frame({})


class Statements(unittest.TestCase):
    def setUp(self):
        st._cache.clear()
        for p in (mock.patch("yfinance.Ticker", FakeTicker), mock.patch.object(st, "_ask_again", return_value={})):   # never the real Yahoo
            p.start()
        self.addCleanup(mock.patch.stopall)

    def test_the_current_year_comes_first_named_by_its_year(self):
        d = st.get("PLTR", "income", "annual")
        self.assertEqual(d["source"], "Yahoo Finance")
        self.assertEqual([c["label"] for c in d["columns"]], ["2026", "12/31/2025", "12/31/2024"])
        self.assertEqual(d["columns"][0]["sub"], "12 months to 30 Sep 2026")
        rev = next(r for r in d["rows"] if r["key"] == "TotalRevenue")
        self.assertEqual(rev["values"], [4.4e9, 3.9e9, 2.9e9])                       # Yahoo's numbers, untouched
        self.assertEqual(next(r for r in d["rows"] if r["key"] == "BasicEPS")["kind"], "per_share")
        self.assertNotIn("TaxProvision", [r["key"] for r in d["rows"]])            # rows without numbers are left out

    def test_no_current_column_when_it_is_the_latest_year_itself(self):
        with mock.patch.dict(TTM, clear=True):
            TTM[date(2025, 12, 31)] = {"TotalRevenue": 3.9e9}
            d = st.get("PLTR", "income", "annual")
        self.assertEqual(d["columns"][0]["label"], "12/31/2025")

    def test_the_balance_sheet_shows_reserves_and_debt_to_equity(self):
        d = st.get("PLTR", "balance", "annual")
        rows = {r["key"]: r for r in d["rows"]}
        self.assertEqual(rows["RetainedEarnings"]["level"], 0)
        self.assertIn("reserves", rows["RetainedEarnings"]["label"])
        self.assertIn("GainsLossesNotAffectingRetainedEarnings", rows)
        self.assertEqual(rows["DebtToEquity"]["values"], [round(0.24 / 7.2, 4)])
        self.assertEqual(rows["DebtToEquity"]["kind"], "ratio")
        self.assertFalse(any(c["current"] for c in d["columns"]))                   # the latest quarter is the year end itself here

    def test_a_detail_row_without_its_main_row_stands_on_its_own(self):
        d = st.build("X", "income", "quarterly", {date(2026, 9, 30): {"OperatingIncome": 1.0, "NetIncome": 2.0}}, {}, "Yahoo Finance")
        self.assertEqual({r["key"]: r["level"] for r in d["rows"]}, {"OperatingIncome": 0, "NetIncome": 0})

    def test_four_years_like_yahoo_and_an_almost_empty_fifth_year_is_left_out(self):
        years = {date(y, 1, 31): {"TotalRevenue": y * 1.0, "CostOfRevenue": 1.0, "GrossProfit": 2.0, "OperatingIncome": 3.0} for y in range(2022, 2027)}
        years[date(2021, 1, 31)] = {"TreasuryStock": 0.0}
        d = st.build("NVDA", "income", "annual", years, {}, "Yahoo Finance")
        self.assertEqual([c["label"] for c in d["columns"]], ["1/31/2026", "1/31/2025", "1/31/2024", "1/31/2023"])
        sparse = {date(2026, 1, 31): years[date(2026, 1, 31)], date(2022, 1, 31): {"TreasuryStock": 0.0}}
        self.assertEqual(len(st.build("NVDA", "income", "annual", sparse, {}, "Yahoo Finance")["columns"]), 1)

    def test_nothing_is_worked_out_a_total_yahoo_doesnt_send_stays_empty(self):
        inc = st.build("NVDA", "income", "annual", {date(2026, 1, 31): {"GrossProfit": 150.0, "CostOfRevenue": 50.0, "OperatingIncome": 1.0}}, {}, "Y")
        self.assertNotIn("TotalRevenue", [r["key"] for r in inc["rows"]])
        bal = st.build("NVDA", "balance", "annual", {date(2026, 1, 31): {"TotalAssets": 206.8, "TotalEquityGrossMinorityInterest": 157.29,
                                                                          "CurrentLiabilities": 32.16}}, {}, "Y")
        self.assertNotIn("TotalLiabilitiesNetMinorityInterest", [r["key"] for r in bal["rows"]])

    def test_a_total_yahoo_left_out_is_asked_for_again(self):
        with mock.patch.object(st, "_ask_again", return_value={date(2025, 12, 31): {"TotalRevenue": 9.9e9}}) as again:
            d = st.get("NVDA", "income", "quarterly")                                # Yahoo sent the total: nothing asked again
        rev = next(r for r in d["rows"] if r["key"] == "TotalRevenue")
        self.assertEqual(rev["values"][0], 3.9e9)                                      # Yahoo's own number is never replaced
        again.assert_not_called()
        with mock.patch.dict(YEARS[date(2025, 12, 31)]), mock.patch.dict(YEARS[date(2024, 12, 31)]):
            del YEARS[date(2025, 12, 31)]["TotalRevenue"]; del YEARS[date(2024, 12, 31)]["TotalRevenue"]
            st._cache.clear()
            with mock.patch.object(st, "_ask_again", return_value={date(2025, 12, 31): {"TotalRevenue": 9.9e9}}) as again:
                d = st.get("NVDA", "income", "quarterly")
            again.assert_called()
        self.assertEqual(next(r for r in d["rows"] if r["key"] == "TotalRevenue")["values"][0], 9.9e9)

    def test_the_yearly_balance_sheet_has_no_current_column_like_yahoo(self):
        q = {date(2026, 9, 30): dict(BALANCE[date(2025, 12, 31)], TotalAssets=9.6e9)}
        d = st.build("PLTR", "balance", "annual", BALANCE, q, "Yahoo Finance")
        self.assertEqual([c["label"] for c in d["columns"]], ["12/31/2025"])
        self.assertEqual(next(r for r in d["rows"] if r["key"] == "TotalAssets")["values"], [8.9e9])

    def test_total_revenue_comes_from_yahoos_details_feed_when_the_statements_leave_it_out(self):
        ts = lambda d: int(datetime(d.year, d.month, d.day, tzinfo=timezone.utc).timestamp())
        answer = {"quoteSummary": {"result": [{
            "incomeStatementHistory": {"incomeStatementHistory": [
                {"endDate": {"raw": ts(date(2025, 12, 31))}, "totalRevenue": {"raw": 3.9e9}},
                {"endDate": {"raw": ts(date(2024, 12, 31))}, "totalRevenue": {"raw": 2.87e9}}]},
            "financialData": {"totalRevenue": {"raw": 4.4e9}}}]}}
        without = {d: {k: v for k, v in vals.items() if k != "TotalRevenue"} for d, vals in YEARS.items()}
        ttm = {d: {k: v for k, v in vals.items() if k != "TotalRevenue"} for d, vals in TTM.items()}
        with mock.patch.dict(YEARS, without, clear=True), mock.patch.dict(TTM, ttm, clear=True), \
                mock.patch("yfinance.data.YfData.get_raw_json", return_value=answer) as asked:
            d = st.get("NVDA", "income", "annual")
        self.assertIn("incomeStatementHistory", asked.call_args.kwargs["params"]["modules"])
        rev = next(r for r in d["rows"] if r["key"] == "TotalRevenue")
        self.assertEqual(rev["values"], [4.4e9, 3.9e9, 2.87e9])                     # Yahoo's own figures, by date

    def test_when_yahoos_statements_have_revenue_the_details_feed_is_not_asked(self):
        with mock.patch("yfinance.data.YfData.get_raw_json") as asked:
            st.get("PLTR", "income", "annual")
        asked.assert_not_called()

    def test_if_the_details_feed_fails_revenue_stays_empty(self):
        without = {d: {k: v for k, v in vals.items() if k != "TotalRevenue"} for d, vals in YEARS.items()}
        ttm = {d: {k: v for k, v in vals.items() if k != "TotalRevenue"} for d, vals in TTM.items()}
        with mock.patch.dict(YEARS, without, clear=True), mock.patch.dict(TTM, ttm, clear=True), \
                mock.patch("yfinance.data.YfData.get_raw_json", side_effect=RuntimeError("429")):
            d = st.get("NVDA", "income", "annual")
        self.assertNotIn("TotalRevenue", [r["key"] for r in d["rows"]])

    def test_quarterly_has_no_current_column(self):
        d = st.get("PLTR", "income", "quarterly")
        self.assertFalse(any(c["current"] for c in d["columns"]))

    def test_nasdaq_when_yahoo_has_nothing(self):
        class Empty(FakeTicker):
            def get_income_stmt(self, freq):
                return pd.DataFrame()
        rec = [{"period_ending": "2025-12-31", "revenue": 3.9e9, "net_income": 1.6e9}]
        with mock.patch("yfinance.Ticker", Empty), mock.patch("company_profile.financials", return_value=rec):
            d = st.get("ABC", "income", "annual")
        self.assertEqual(d["source"], "Nasdaq")
        self.assertEqual({r["key"] for r in d["rows"]}, {"TotalRevenue", "NetIncomeCommonStockholders"})

    def test_answers_are_kept_for_a_while(self):
        calls = []
        real = st.yahoo
        with mock.patch.object(st, "yahoo", lambda *a: calls.append(a) or real(*a)):
            st.get("PLTR", "income", "annual", now=1000)
            st.get("PLTR", "income", "annual", now=1000 + 60)
            st.get("PLTR", "income", "annual", now=1000 + st.CACHE_SECONDS + 1)
        self.assertEqual(len(calls), 2)

    def test_wrong_choices_are_refused(self):
        with self.assertRaises(st.StatementError):
            st.get("PLTR", "monthly", "annual")
        with self.assertRaises(st.StatementError):
            st.get("PLTR", "income", "monthly")


if __name__ == "__main__":
    unittest.main()
