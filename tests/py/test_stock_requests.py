"""Stock requests (stock_requests.py): people ask for stocks that aren't on Aymetrix, the server checks them at once, an
administrator adds the ones that pass and everyone who asked gets a bell notification. No database and no internet: the
store, Yahoo and the loader are stand-ins, and background jobs run straight away."""
import json
import unittest
from datetime import datetime, timedelta
from unittest import mock

import pandas as pd

import _path  # noqa: F401
from _accounts import AccountsTestCase, signed_in_client
import api
import stock_requests as sr
import tiers

NOW = 1_800_000_000                     # seconds; the store and the rules only compare these
TODAY = datetime(2027, 1, 15)


class FakeStore:
    def __init__(self):
        self.rows, self.users, self.log, self.live = {}, [], [], set()

    def get(self, t):
        r = self.rows.get(t)
        return dict(r) if r else None

    def create(self, row):
        if row["ticker"] in self.rows:
            return False
        base = {c.strip(): None for c in sr._ROW_COLS.split(",")}
        base.update(note="", checks=None)
        base.update(row)
        self.rows[row["ticker"]] = base
        return True

    def update(self, t, only_if_status=None, **f):
        r = self.rows.get(t)
        if not r or (only_if_status and r["status"] not in only_if_status):
            return 0
        r.update({k: v for k, v in f.items() if k in sr._UPDATABLE})
        return 1

    def interest(self, t, uid):
        u = next((u for u in self.users if u["ticker"] == t and u["user_id"] == uid), None)
        return dict(u) if u else None

    def add_interest(self, t, uid, how, now):
        if self.interest(t, uid):
            return False
        self.users.append({"ticker": t, "user_id": uid, "how": how, "created_at": now, "notified_at": None})
        return True

    def set_how(self, t, uid, how):
        for u in self.users:
            if u["ticker"] == t and u["user_id"] == uid:
                u["how"] = how
        return 1

    def started_since(self, uid, since):
        return sorted(u["created_at"] for u in self.users if u["user_id"] == uid and u["created_at"] >= since)

    def have(self, tickers):
        return {t for t in tickers if t in self.live}

    def all_with_counts(self):
        out = []
        for r in sorted(self.rows.values(), key=lambda r: -r["last_seen"]):
            us = [u for u in self.users if u["ticker"] == r["ticker"]]
            out.append({**r, "searched": sum(u["how"] == "search" for u in us), "requested": sum(u["how"] == "request" for u in us),
                        "notified": sum(u["notified_at"] is not None for u in us)})
        return out

    def for_user(self, uid):
        return [{"ticker": u["ticker"], "how": u["how"], "created_at": u["created_at"], "company_name": self.rows[u["ticker"]]["company_name"],
                 "status": self.rows[u["ticker"]]["status"]} for u in sorted(self.users, key=lambda u: -u["created_at"]) if u["user_id"] == uid]

    def waiting_users(self, t):
        return [u["user_id"] for u in self.users if u["ticker"] == t and u["notified_at"] is None]

    def mark_notified(self, t, ids, now):
        for u in self.users:
            if u["ticker"] == t and u["user_id"] in ids:
                u["notified_at"] = now
        return len(ids)

    def add_event(self, t, kind, detail, now):
        self.log.append((t, kind, detail, now))

    def events(self, limit, since):
        return [{"id": i + 1, "ticker": e[0], "kind": e[1], "detail": e[2], "created_at": e[3]} for i, e in enumerate(self.log) if e][::-1][:limit]

    def people(self, t):
        return sum(u["ticker"] == t for u in self.users)

    def delete(self, t):
        self.users = [u for u in self.users if u["ticker"] != t]
        return 1 if self.rows.pop(t, None) else 0

    def delete_event(self, event_id):
        if 1 <= event_id <= len(self.log) and self.log[event_id - 1] is not None:
            self.log[event_id - 1] = None
            return 1
        return 0

    def clear_events(self):
        self.log.clear()


def history(years=5, price=20.0, volume=2_000_000, end=TODAY, days=None):
    days = pd.bdate_range(end=end, periods=days) if days else pd.bdate_range(start=end - timedelta(days=int(365.25 * years)), end=end)
    return pd.DataFrame({"Close": [price] * len(days), "Volume": [volume] * len(days)}, index=days)


class FakeSources:
    """Yahoo and Nasdaq as the checks see them. Each stock: (search info, history, quote, news count, result years)."""

    def __init__(self):
        self.stocks = {}
        self.searches = []
        self.down = False

    def add(self, ticker, name, exchange="NASDAQ", sector="Consumer Cyclical", industry="Auto Manufacturers", hist=None, cap=7e9,
            price=None, news=10, years=4, shares=None):
        self.stocks[ticker] = {"info": {"ticker": ticker, "name": name, "exchange": exchange, "yahoo_sector": sector, "industry": industry},
                               "hist": history() if hist is None else hist,
                               "quote": {**({"marketCap": cap} if cap else {}), **({"regularMarketPrice": price} if price else {})},
                               "news": news, "years": years, "shares": shares}

    def search(self, q):
        self.searches.append(q)
        if self.down:
            raise sr.SourceDown("offline")
        ql = q.lower()
        return [s["info"] for t, s in self.stocks.items() if t.lower() == ql or ql.split()[0] in s["info"]["name"].lower()]

    def history(self, t):
        h = self.stocks[t]["hist"]
        if isinstance(h, Exception):
            raise h
        return h

    def quote(self, t):
        return self.stocks[t]["quote"]

    def news_times(self, t):
        return [TODAY - timedelta(days=1)] * self.stocks[t]["news"]

    def shares(self, t):
        return self.stocks[t].get("shares")

    def result_years(self, t):
        return self.stocks[t]["years"]


class Base(unittest.TestCase):
    def setUp(self):
        self.store, self.src = FakeStore(), FakeSources()
        self.src.add("LCID", "Lucid Group, Inc.")
        self.src.add("CAVA", "CAVA Group, Inc.", exchange="NYSE", sector="Consumer Cyclical", industry="Restaurants")
        self.src.add("RDDT", "Reddit, Inc.", exchange="NYSE", sector="Communication Services", industry="Internet Content & Information")
        self.src.add("SOUN", "SoundHound AI, Inc.", sector="Technology", industry="Software - Application")
        self.src.add("ABCX", "Abc Biotech Corp.", sector="Healthcare", industry="Biotechnology", hist=history(price=0.42), cap=38e6, news=1)
        self.src.add("AAPL", "Apple Inc.", sector="Technology", industry="Consumer Electronics")
        self.store.live.add("AAPL")
        self.loaded, self.notices, self.cleared = [], [], []
        self.admin_notices = lambda: [n for n in self.notices if n[1] == "stock_admin"]
        self.user_notices = lambda: [n for n in self.notices if n[1] == "stock"]
        real_checks = sr.run_checks
        patches = [mock.patch.object(sr, "store", self.store), mock.patch.object(sr, "sources", self.src),
                   mock.patch.object(sr, "run_later", lambda fn, *a: fn(*a)),
                   mock.patch.object(sr, "run_checks", lambda info, src=None, now=None: real_checks(info, src, TODAY)),
                   mock.patch.object(sr, "loader", lambda t, row: self.loaded.append((t, row["sector"]))),
                   mock.patch.object(sr, "after_add", [lambda t: self.cleared.append(t)]),
                   mock.patch("support.store.add_notice", lambda *a: self.notices.append(a)),
                   mock.patch.object(sr, "admin_ids", lambda: [1, 2])]
        for p in patches:
            p.start()
        self.addCleanup(mock.patch.stopall)
        sr._lookups.clear()
        sr._user_lookups.clear()


class TheChecks(Base):
    def test_a_good_stock_passes_every_check(self):
        checks = sr.run_checks({"ticker": "LCID", "exchange": "NASDAQ"})
        self.assertEqual([c["key"] for c in checks], ["exchange", "price", "market_cap", "volume", "trading", "history", "news", "results", "data", "prediction", "type"])
        self.assertTrue(all(c["ok"] is True for c in checks), checks)
        self.assertEqual(sr.verdict(checks), "ready")
        values = {c["key"]: c["value"] for c in checks}
        self.assertEqual(values["market_cap"], "$7.0B")
        self.assertEqual(values["volume"], "2M/day")
        self.assertEqual(values["history"], "5+ yrs prices")

    def test_a_penny_stock_with_little_news_fails_and_says_why(self):
        checks = {c["key"]: c for c in sr.run_checks({"ticker": "ABCX", "exchange": "NASDAQ"})}
        self.assertFalse(checks["price"]["ok"]); self.assertEqual(checks["price"]["value"], "$0.42")
        self.assertFalse(checks["market_cap"]["ok"]); self.assertEqual(checks["market_cap"]["value"], "$38.0M")
        self.assertFalse(checks["news"]["ok"])
        self.assertTrue(checks["history"]["ok"])
        self.assertEqual(sr.verdict(list(checks.values())), "failed")

    def test_a_stock_that_stopped_trading_fails(self):
        self.src.add("GONE", "Gone Corp.", hist=history(end=TODAY - timedelta(days=30)))
        checks = sr.run_checks({"ticker": "GONE", "exchange": "NASDAQ"})
        gone = {c["key"]: c for c in checks}
        self.assertFalse(gone["trading"]["ok"])
        self.assertIn("Last traded", gone["trading"]["value"])
        self.assertEqual(sr.verdict(checks), "failed")

    def test_a_new_listing_gets_the_lighter_checks(self):
        self.src.add("ANT", "Anthropic PBC", hist=history(days=16), years=0)          # listed 16 trading days ago, no results yet
        checks = sr.run_checks({"ticker": "ANT", "exchange": "NASDAQ", "name": "Anthropic PBC"})
        c = {x["key"]: x for x in checks}
        self.assertEqual(sr.verdict(checks), "ready", checks)
        self.assertTrue(c["history"]["new"]); self.assertIn("New listing", c["history"]["value"])
        self.assertIn("later", c["results"]["value"])
        self.assertIn("Forecast in about", c["prediction"]["value"])
        self.assertTrue(c["type"]["ok"])

    def test_a_listing_of_a_year_also_counts_as_new(self):
        self.src.add("NEWW", "New Listing Inc.", hist=history(years=1), years=1)
        c = {x["key"]: x for x in sr.run_checks({"ticker": "NEWW", "exchange": "NASDAQ", "name": "New Listing Inc."})}
        self.assertTrue(c["history"]["ok"]); self.assertTrue(c["history"].get("new")); self.assertTrue(c["prediction"]["ok"])

    def test_a_new_listing_with_an_unknown_company_value_can_still_be_added(self):
        self.src.add("NEWC", "New Co Inc.", hist=history(days=10), cap=None, news=0)
        self.src.stocks["NEWC"]["news"] = 0
        with mock.patch.object(self.src, "news_times", side_effect=RuntimeError("down"), create=True):
            checks = sr.run_checks({"ticker": "NEWC", "exchange": "NYSE", "name": "New Co Inc."})
        c = {x["key"]: x for x in checks}
        self.assertIsNone(c["market_cap"]["ok"]); self.assertIsNone(c["news"]["ok"])
        self.assertEqual(sr.verdict(checks), "ready")
        self.assertTrue(sr.some_unknown(checks))

    def test_nasdaqs_quote_gives_a_new_listing_its_company_value(self):
        self.src.add("NEWC", "New Co Inc.", hist=history(days=10), cap=None)
        with mock.patch.object(self.src, "market_cap", lambda t: 2.4e9, create=True):
            c = {x["key"]: x for x in sr.run_checks({"ticker": "NEWC", "exchange": "NYSE", "name": "New Co Inc."})}
        self.assertEqual((c["market_cap"]["ok"], c["market_cap"]["value"]), (True, "$2.4B"))

    def test_an_unknown_company_value_does_not_stop_any_stock(self):
        self.src.add("OLDC", "Old Co Inc.", cap=None)
        checks = sr.run_checks({"ticker": "OLDC", "exchange": "NYSE"})
        self.assertIsNone({c["key"]: c for c in checks}["market_cap"]["ok"])
        self.assertEqual(sr.verdict(checks), "ready")
        self.assertTrue(sr.some_unknown(checks))

    def test_the_lighter_checks_only_show_trading_history_results_news_and_forecast(self):
        self.src.add("THIN", "Thin Trading Corp.", hist=history(years=1.5, volume=20_000), news=0, years=1, cap=150e6)
        checks = sr.run_checks({"ticker": "THIN", "exchange": "NYSE", "name": "Thin Trading Corp."})
        c = {x["key"]: x for x in checks}
        self.assertFalse(c["volume"]["ok"]); self.assertFalse(c["news"]["ok"])           # shown as below the old bar...
        self.assertTrue(all(c[k].get("info") for k in ("volume", "history", "news", "results", "prediction")))
        self.assertTrue(c["market_cap"]["ok"])                                           # $150M is over the new $100M
        self.assertEqual(sr.verdict(checks), "ready")                                    # ...but don't stop it

    def test_what_still_stops_a_stock(self):
        self.src.add("TINY", "Tiny Corp.", cap=80e6)
        self.src.add("PENY", "Penny Corp.", price=0.5, hist=history(price=0.5))
        self.src.add("SHEL", "Plain Holdings", hist=history(days=40))
        self.assertEqual(sr.verdict(sr.run_checks({"ticker": "TINY", "exchange": "NYSE"})), "failed")          # under $100M
        self.assertEqual(sr.verdict(sr.run_checks({"ticker": "PENY", "exchange": "NYSE"})), "failed")          # under $1
        self.assertEqual(sr.verdict(sr.run_checks({"ticker": "LCID", "exchange": "OTC"})), "failed")           # not a US exchange
        self.assertEqual(sr.verdict(sr.run_checks({"ticker": "SHEL", "exchange": "NYSE", "name": "Plain Holdings",
                                                   "industry": "Shell Companies"})), "failed")                # a shell company

    def test_shell_companies_and_spac_names_fail(self):
        self.src.add("RACV", "Research Alliance Corporation V", hist=history(days=10))
        c = {x["key"]: x for x in sr.run_checks({"ticker": "RACV", "exchange": "NASDAQ", "name": "Research Alliance Corporation V"})}
        self.assertFalse(c["type"]["ok"])
        self.src.add("SHEL", "Plain Name Holdings", hist=history(days=10))
        c = {x["key"]: x for x in sr.run_checks({"ticker": "SHEL", "exchange": "NASDAQ", "name": "Plain Name Holdings", "industry": "Shell Companies"})}
        self.assertFalse(c["type"]["ok"])

    def test_nasdaq_fifth_letter_units_warrants_and_rights_are_not_shares(self):
        for t in ("FBLLU", "ABCDW", "ABCDR"):
            self.assertFalse(sr.is_share(t, "Something Inc."), t)
        self.assertTrue(sr.is_share("GOOGL", "Alphabet Inc.")); self.assertTrue(sr.is_share("ANT", "Anthropic, PBC"))

    def test_a_warrant_fails_the_company_type_check(self):
        self.src.add("QSPC-WT", "Quantum Space, Inc. WT")
        checks = sr.run_checks({"ticker": "QSPC-WT", "exchange": "NYSE", "name": "Quantum Space, Inc. WT"})
        c = {x["key"]: x for x in checks}
        self.assertFalse(c["type"]["ok"]); self.assertIn("Warrant", c["type"]["value"])
        self.assertEqual(sr.verdict(checks), "failed")

    def test_a_new_spac_fails(self):
        self.src.add("BLNK", "Blank Acquisition Corp", hist=history(days=20))
        c = {x["key"]: x for x in sr.run_checks({"ticker": "BLNK", "exchange": "NASDAQ", "name": "Blank Acquisition Corp"})}
        self.assertFalse(c["type"]["ok"])

    def test_a_new_listing_that_stopped_trading_fails(self):
        self.src.add("STOP", "Stopped Inc.", hist=history(days=20, end=TODAY - timedelta(days=20)))
        checks = sr.run_checks({"ticker": "STOP", "exchange": "NASDAQ", "name": "Stopped Inc."})
        self.assertFalse({x["key"]: x for x in checks}["trading"]["ok"])
        self.assertEqual(sr.verdict(checks), "failed")

    def test_wrong_looking_price_data_fails_the_prediction_check(self):
        self.src.add("ODDD", "Odd Data Inc.", price=3.0)                                       # history says 20, today says 3
        checks = sr.run_checks({"ticker": "ODDD", "exchange": "NASDAQ"})
        self.assertFalse({c["key"]: c for c in checks}["data"]["ok"])
        self.assertEqual(sr.verdict(checks), "failed")

    def test_when_yahoo_cant_be_asked_the_stock_is_not_failed_but_unchecked(self):
        self.src.add("SLOW", "Slow Inc.", hist=RuntimeError("timeout"))
        checks = sr.run_checks({"ticker": "SLOW", "exchange": "NASDAQ"})
        self.assertEqual(sr.verdict(checks), "unchecked")
        self.assertIsNone({c["key"]: c for c in checks}["history"]["ok"])

    def test_only_the_three_us_exchanges_pass(self):
        self.assertFalse(sr.run_checks({"ticker": "LCID", "exchange": "LSE"})[0]["ok"])
        self.assertTrue(sr.run_checks({"ticker": "LCID", "exchange": "NYSE American"})[0]["ok"])

    def test_yahoos_sector_becomes_one_of_the_dashboards(self):
        cases = {("Technology", "Semiconductors"): "Semiconductors", ("Technology", "Software - Infrastructure"): "Cloud & SaaS",
                 ("Healthcare", "Biotechnology"): "Biotech", ("Financial Services", "Banks - Regional"): "Banking",
                 ("Financial Services", "Insurance - Life"): "Insurance", ("Consumer Cyclical", "Auto Manufacturers"): "Automotive",
                 ("Consumer Cyclical", "Internet Retail"): "Retail", ("Industrials", "Aerospace & Defense"): "Aerospace & Defense",
                 ("Basic Materials", "Gold"): "Commodities", ("Communication Services", "Entertainment"): "Media & Entertainment",
                 ("Energy", "Oil & Gas E&P"): "Energy", ("", ""): ""}
        for (s, i), want in cases.items():
            self.assertEqual(sr.suggest_sector(s, i), want, (s, i))
            self.assertTrue(want == "" or want in sr.SECTORS)

    def test_the_sector_list_is_the_dashboards(self):
        import tickers
        self.assertEqual(sr.SECTORS, list(tickers.SECTORS))


class Searching(Base):
    def test_enter_on_a_name_finds_the_stock_notes_it_and_checks_it_at_once(self):
        d = sr.search(7, "lucid motors", now=NOW)
        self.assertEqual(d["status"], "noted")
        self.assertEqual(d["stock"], {"ticker": "LCID", "name": "Lucid Group, Inc.", "exchange": "NASDAQ"})
        self.assertEqual(d["left"], 9)
        row = self.store.get("LCID")
        self.assertEqual(row["status"], "ready")                                               # the check ran straight away
        self.assertEqual(row["sector"], "Automotive")
        self.assertEqual(len(json.loads(row["checks"])), 11)
        self.assertEqual(self.store.interest("LCID", 7)["how"], "search")
        self.assertEqual([e[1] for e in self.store.log], ["searched", "checked"])

    def test_a_stock_we_have_is_opened_instead(self):
        d = sr.search(7, "apple", now=NOW)
        self.assertEqual((d["status"], d["stock"]["ticker"]), ("have", "AAPL"))
        self.assertEqual(self.store.rows, {})

    def test_nothing_real_starts_nothing(self):
        self.assertEqual(sr.search(7, "asdfgh", now=NOW)["status"], "not_found")
        self.src.down = True
        self.assertEqual(sr.search(7, "zzzz", now=NOW)["status"], "unavailable")
        self.assertEqual(self.store.rows, {})
        with self.assertRaises(sr.RequestError):
            sr.search(7, "   ", now=NOW)

    def test_ten_new_stocks_a_day_and_the_same_stock_again_is_free(self):
        for i in range(7):
            self.src.add(f"ZZ{i}", f"Filler{i} Corp.")
        for i, q in enumerate(("lucid", "cava", "reddit", *(f"filler{i}" for i in range(7)))):
            self.assertEqual(sr.search(7, q, now=NOW + i)["status"], "noted")
        again = sr.search(7, "lucid", now=NOW + 10)
        self.assertEqual((again["status"], again["left"], again["daily_limit"]), ("noted", 0, 10))
        over = sr.search(7, "soundhound", now=NOW + 3600)
        self.assertEqual((over["status"], over["wait_hours"]), ("limit", 23))
        self.assertIsNone(self.store.get("SOUN"))
        self.assertEqual(sr.search(7, "soundhound", now=NOW + 24 * 3600 + 1)["status"], "noted")    # a day after the first, there is room again
        self.assertEqual(sr.search(8, "abc", now=NOW)["status"], "noted")                      # another person has their own 3

    def test_administrators_have_no_limit(self):
        for i in range(8):
            self.src.add(f"ZZ{i}", f"Filler{i} Corp.")
        for i, q in enumerate(("lucid", "cava", "reddit", "soundhound", "abc", *(f"filler{i}" for i in range(8)))):
            self.assertEqual(sr.search(1, q, is_admin=True, now=NOW + i)["status"], "noted")
        self.assertIsNone(sr.search(1, "lucid", is_admin=True, now=NOW)["left"])

    def test_yahoo_is_asked_once_for_the_same_words_and_pressing_enter_endlessly_is_stopped(self):
        sr.search(7, "lucid", now=NOW); sr.search(9, "lucid", now=NOW + 5)
        self.assertEqual(self.src.searches, ["lucid"])
        with self.assertRaises(sr.RequestError) as e:
            for i in range(sr.LOOKUPS_PER_HOUR + 1):
                sr.lookup(f"word{i}", 7, NOW + 700 + i)
        self.assertEqual(e.exception.status, 429)

    def test_a_stock_is_checked_again_by_itself_only_after_a_week(self):
        sr.search(7, "abc", now=NOW)
        self.assertEqual(self.store.get("ABCX")["status"], "failed")
        self.store.update("ABCX", checked_at=NOW)
        with mock.patch.object(sr, "_once") as again:
            sr.search(8, "abc", now=NOW + 3600)
            again.assert_not_called()
            sr.search(9, "abc", now=NOW + sr.RECHECK_AFTER)
            again.assert_called_once()


class Requesting(Base):
    def test_the_request_button_after_a_search_does_not_use_another_of_the_ten(self):
        sr.search(7, "lucid", now=NOW)
        d = sr.request(7, "LCID", now=NOW + 5)
        self.assertEqual((d["status"], d["left"]), ("requested", 9))
        self.assertEqual(self.store.interest("LCID", 7)["how"], "request")
        self.assertEqual(sr.request(7, "LCID", now=NOW + 6)["status"], "already")
        self.assertTrue(sr.search(7, "lucid", now=NOW + 7)["requested"])

    def test_only_real_us_stocks_can_be_requested(self):
        with self.assertRaises(sr.RequestError) as e:
            sr.request(7, "NOPE", now=NOW)
        self.assertEqual(e.exception.status, 404)
        with self.assertRaises(sr.RequestError):
            sr.request(7, "not a ticker!", now=NOW)
        self.assertEqual(sr.request(7, "AAPL", now=NOW)["status"], "have")

    def test_my_requests_show_what_happened_in_plain_words(self):
        sr.search(7, "lucid", now=NOW); sr.request(7, "CAVA", now=NOW + 1); sr.search(7, "abc", now=NOW + 2)
        sr.admin_decline(1, "ABCX", now=NOW + 3)
        sr.admin_add(1, "LCID", "Automotive", now=NOW + 4)
        mine = {r["ticker"]: r for r in sr.mine(7)}
        self.assertEqual((mine["LCID"]["state"], mine["LCID"]["label"], mine["LCID"]["how"]), ("added", "Added", "searched"))
        self.assertEqual((mine["CAVA"]["label"], mine["CAVA"]["how"]), ("Being reviewed", "requested"))
        self.assertEqual(mine["ABCX"]["label"], "Not added")
        self.assertEqual(sr.mine(8), [])


class TheAdminCenter(Base):
    def test_add_loads_the_stock_and_tells_everyone_who_asked_once(self):
        sr.search(7, "lucid", now=NOW); sr.request(8, "LCID", now=NOW + 1); sr.search(9, "lucid", now=NOW + 2)
        out = sr.admin_add(1, "LCID", "Automotive", now=NOW + 10)
        self.assertEqual(out, {"ticker": "LCID", "state": "adding"})
        self.assertEqual(self.loaded, [("LCID", "Automotive")])
        self.assertEqual(self.store.get("LCID")["status"], "added")
        self.assertEqual(self.cleared, ["LCID"])                                               # search and Home see it at once
        self.assertEqual(sorted(n[0] for n in self.user_notices()), [7, 8, 9])
        uid, kind, title, body, link, _ = self.user_notices()[0]
        self.assertEqual((kind, title, link), ("stock", "LCID is now on Aymetrix", "/?stock=LCID"))
        self.assertIn("Lucid Group, Inc.", body)
        self.assertEqual(sr.notify("LCID", "Lucid", NOW + 20), 0)                              # nobody is told twice
        listed = {r["ticker"]: r for r in sr.admin_list(now=NOW + 30)["requests"]}
        self.assertEqual((listed["LCID"]["searched"], listed["LCID"]["requested"], listed["LCID"]["notified"]), (2, 1, 3))

    def test_nothing_is_added_to_anyones_watchlist(self):
        with mock.patch.object(api.watchlist, "add_to_watchlist", create=True) as add:
            sr.search(7, "lucid", now=NOW); sr.admin_add(1, "LCID", "Automotive", now=NOW + 1)
            add.assert_not_called()

    def test_only_a_stock_that_passed_can_be_added_and_a_sector_is_needed(self):
        sr.search(7, "abc", now=NOW); sr.search(7, "lucid", now=NOW)
        with self.assertRaises(sr.RequestError) as e:
            sr.admin_add(1, "ABCX", "Biotech")
        self.assertIn("hasn't passed", e.exception.message)
        with self.assertRaises(sr.RequestError):
            sr.admin_add(1, "LCID", "Not a sector")
        with self.assertRaises(sr.RequestError) as e:
            sr.admin_add(1, "ZZZZ", "Automotive")
        self.assertEqual(e.exception.status, 404)
        self.assertEqual(self.loaded, [])

    def test_if_loading_fails_it_goes_back_to_ready_with_the_reason_and_nobody_is_told(self):
        sr.search(7, "lucid", now=NOW)
        with mock.patch.object(sr, "loader", side_effect=sr.RequestError("Yahoo sent no price for it just now.")):
            sr.admin_add(1, "LCID", "Automotive", now=NOW + 1)
        row = self.store.get("LCID")
        self.assertEqual((row["status"], row["note"]), ("ready", "Yahoo sent no price for it just now."))
        self.assertEqual(self.user_notices(), [])

    def test_not_adding_and_checking_again(self):
        sr.search(7, "abc", now=NOW)
        self.assertEqual(sr.admin_decline(1, "ABCX", now=NOW + 1)["state"], "declined")
        self.src.add("ABCX", "Abc Biotech Corp.", sector="Healthcare", industry="Biotechnology")   # it grew up
        sr.admin_recheck(1, "ABCX", now=NOW + 2)
        self.assertEqual(self.store.get("ABCX")["status"], "ready")
        sr.admin_add(1, "ABCX", "Biotech", now=NOW + 3)
        for fn in (lambda: sr.admin_decline(1, "ABCX"), lambda: sr.admin_recheck(1, "ABCX")):
            with self.assertRaises(sr.RequestError):
                fn()

    def test_the_list_has_tabs_counts_rules_and_restarts_an_interrupted_check(self):
        sr.search(7, "lucid", now=NOW); sr.search(7, "abc", now=NOW); sr.search(8, "reddit", now=NOW)
        self.store.update("RDDT", status="checking", check_started=NOW - sr.STUCK_AFTER)
        with mock.patch.object(sr, "_once") as again:
            d = sr.admin_list(now=NOW)
        again.assert_called_once()
        self.assertEqual({k: d["counts"][k] for k in ("all", "ready", "checking", "failed", "added", "declined")},
                         {"all": 3, "ready": 1, "checking": 1, "failed": 1, "added": 0, "declined": 0})
        self.assertEqual(d["sectors"], sr.SECTORS)
        self.assertEqual(d["rules"]["daily_limit"], 10)
        self.assertTrue(all("id" in e for e in d["events"]))
        first = d["requests"][0]
        self.assertNotIn("user_id", json.dumps(d))                                             # counts only, never who
        self.assertIn("status_label", first)


class NewListings(Base):
    """IPOs of the last two months that aren't on Aymetrix: the administrator sees them even if nobody asked."""

    CAL = {"ipos": [
        {"ticker": "ANT", "company": "Anthropic PBC", "exchange": "NASDAQ", "date": "2026-11-19", "days_until": -22, "deal_value": 81e9,
         "in_database": False, "is_spac": False},
        {"ticker": "AAPL", "company": "Apple Inc.", "exchange": "NASDAQ", "date": "2026-11-20", "days_until": -21, "in_database": False, "is_spac": False},
        {"ticker": "BLNK", "company": "Blank Acquisition Corp", "exchange": "NASDAQ", "date": "2026-11-25", "days_until": -16, "in_database": False, "is_spac": True},
        {"ticker": "FBLLU", "company": "Football Manager SPAC Inc.", "exchange": "NASDAQ", "date": "2026-12-04", "days_until": -7, "in_database": False, "is_spac": False},
        {"ticker": "RACV", "company": "Research Alliance Corporation V", "exchange": "NASDAQ", "date": "2026-12-02", "days_until": -9, "in_database": False, "is_spac": False},
        {"ticker": "SOON", "company": "Soon Inc.", "exchange": "NYSE", "date": "2026-12-20", "days_until": 9, "in_database": False, "is_spac": False},
        {"ticker": "SPCX", "company": "SpaceX", "exchange": "NASDAQ", "date": "2026-11-01", "days_until": -40, "in_database": True, "is_spac": False}],
        "warnings": []}

    def setUp(self):
        super().setUp()
        import ipo_data
        p = mock.patch.object(ipo_data, "get_ipos", lambda days_back, days_ahead: self.CAL)
        p.start()
        self.src.add("ANT", "Anthropic PBC", hist=history(days=16), years=0, sector="Technology", industry="Software - Infrastructure")

    def test_only_listed_operating_companies_we_dont_have_are_shown(self):
        out = sr.new_listings(now=NOW)
        self.assertEqual([r["ticker"] for r in out["listings"]], ["ANT"])                 # not ours, not a SPAC, already trading
        self.assertEqual(out["listings"][0]["status_label"], "Not checked yet")
        self.assertEqual(out["days"], 60)

    def test_the_administrator_checks_it_and_adds_it_like_any_request_nobody_is_notified(self):
        self.assertEqual(sr.admin_check_listing(1, "ANT", now=NOW)["state"], "checking")
        row = self.store.get("ANT")
        self.assertEqual((row["status"], row["sector"]), ("ready", "Cloud & SaaS"))
        self.assertEqual(sr.new_listings(now=NOW)["listings"][0]["status_label"], "Passed · ready to add")
        self.assertEqual(sr.admin_check_listing(1, "ANT", now=NOW + 1)["state"], "ready")    # pressing again changes nothing
        sr.admin_add(1, "ANT", "Cloud & SaaS", now=NOW + 2)
        self.assertEqual(self.loaded, [("ANT", "Cloud & SaaS")])
        self.assertEqual(self.user_notices(), [])
        self.assertEqual(sr.listed_since("ANT"), self.src.stocks["ANT"]["hist"].index[0].date().isoformat())
        self.assertIsNone(sr.listed_since("AAPL"))

    def test_a_stock_we_have_or_yahoo_doesnt_know_cant_be_checked(self):
        with self.assertRaises(sr.RequestError) as e:
            sr.admin_check_listing(1, "AAPL", now=NOW)
        self.assertEqual(e.exception.status, 409)
        with self.assertRaises(sr.RequestError) as e:
            sr.admin_check_listing(1, "SOON", now=NOW)
        self.assertEqual(e.exception.status, 404)

    def test_a_typed_ticker_beats_a_name_that_contains_it(self):
        self.src.add("QANT", "Quantum Antenna Inc.")
        self.assertEqual(sr.search(7, "ANT", now=NOW)["stock"]["ticker"], "ANT")

    def test_the_bell_asks_about_a_transaction(self):
        sr.search(7, "lucid", now=NOW); sr.admin_add(1, "LCID", "Automotive", now=NOW + 1)
        self.assertIn("add a transaction", self.user_notices()[0][3])


class TellingTheAdministrators(Base):
    def test_every_administrator_gets_a_bell_the_moment_someone_asks(self):
        sr.search(7, "lucid", now=NOW)
        bells = self.admin_notices()
        self.assertEqual(sorted(b[0] for b in bells), [1, 2])
        uid, kind, title, body, link, _ = bells[0]
        self.assertEqual((title, link), ("LCID searched", "/admin#stocks"))
        self.assertIn("Someone looked for Lucid Group, Inc. (LCID)", body)
        self.assertNotIn("7", body)                                                            # never who

    def test_a_request_and_a_second_person_each_ring_again_with_the_count(self):
        sr.search(7, "lucid", now=NOW); sr.request(7, "LCID", now=NOW + 1); sr.request(8, "LCID", now=NOW + 2)
        titles = [b[2] for b in self.admin_notices() if b[0] == 1]
        self.assertEqual(titles, ["LCID searched", "LCID requested", "LCID requested"])
        self.assertIn("2nd person asking", self.admin_notices()[-1][3])
        self.assertIn("ready to add", self.admin_notices()[-1][3])

    def test_asking_again_for_the_same_stock_doesnt_ring_and_neither_do_stocks_you_decided_on(self):
        sr.search(7, "lucid", now=NOW); n = len(self.admin_notices())
        sr.search(7, "lucid", now=NOW + 1); sr.request(7, "LCID", now=NOW + 2); sr.request(7, "LCID", now=NOW + 3)
        self.assertEqual(len(self.admin_notices()), n + 2)                                     # only the request itself, to both admins
        sr.search(8, "abc", now=NOW); sr.admin_decline(1, "ABCX", now=NOW + 1); n = len(self.admin_notices())
        sr.search(9, "abc", now=NOW + 2)
        self.assertEqual(len(self.admin_notices()), n)

    def test_a_broken_bell_never_stops_the_search(self):
        with mock.patch("support.store.add_notice", side_effect=RuntimeError("db down")):
            self.assertEqual(sr.search(7, "lucid", now=NOW)["status"], "noted")


class Deleting(Base):
    def test_a_failed_stock_can_be_deleted_and_starts_fresh_when_asked_again(self):
        sr.search(7, "abc", now=NOW)
        self.assertEqual(sr.admin_delete(1, "ABCX", now=NOW + 1)["state"], "deleted")
        self.assertIsNone(self.store.get("ABCX"))
        self.assertEqual(sr.mine(7), [])
        self.assertEqual(sr.search(7, "abc", now=NOW + 2)["status"], "noted")
        self.assertEqual(self.store.get("ABCX")["status"], "failed")

    def test_only_failed_or_not_adding_stocks_can_be_deleted(self):
        sr.search(7, "lucid", now=NOW)
        with self.assertRaises(sr.RequestError):
            sr.admin_delete(1, "LCID")
        sr.admin_decline(1, "LCID", now=NOW + 1)
        sr.admin_delete(1, "LCID", now=NOW + 2)
        self.assertIsNone(self.store.get("LCID"))

    def test_delete_all_failed_leaves_the_others(self):
        self.src.add("PENY", "Penny Corp.", hist=history(price=0.5))
        sr.search(7, "abc", now=NOW); sr.search(7, "penny", now=NOW); sr.search(7, "lucid", now=NOW)
        out = sr.admin_delete_failed(1, now=NOW + 1)
        self.assertEqual(sorted(out["deleted"]), ["ABCX", "PENY"])
        self.assertEqual(list(self.store.rows), ["LCID"])
        self.assertEqual(self.store.log[-1][1:3], ("deleted_failed", "2 failed stocks: ABCX, PENY"))

    def test_recent_activity_lines_can_be_removed_one_by_one_or_all(self):
        sr.search(7, "lucid", now=NOW)
        events = sr.admin_list(now=NOW)["events"]
        sr.admin_delete_event(1, events[0]["id"])
        self.assertEqual(len(sr.admin_list(now=NOW)["events"]), len(events) - 1)
        with self.assertRaises(sr.RequestError):
            sr.admin_delete_event(1, events[0]["id"])
        sr.admin_clear_events(1)
        self.assertEqual(sr.admin_list(now=NOW)["events"], [])


class SharesNotWarrants(Base):
    def test_warrants_units_and_rights_are_not_shares(self):
        for sym, name in (("QSPC-WT", "Quantum Space, Inc. WT"), ("ABCDW", "Abc Acquisition Corp. Warrant"), ("ABCD-U", "Abc Units"),
                          ("ABCD-R", "Abc Rights")):
            self.assertFalse(sr.is_share(sym, name), sym)
        for sym, name in (("QSPC", "Quantum Space, Inc."), ("UNIT", "Uniti Group Inc."), ("URI", "United Rentals, Inc."), ("BRK-B", "Berkshire Hathaway Inc.")):
            self.assertTrue(sr.is_share(sym, name), sym)

    def test_yahoos_search_answer_drops_them(self):
        fake = mock.Mock(response={"quotes": []}, quotes=[
            {"symbol": "QSPC-WT", "quoteType": "EQUITY", "exchange": "ASE", "shortname": "Quantum Space, Inc. WT"},
            {"symbol": "QSPC", "quoteType": "EQUITY", "exchange": "NYQ", "longname": "Quantum Space, Inc.", "sector": "Industrials"},
            {"symbol": "QQQ", "quoteType": "ETF", "exchange": "NMS", "shortname": "Invesco QQQ"}])
        with mock.patch("yfinance.Search", return_value=fake):
            got = sr.YahooSources().search("quantum space")
        self.assertEqual([g["ticker"] for g in got], ["QSPC"])


class CompanyValueWhenYahooRefuses(Base):
    def test_it_is_shares_times_todays_price(self):
        self.src.add("AAL", "American Airlines Group Inc.", cap=None, hist=history(price=11.81), shares=660_000_000)
        self.src.stocks["AAL"]["quote"] = None                                                  # Yahoo refused its key
        checks = {c["key"]: c for c in sr.run_checks({"ticker": "AAL", "exchange": "NASDAQ"})}
        self.assertTrue(checks["market_cap"]["ok"])
        self.assertEqual(checks["market_cap"]["value"], "$7.8B")
        self.assertEqual(sr.verdict(list(checks.values())), "ready")

    def test_with_no_number_anywhere_it_is_unknown_not_failed(self):
        self.src.add("XYZQ", "Xyz Inc.", cap=None)
        self.src.stocks["XYZQ"]["quote"] = None
        self.assertIsNone({c["key"]: c for c in sr.run_checks({"ticker": "XYZQ", "exchange": "NASDAQ"})}["market_cap"]["ok"])


class TheJobsKeepAddedStocks(unittest.TestCase):
    def test_added_stocks_are_read_from_the_table_and_a_missing_table_is_no_problem(self):
        cur = mock.Mock(); cur.fetchall.return_value = [("LCID",), ("cava",)]
        self.assertEqual(sr.added_tickers(cur), ["LCID", "CAVA"])
        bad = mock.Mock(); bad.execute.side_effect = RuntimeError("no such table")
        self.assertEqual(sr.added_tickers(bad), [])

    def test_the_weekly_earnings_job_includes_them(self):
        import fetch_earnings
        conn = mock.Mock(); conn.cursor.return_value.fetchall.return_value = [("ZZNEW",)]
        with mock.patch.object(fetch_earnings.sys, "argv", ["fetch_earnings.py"]):
            got = fetch_earnings.pick_tickers(conn)
        self.assertEqual(got[-1], "ZZNEW")
        self.assertEqual(len(got), len(set(got)))

    def test_deleting_an_account_removes_its_requests(self):
        import account_data
        self.assertIn("stock_request_users", account_data.OTHER_PERSONAL_TABLES)


class TheEndpoints(AccountsTestCase, Base):
    def setUp(self):
        AccountsTestCase.setUp(self)
        Base.setUp(self)

    def tearDown(self):
        AccountsTestCase.tearDown(self)

    def post(self, client, path, body):
        return client.post(path, json=body, headers={"X-Requested-With": "fetch"})

    def test_requests_come_with_basic_and_free_is_told_so(self):
        free = signed_in_client(6, tier=tiers.account_tier())
        r = self.post(free, "/api/stock-requests/search", {"q": "lucid motors"})
        self.assertEqual((r.status_code, r.json()["required_name"]), (403, "Basic"))
        self.assertEqual(free.get("/api/stock-requests/mine").status_code, 200)                 # their own list is always theirs

    def test_search_and_request_on_basic(self):
        c = signed_in_client(5, tier=2)                                                         # the Basic plan
        r = self.post(c, "/api/stock-requests/search", {"q": "lucid motors"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual((r.json()["status"], r.json()["result"], r.json()["stock"]["ticker"]), ("success", "noted", "LCID"))
        r = self.post(c, "/api/stock-requests", {"ticker": "LCID"})
        self.assertEqual((r.json()["status"], r.json()["result"]), ("success", "requested"))
        r = c.get("/api/stock-requests/mine")
        self.assertEqual([x["ticker"] for x in r.json()["requests"]], ["LCID"])
        self.assertEqual(tiers.feature_for("GET", "/api/support/updates"), tiers.NO_FEATURE)   # the bell works on every plan

    def test_changes_need_the_apps_own_header(self):
        c = signed_in_client(5)
        self.assertEqual(c.post("/api/stock-requests/search", json={"q": "lucid"}).status_code, 403)

    def test_a_problem_is_told_in_words(self):
        c = signed_in_client(5)
        r = self.post(c, "/api/stock-requests", {"ticker": "NOPE"})
        self.assertEqual(r.status_code, 404)
        self.assertIn("US exchange", r.json()["message"])

    def test_only_administrators_see_and_decide(self):
        user, admin = signed_in_client(5), signed_in_client(1, is_admin=True)
        self.assertEqual(user.get("/api/admin/stock-requests").status_code, 403)
        self.assertEqual(self.post(user, "/api/admin/stock-requests/LCID/add", {"sector": "Automotive"}).status_code, 403)
        self.post(user, "/api/stock-requests/search", {"q": "lucid"})
        d = admin.get("/api/admin/stock-requests").json()
        self.assertEqual((d["status"], d["requests"][0]["ticker"], d["requests"][0]["status"]), ("success", "LCID", "ready"))
        self.assertEqual(admin.post("/api/admin/stock-requests/LCID/add", json={"sector": "Automotive"}).status_code, 403)   # no header
        r = self.post(admin, "/api/admin/stock-requests/LCID/add", {"sector": "Automotive"})
        self.assertEqual((r.status_code, r.json()["state"]), (200, "adding"))
        self.assertEqual(self.store.get("LCID")["status"], "added")
        self.assertEqual(self.post(admin, "/api/admin/stock-requests/LCID/decline", {}).status_code, 409)
        self.assertEqual(self.post(admin, "/api/admin/stock-requests/LCID/delete", {}).status_code, 409)
        self.post(user, "/api/stock-requests/search", {"q": "abc"})
        self.assertEqual(self.post(user, "/api/admin/stock-requests-failed/delete", {}).status_code, 403)
        r = self.post(admin, "/api/admin/stock-requests-failed/delete", {})
        self.assertEqual((r.status_code, r.json()["deleted"]), (200, ["ABCX"]))
        ev = admin.get("/api/admin/stock-requests").json()["events"][0]["id"]
        self.assertEqual(self.post(admin, f"/api/admin/stock-requests-activity/{ev}/delete", {}).status_code, 200)
        self.assertEqual(self.post(admin, "/api/admin/stock-requests-activity/clear", {}).status_code, 200)
        self.assertEqual(admin.get("/api/admin/stock-requests").json()["events"], [])


if __name__ == "__main__":
    unittest.main()
