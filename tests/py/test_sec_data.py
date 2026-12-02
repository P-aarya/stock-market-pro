"""
Insider deals, earnings per share and the Earnings tab no longer ask Yahoo live (Yahoo refuses the server). Insider deals
come from the SEC's Form 4 filings, each quarter's EPS from the company's SEC filings (XBRL), and the next earnings date
and EPS from our own database (filled every Monday). Failures are reported as failures, never as "no transactions".
"""
import datetime as dt
import unittest
from unittest import mock

import _path  # noqa: F401
import api
import company_info as ci
from _accounts import signed_in_client

FORM4 = b"""<?xml version="1.0"?>
<ownershipDocument>
  <schemaVersion>X0508</schemaVersion>
  <documentType>4</documentType>
  <periodOfReport>2026-10-02</periodOfReport>
  <issuer><issuerCik>0000320193</issuerCik><issuerName>Apple Inc.</issuerName><issuerTradingSymbol>AAPL</issuerTradingSymbol></issuer>
  <reportingOwner>
    <reportingOwnerId><rptOwnerCik>0001214156</rptOwnerCik><rptOwnerName>COOK TIMOTHY D</rptOwnerName></reportingOwnerId>
    <reportingOwnerRelationship><isDirector>1</isDirector><isOfficer>1</isOfficer><officerTitle>Chief Executive Officer</officerTitle></reportingOwnerRelationship>
  </reportingOwner>
  <nonDerivativeTable>
    <nonDerivativeTransaction>
      <securityTitle><value>Common Stock</value></securityTitle>
      <transactionDate><value>2026-10-01</value></transactionDate>
      <transactionCoding><transactionFormType>4</transactionFormType><transactionCode>M</transactionCode><equitySwapInvolved>0</equitySwapInvolved></transactionCoding>
      <transactionAmounts><transactionShares><value>200000</value></transactionShares><transactionPricePerShare><footnoteId id="F1"/></transactionPricePerShare>
        <transactionAcquiredDisposedCode><value>A</value></transactionAcquiredDisposedCode></transactionAmounts>
    </nonDerivativeTransaction>
    <nonDerivativeTransaction>
      <securityTitle><value>Common Stock</value></securityTitle>
      <transactionDate><value>2026-10-01</value></transactionDate>
      <transactionCoding><transactionFormType>4</transactionFormType><transactionCode>F</transactionCode></transactionCoding>
      <transactionAmounts><transactionShares><value>99000</value></transactionShares><transactionPricePerShare><value>255.45</value></transactionPricePerShare>
        <transactionAcquiredDisposedCode><value>D</value></transactionAcquiredDisposedCode></transactionAmounts>
    </nonDerivativeTransaction>
    <nonDerivativeTransaction>
      <securityTitle><value>Common Stock</value></securityTitle>
      <transactionDate><value>2026-10-02</value><footnoteId id="F2"/></transactionDate>
      <transactionCoding><transactionFormType>4</transactionFormType><transactionCode>S</transactionCode></transactionCoding>
      <transactionAmounts><transactionShares><value>50000</value></transactionShares><transactionPricePerShare><value>257.2</value><footnoteId id="F3"/></transactionPricePerShare>
        <transactionAcquiredDisposedCode><value>D</value></transactionAcquiredDisposedCode></transactionAmounts>
    </nonDerivativeTransaction>
    <nonDerivativeHolding>
      <securityTitle><value>Common Stock</value></securityTitle>
      <postTransactionAmounts><sharesOwnedFollowingTransaction><value>3280000</value></sharesOwnedFollowingTransaction></postTransactionAmounts>
    </nonDerivativeHolding>
  </nonDerivativeTable>
  <derivativeTable>
    <derivativeTransaction>
      <securityTitle><value>Restricted Stock Unit</value></securityTitle>
      <transactionDate><value>2026-10-01</value></transactionDate>
      <transactionCoding><transactionFormType>4</transactionFormType><transactionCode>M</transactionCode></transactionCoding>
      <transactionAmounts><transactionShares><value>200000</value></transactionShares><transactionPricePerShare><value>0</value></transactionPricePerShare>
        <transactionAcquiredDisposedCode><value>D</value></transactionAcquiredDisposedCode></transactionAmounts>
    </derivativeTransaction>
  </derivativeTable>
</ownershipDocument>"""

JOINT = b"""<ownershipDocument xmlns="http://www.sec.gov/edgar/ownership">
  <reportingOwner><reportingOwnerId><rptOwnerName>BIG FUND LP</rptOwnerName></reportingOwnerId>
    <reportingOwnerRelationship><isTenPercentOwner>true</isTenPercentOwner></reportingOwnerRelationship></reportingOwner>
  <reportingOwner><reportingOwnerId><rptOwnerName>BIG FUND GP LLC</rptOwnerName></reportingOwnerId>
    <reportingOwnerRelationship><isTenPercentOwner>true</isTenPercentOwner></reportingOwnerRelationship></reportingOwner>
  <nonDerivativeTable><nonDerivativeTransaction>
    <transactionDate><value>2026-11-20</value></transactionDate>
    <transactionCoding><transactionCode>P</transactionCode></transactionCoding>
    <transactionAmounts><transactionShares><value>1500.4</value></transactionShares><transactionPricePerShare><value>10</value></transactionPricePerShare></transactionAmounts>
  </nonDerivativeTransaction>
  <nonDerivativeTransaction>
    <transactionDate><value>2026-11-21</value></transactionDate>
    <transactionCoding><transactionCode>A</transactionCode></transactionCoding>
    <transactionAmounts><transactionShares><value>0</value></transactionShares></transactionAmounts>
  </nonDerivativeTransaction></nonDerivativeTable>
</ownershipDocument>"""


class Form4(unittest.TestCase):
    def test_reads_each_share_transaction(self):
        deals = ci.parse_form4(FORM4)
        self.assertEqual([(d["date"], d["type"], d["label"], d["shares"]) for d in deals],
                         [("2026-10-01", "option", "Option exercise", 200000), ("2026-10-01", "other", "Shares kept for tax", 99000),
                          ("2026-10-02", "sell", "Sold", 50000)])            # the RSU line in the derivative table isn't counted twice
        self.assertEqual((deals[0]["name"], deals[0]["role"]), ("Cook Timothy D", "Chief Executive Officer, Director"))
        self.assertIsNone(deals[0]["price"]); self.assertIsNone(deals[0]["value"])      # only a footnote: no price
        self.assertEqual((deals[2]["price"], deals[2]["value"]), (257.2, 12860000.0))

    def test_joint_owners_namespaces_and_empty_rows(self):
        deals = ci.parse_form4(JOINT)
        self.assertEqual(len(deals), 1)                                                  # 0 shares: left out
        self.assertEqual((deals[0]["name"], deals[0]["role"], deals[0]["type"], deals[0]["shares"]),
                         ("Big Fund Lp and 1 other", "10% owner", "buy", 1500))

    def test_raw_xml_address(self):
        self.assertEqual(ci._form4_document(320193, "0000320193-26-000101", "xslF345X05/wk-form4_1759.xml"),
                         "https://www.sec.gov/Archives/edgar/data/320193/000032019326000101/wk-form4_1759.xml")
        self.assertEqual(ci._form4_document(320193, "0000320193-26-000101", "doc4.xml"),
                         "https://www.sec.gov/Archives/edgar/data/320193/000032019326000101/doc4.xml")
        self.assertIsNone(ci._form4_document(320193, "0000320193-26-000101", "paper.txt"))

    def test_recent_form4s(self):
        now = dt.datetime(2026, 11, 30, tzinfo=dt.timezone.utc)
        sub = {"filings": {"recent": {"form": ["4", "10-Q", "4/A", "4", "4"], "accessionNumber": ["a1", "a2", "a3", "a4", "a5"],
                                      "primaryDocument": ["x/1.xml", "q.htm", "x/3.xml", "x/4.xml", "x/5.xml"],
                                      "filingDate": ["2026-11-02", "2026-10-30", "2026-11-03", "2024-01-01", "2026-11-25"]}}}
        self.assertEqual([a for a, _d, _f in ci.recent_form4s(sub, now=now)], ["a5", "a1"])   # newest first; no 4/A, no old ones


def response(content=b"", status=200, json=None):
    r = mock.Mock(status_code=status, content=content)
    r.json.return_value = json
    r.raise_for_status.side_effect = None if status < 400 else RuntimeError(f"HTTP {status}")
    return r


NOW = dt.datetime(2026, 11, 30, 12, tzinfo=dt.timezone.utc).timestamp()
SUB = {"filings": {"recent": {"form": ["4", "4"], "accessionNumber": ["0000320193-26-000101", "0000320193-26-000102"],
                              "primaryDocument": ["xslF345X05/a.xml", "xslF345X05/b.xml"], "filingDate": ["2026-11-25", "2026-10-03"]}}}
MAP = {"0": {"cik_str": 320193, "ticker": "AAPL", "title": "Apple Inc."}}


class InsiderDeals(unittest.TestCase):
    def setUp(self):
        for cache in (ci._insiders, ci._filings, ci._form4, ci._eps):
            cache.clear()
        ci._map.update(at=0.0, data={})
        mock.patch.object(ci, "SEC_GAP", 0).start()
        self.addCleanup(mock.patch.stopall)

    def sec(self, docs):
        def get(url, stream=False):
            if url.endswith("company_tickers.json"):
                return response(json=MAP)
            if "/submissions/" in url:
                return response(json=SUB)
            return docs(url)
        return mock.patch.object(ci, "_sec_get", side_effect=get).start()

    def test_deals_from_the_sec_newest_first(self):
        self.sec(lambda url: response(FORM4 if url.endswith("/a.xml") else JOINT))
        d = ci.insider_deals("aapl", now=NOW)
        self.assertEqual([x["date"] for x in d["deals"]], ["2026-11-20", "2026-10-02", "2026-10-01", "2026-10-01"])
        self.assertNotIn("error", d); self.assertNotIn("note", d)

    def test_kept_for_an_hour(self):
        calls = self.sec(lambda url: response(FORM4))
        ci.insider_deals("AAPL", now=NOW); n = calls.call_count
        ci.insider_deals("AAPL", now=NOW + 60)
        self.assertEqual(calls.call_count, n)

    def test_one_unreadable_filing_is_said(self):
        self.sec(lambda url: response(FORM4) if url.endswith("/a.xml") else response(status=503))
        d = ci.insider_deals("AAPL", now=NOW)
        self.assertEqual(len(d["deals"]), 3)
        self.assertIn("1 filing couldn't be read", d["note"])

    def test_the_sec_failing_is_an_error_not_no_deals(self):
        self.sec(lambda url: response(status=503))
        self.assertIn("couldn't be loaded", ci.insider_deals("AAPL", now=NOW)["error"])
        with mock.patch.object(ci, "_sec_get", side_effect=OSError("down")):
            ci._map.update(at=0.0, data={})
            self.assertIn("couldn't be loaded", ci.insider_deals("MSFT", now=NOW)["error"])

    def test_a_stock_the_sec_doesnt_have(self):
        self.sec(lambda url: response(FORM4))
        d = ci.insider_deals("TSM-FOREIGN", now=NOW)
        self.assertEqual(d["deals"], [])
        self.assertIn("only companies that report to the US SEC", d["note"])

    def test_at_most_form4_max_filings_are_read(self):
        mock.patch.object(ci, "FORM4_MAX", 1).start()
        calls = self.sec(lambda url: response(FORM4))
        d = ci.insider_deals("AAPL", now=NOW)
        self.assertEqual(sum(1 for c in calls.call_args_list if c.args[0].endswith(".xml")), 1)
        self.assertIn("latest 1 of 2", d["note"])


class SecPace(unittest.TestCase):
    def test_requests_are_spaced(self):
        ci._sec_pace["next"] = 0.0
        slept = []
        with mock.patch.object(ci.requests, "get"), mock.patch.object(ci.time, "sleep", side_effect=slept.append), \
                mock.patch.object(ci.time, "monotonic", return_value=1000.0):
            for _ in range(3):
                ci._sec_get("https://data.sec.gov/x")
        self.assertEqual([round(s, 3) for s in slept], [ci.SEC_GAP, 2 * ci.SEC_GAP])      # 8 a second at most (the SEC allows 10)


def fact(start, end, val, filed, form="10-Q"):
    return {"start": start, "end": end, "val": val, "filed": filed, "form": form, "accn": "x", "fy": 2026, "fp": "Q1"}


FACTS = [
    fact("2024-09-29", "2024-12-28", 2.40, "2025-01-31"),
    fact("2024-12-29", "2025-03-29", 1.65, "2025-05-02"),
    fact("2024-12-29", "2025-03-29", 1.64, "2026-05-01"),      # restated a year later: the newest filing wins
    fact("2025-03-30", "2025-06-28", 1.57, "2025-08-01"),
    fact("2024-09-29", "2025-06-28", 5.61, "2025-08-01"),      # nine months: ignored
    fact("2024-09-29", "2025-09-27", 7.46, "2025-10-31", "10-K"),   # the year: Q4 = 7.46 - 2.40 - 1.64 - 1.57 = 1.85
    fact("2025-09-28", "2025-12-27", 2.84, "2026-01-30"),
    fact("2025-12-28", "2026-03-28", 1.85, "2026-05-01"),
]


class Eps(unittest.TestCase):
    def test_quarters_newest_first_with_a_worked_out_fourth_quarter(self):
        q = ci.parse_eps(FACTS)
        self.assertEqual([(x["end"], x["eps"], x["derived"]) for x in q],
                         [("2026-03-28", 1.85, False), ("2025-12-27", 2.84, False), ("2025-09-27", 1.85, True),
                          ("2025-06-28", 1.57, False), ("2025-03-29", 1.64, False), ("2024-12-28", 2.40, False)])
        self.assertEqual(q[0]["yoy_pct"], 12.8)          # 1.85 vs 1.64 a year earlier
        self.assertEqual(q[1]["yoy_pct"], 18.3)          # 2.84 vs 2.40
        self.assertIsNone(q[3]["yoy_pct"])

    def test_a_reported_fourth_quarter_is_used_as_it_is(self):
        q = ci.parse_eps(FACTS + [fact("2025-06-29", "2025-09-27", 1.84, "2025-10-31", "10-K")])
        self.assertEqual([(x["eps"], x["derived"]) for x in q if x["end"] == "2025-09-27"], [(1.84, False)])

    def test_diluted_then_basic_and_not_found(self):
        for cache in (ci._eps,):
            cache.clear()
        ci._map.update(at=0.0, data={})
        seen = []

        def get(url, stream=False):
            seen.append(url.rsplit("/", 1)[-1])
            if url.endswith("company_tickers.json"):
                return response(json=MAP)
            if "Diluted" in url:
                return response(status=404)
            return response(json={"units": {"USD/shares": FACTS}})
        with mock.patch.object(ci, "_sec_get", side_effect=get), mock.patch.object(ci, "SEC_GAP", 0):
            d = ci.eps_history("AAPL", now=NOW, count=2)
            self.assertEqual((d["found"], len(d["quarters"])), (True, 2))
            self.assertEqual(seen[-2:], ["EarningsPerShareDiluted.json", "EarningsPerShareBasic.json"])
            self.assertFalse(ci.eps_history("NOPE", now=NOW)["found"])
        with mock.patch.object(ci, "_sec_get", side_effect=OSError("down")):
            ci._eps.clear(); ci._map.update(at=0.0, data={})
            self.assertIn("couldn't be loaded", ci.eps_history("AAPL", now=NOW)["error"])


class EarningsTab(unittest.TestCase):
    def tearDown(self):
        mock.patch.stopall()

    def test_from_our_database_and_the_sec_without_asking_yahoo(self):
        mock.patch.object(api.yf, "Ticker", side_effect=AssertionError("Yahoo must not be asked")).start()
        mock.patch.object(api, "query", return_value=[{"next_earnings_date": "2099-01-29", "eps_estimate": 8.1, "eps_actual": 7.46,
                                                       "last_updated": "2026-11-30 05:12:00"}]).start()
        mock.patch.object(api.company_info, "eps_history", return_value={"found": True, "quarters": [{"end": "2025-09-27", "eps": 1.85}]}).start()
        d = signed_in_client(5).get("/api/earnings/aapl").json()
        self.assertEqual((d["next_earnings_date"], d["date_passed"], d["eps_estimate"], d["eps_actual"], d["updated"]),
                         ("2099-01-29", False, 8.1, 7.46, "2026-11-30"))
        self.assertEqual(d["eps_history"][0]["eps"], 1.85)

    def test_a_past_date_and_no_row(self):
        mock.patch.object(api.company_info, "eps_history", return_value={"found": False, "quarters": []}).start()
        with mock.patch.object(api, "query", return_value=[{"next_earnings_date": "2026-10-30", "eps_estimate": None, "eps_actual": None, "last_updated": None}]):
            self.assertTrue(signed_in_client(5).get("/api/earnings/AAPL").json()["date_passed"])
        with mock.patch.object(api, "query", return_value=[]):
            d = signed_in_client(5).get("/api/earnings/ZZZ").json()
            self.assertEqual((d["next_earnings_date"], d["eps_found"]), (None, False))

    def test_quarterly_eps_comes_from_the_sec(self):
        import pandas as pd
        cols = [pd.Timestamp("2025-09-30"), pd.Timestamp("2025-06-30")]
        stmt = pd.DataFrame({cols[0]: [102.5e9, 27.5e9], cols[1]: [94.0e9, 23.4e9]}, index=["Total Revenue", "Net Income"])
        fake = mock.Mock(quarterly_income_stmt=stmt)
        type(fake).earnings_history = mock.PropertyMock(side_effect=AssertionError("Yahoo's earnings history must not be asked"))
        mock.patch.object(api.yf, "Ticker", return_value=fake).start()
        mock.patch.object(api.company_info, "eps_history", return_value={"found": True, "quarters": [
            {"end": "2025-09-27", "eps": 1.85, "derived": True}, {"end": "2025-06-28", "eps": 1.57, "derived": False}]}).start()
        rows = signed_in_client(5).get("/api/stocks/AAPL/quarterly").json()
        self.assertEqual([(r["eps_actual"], r["eps_derived"]) for r in rows], [(1.85, True), (1.57, False)])
        self.assertIsNone(rows[0]["eps_estimate"])


class WhatIsKeptOfAFilingList(unittest.TestCase):
    """The SEC's list is cut down before it is kept in memory, without changing anything the popup shows."""
    FORMS = ["424B2", "4", "10-K", "FWP", "8-K", "DEF 14A", "424B2", "6-K", "10-Q", "4/A", "20-F"]

    def full(self):
        n = len(self.FORMS)
        rec = {"form": self.FORMS, "accessionNumber": [f"0000000001-26-{i:06d}" for i in range(n)], "primaryDocument": [f"d{i}.htm" for i in range(n)],
               "filingDate": [f"2026-11-{20 - i:02d}" for i in range(n)], "reportDate": ["2025-12-31"] * n, "items": ["2.02,9.01"] * n,
               "size": [12345] * n, "primaryDocDescription": ["x" * 80] * n, "fileNumber": ["333-1"] * n}
        return {"cik": "1", "name": "Big Bank", "addresses": {"a": 1}, "filings": {"recent": rec, "files": [{"name": "older.json"}]}}

    def test_the_popup_gets_exactly_the_same_lists(self):
        now = dt.datetime(2026, 11, 30, tzinfo=dt.timezone.utc)
        slim = ci.slim_submissions(self.full())
        self.assertEqual(ci.parse_filings(slim, 1, now=now), ci.parse_filings(self.full(), 1, now=now))
        self.assertEqual(ci.recent_form4s(slim, now=now), ci.recent_form4s(self.full(), now=now))

    def test_only_the_forms_and_columns_that_are_read_are_kept(self):
        rec = ci.slim_submissions(self.full())["filings"]["recent"]
        self.assertEqual(rec["form"], ["4", "10-K", "8-K", "DEF 14A", "6-K", "20-F"])
        self.assertEqual(set(rec), set(ci.KEPT_COLUMNS))
        self.assertTrue(all(len(column) == 6 for column in rec.values()))

    def test_odd_or_empty_answers_are_not_a_problem(self):
        for odd in (None, {}, {"filings": None}, {"filings": {"recent": {}}}):
            self.assertEqual(ci.slim_submissions(odd), {"filings": {"recent": {}}}, odd)
        short = {"filings": {"recent": {"form": ["4", "4"], "accessionNumber": ["a1"], "primaryDocument": ["a.xml", "b.xml"], "filingDate": ["2026-11-01", "2026-11-02"]}}}
        self.assertEqual(len(ci.recent_form4s(ci.slim_submissions(short), now=dt.datetime(2026, 11, 30, tzinfo=dt.timezone.utc))), 1)


if __name__ == "__main__":
    unittest.main()
