"""
The stock window's Company section, from Nasdaq's public data now that Yahoo's company details refuse the server:
what the company does, who owns it and its yearly figures (company_profile.py), the route that puts them together with
our own database, and the quarterly results falling back to Nasdaq when Yahoo gives nothing.
"""
import os
import unittest
from unittest import mock

import _path  # noqa: F401
import api
import company_profile as cp
from _accounts import signed_in_client

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

PROFILE = {"CompanyName": {"label": "Company Name", "value": "The Kraft Heinz Company"},
           "Address": {"value": "THREE LAKES DRIVE, NORTHFIELD, Illinois, 60093, United States of America"},
           "Phone": {"value": "8476462000"}, "Industry": {"value": "Packaged Foods"}, "Sector": {"value": "Consumer Non-Durables"},
           "CompanyUrl": {"value": "www.kraftheinzcompany.com"},
           "CompanyDescription": {"value": "For 150 years, we have produced some of the world's most beloved products at The\r\nKraft "
                                           "Heinz Company (Nasdaq: KHC).\r\nBefore the 2015 Merger, Heinz was controlled by Berkshire\r\n"
                                           "Hathaway Inc.&nbsp;&nbsp;... <a href=\"http://secfilings.nasdaq.com/x.html\" target=\"_blank\">More</a> ...&nbsp;&nbsp;\r\n"},
           "KeyExecutives": {"value": [{"name": "Flavio Torres", "title": "Head-Global Operations"},
                                       {"name": "Miguel Patricio", "title": "Chief Executive Officer"}]}}

HOLDERS = {"ownershipSummary": {"SharesOutstandingPCT": {"value": "76.55%"}, "ShareoutstandingTotal": {"value": "14,594"},
                                "TotalHoldingsValue": {"value": "$3,761,073"}},
           "activePositions": {"rows": [{"positions": "Increased Positions", "holders": "2,854", "shares": "323,399,563"},
                                        {"positions": "Decreased Positions", "holders": "3,172", "shares": "237,792,808"}]},
           "newSoldOutPositions": {"rows": [{"positions": "New Positions", "holders": "188", "shares": "33,138,036"}]},
           "holdingsTransactions": {"totalRecords": "6,245", "table": {"rows": [
               {"ownerName": "Blackrock Inc.", "date": "6/30/2026", "sharesHeld": "1,100,000,000", "sharesChange": "(2,000,000)",
                "sharesChangePCT": "-0.18%", "marketValue": "$370,000,000"},
               {"ownerName": "Vanguard Group Inc", "date": "6/30/2026", "sharesHeld": "1,426,283,914", "sharesChange": "26,856,752",
                "sharesChangePCT": "1.919%", "marketValue": "$480,187,005"}]}}}

FINANCIALS = {
    "incomeStatementTable": {"headers": {"value1": "Period Ending:", "value2": "1/25/2026", "value3": "1/26/2025"},
                             "rows": [{"value1": "Total Revenue", "value2": "$215,938,000", "value3": "$130,497,000"},
                                      {"value1": "Gross Profit", "value2": "$150,313,000", "value3": "$89,605,000"},
                                      {"value1": "Operating Income", "value2": "($1,000)", "value3": "$81,453,000"},
                                      {"value1": "Net Income", "value2": "$120,067,000", "value3": "$72,880,000"},
                                      {"value1": "Net Income", "value2": "$1", "value3": "$1"}]},
    "balanceSheetTable": {"headers": {"value1": "Period Ending:", "value2": "1/25/2026", "value3": "1/26/2025"},
                          "rows": [{"value1": "Total Assets", "value2": "$206,803,000", "value3": "$111,601,000"},
                                   {"value1": "Short-Term Debt / Current Portion of Long-Term Debt", "value2": "$1,000", "value3": "--"},
                                   {"value1": "Long-Term Debt", "value2": "$8,463,000", "value3": "$8,459,000"},
                                   {"value1": "Cash and Cash Equivalents", "value2": "$10,605,000", "value3": "$8,589,000"}]}}


class Reading(unittest.TestCase):
    def test_numbers(self):
        self.assertEqual(cp.number("$1,234"), 1234.0)
        self.assertEqual(cp.number("(1,234)"), -1234.0)
        self.assertEqual(cp.number("1.919%"), 1.919)
        for empty in (None, "--", "N/A", ""):
            self.assertIsNone(cp.number(empty))

    def test_profile(self):
        p = cp.parse_profile(PROFILE)
        self.assertEqual(p["ceo"], "Miguel Patricio")
        self.assertEqual(p["website"], "https://www.kraftheinzcompany.com")
        self.assertEqual(p["address"], "Three Lakes Drive, Northfield, Illinois, 60093, United States of America")
        self.assertTrue(p["description"].startswith("For 150 years, we have produced"))
        for left_over in ("<a", "More", "&nbsp;", "\r", "  "):
            self.assertNotIn(left_over, p["description"])
        self.assertTrue(p["description"].endswith("Hathaway Inc."))
        self.assertIsNone(cp.parse_profile({}))

    def test_a_website_that_isnt_one_is_dropped(self):
        bad = dict(PROFILE, CompanyUrl={"value": "javascript:alert(1)"})
        self.assertIsNone(cp.parse_profile(bad)["website"])

    def test_holders(self):
        h = cp.parse_holders(HOLDERS)
        self.assertAlmostEqual(h["institution_pct"], 0.7655)
        self.assertEqual(h["shares_outstanding"], 14594e6)                  # Nasdaq writes millions
        self.assertEqual(h["holdings_value"], 3761073e6)
        self.assertEqual(h["holders_count"], 6245)
        top = h["top_holders"][0]
        self.assertEqual(top["name"], "Vanguard Group Inc")                  # biggest first
        self.assertEqual(top["value"], 480187005 * 1000)                     # each holder's value in thousands
        self.assertAlmostEqual(top["pct_held"], 1426283914 / 14594e6)
        self.assertEqual(top["date"], "2026-06-30")
        self.assertEqual(h["top_holders"][1]["change"], -2000000)
        self.assertEqual(h["positions"]["New Positions"]["holders"], 188)
        self.assertEqual(h["as_of"], "2026-06-30")
        self.assertIsNone(cp.parse_holders({"ownershipSummary": None, "holdingsTransactions": None}))

    def test_financials(self):
        years = cp.parse_financials(FINANCIALS)
        self.assertEqual([y["period_ending"] for y in years], ["2026-01-25", "2025-01-26"])
        y = years[0]
        self.assertEqual(y["revenue"], 215938000 * 1000)                     # thousands of dollars
        self.assertEqual(y["operating_income"], -1000 * 1000)
        self.assertEqual(y["net_income"], 120067000 * 1000)                  # the first "Net Income" row
        self.assertEqual(y["total_debt"], (1000 + 8463000) * 1000)
        self.assertEqual(years[1]["total_debt"], 8459000 * 1000)             # "--" counts as nothing
        self.assertIsNone(cp.parse_financials({}))


class Store(unittest.TestCase):
    def setUp(self):
        for s in cp._stores.values():
            s.clear()

    def answer(self, data):
        return mock.Mock(json=lambda: {"data": data}, raise_for_status=lambda: None)

    def test_asked_once_then_kept(self):
        with mock.patch.object(cp.requests, "get", return_value=self.answer(PROFILE)) as get:
            cp.profile("KHC"); cp.profile("KHC")
        self.assertEqual(get.call_count, 1)
        self.assertIn("company/KHC/company-profile", get.call_args[0][0])

    def test_a_failure_is_asked_again_only_after_a_while(self):
        with mock.patch.object(cp.requests, "get", side_effect=OSError("down")) as get:
            self.assertIsNone(cp._get("holders", "KHC", "institutional-holdings", None, 100, cp.parse_holders, now=1000))
            cp._get("holders", "KHC", "institutional-holdings", None, 100, cp.parse_holders, now=1000 + 60)
            self.assertEqual(get.call_count, 1)
            cp._get("holders", "KHC", "institutional-holdings", None, 100, cp.parse_holders, now=1000 + cp.FAILED_TTL + 1)
            self.assertEqual(get.call_count, 2)

    def test_yearly_and_quarterly_are_kept_apart_and_the_address_is_right(self):
        with mock.patch.object(cp.requests, "get", return_value=self.answer(FINANCIALS)) as get:
            cp.financials("BRK-B"); cp.financials("BRK-B", quarterly=True)
        self.assertEqual(get.call_count, 2)
        self.assertIn("company/BRK.B/financials", get.call_args[0][0])        # Nasdaq writes BRK.B
        self.assertEqual([c.kwargs["params"]["frequency"] for c in get.call_args_list], [1, 2])

    def test_the_stores_are_size_limited(self):
        with mock.patch.object(cp.requests, "get", return_value=self.answer(PROFILE)):
            for i in range(cp.MOST + 20):
                cp._get("profile", f"T{i}", "company-profile", None, 100, cp.parse_profile, now=1000 + i)
        self.assertLessEqual(len(cp._stores["profile"]), cp.MOST)


class Route(unittest.TestCase):
    def tearDown(self):
        mock.patch.stopall()

    def test_the_company_section(self):
        mock.patch.object(api, "query", return_value=[{"company_name": "Kraft Heinz", "sector": "Consumer Staples", "industry": "Foods",
                                                       "market_cap": 3e10, "insider_ownership": 0.1, "institutional_ownership": 0.5}]).start()
        mock.patch.object(api.company_profile, "profile", return_value=cp.parse_profile(PROFILE)).start()
        mock.patch.object(api.company_profile, "holders", return_value=cp.parse_holders(HOLDERS)).start()
        mock.patch.object(api.company_profile, "financials", return_value=cp.parse_financials(FINANCIALS)).start()
        mock.patch.object(api.yf, "Ticker", side_effect=AssertionError("Yahoo is not asked")).start()
        d = signed_in_client(5).get("/api/stocks/khc/company").json()
        self.assertEqual((d["ticker"], d["company_name"], d["sector"]), ("KHC", "Kraft Heinz", "Consumer Staples"))   # ours first
        self.assertEqual(d["ceo"], "Miguel Patricio")
        self.assertAlmostEqual(d["institution_pct"], 0.7655)                  # Nasdaq's, newer than ours
        self.assertAlmostEqual(d["public_float_pct"], 1 - 0.7655 - 0.1)
        self.assertEqual(d["revenue"], 215938000 * 1000)
        self.assertEqual(d["fiscal_year_end"], "2026-01-25")
        self.assertEqual(len(d["top_holders"]), 2)
        self.assertTrue(d["has_data"])
        bs = d["balance_sheet_years"]                                       # the Financials section's balance sheet
        self.assertEqual([y["year"] for y in bs], ["2026", "2025"])
        self.assertEqual(bs[0]["total_assets"], 206803000 * 1000)
        self.assertEqual(bs[1]["total_debt"], 8459000 * 1000)

    def test_nothing_known(self):
        mock.patch.object(api, "query", return_value=[]).start()
        for f in ("profile", "holders", "financials"):
            mock.patch.object(api.company_profile, f, return_value=None).start()
        d = signed_in_client(5).get("/api/stocks/ZZZ/company").json()
        self.assertFalse(d["has_data"])
        self.assertEqual(signed_in_client(5).get("/api/stocks/a%20b/company").status_code, 400)

    def test_quarterly_results_come_from_nasdaq_when_yahoo_gives_nothing(self):
        mock.patch.object(api.yf, "Ticker", side_effect=RuntimeError("401 Invalid Crumb")).start()
        mock.patch.object(api.company_profile, "financials", return_value=cp.parse_financials(FINANCIALS)).start()
        mock.patch.object(api.company_info, "eps_history", return_value={"quarters": [{"end": "2026-01-25", "eps": 4.9, "derived": False}]}).start()
        rows = signed_in_client(5).get("/api/stocks/NVDA/quarterly").json()
        self.assertEqual([r["quarter"] for r in rows], ["Q1 2026", "Q1 2025"])
        self.assertEqual(rows[0]["revenue"], 215938000 * 1000)
        self.assertEqual(rows[0]["eps_actual"], 4.9)


class ThePage(unittest.TestCase):
    def test_the_section_is_drawn_safely(self):
        with open(os.path.join(ROOT, "dashboard.html"), encoding="utf-8") as f:
            html = f.read()
        block = html[html.index("async function loadCompanyTab(){"):html.index("function coReadMore(")]
        self.assertIn("const e=v=>escapeHtml(String(v));", block)
        self.assertNotIn("${d.description", block)                          # never put into the page as it came
        self.assertIn("Company details aren\\'t available for this stock right now.", block)
        self.assertIn('rel="noopener noreferrer"', block)


if __name__ == "__main__":
    unittest.main()
