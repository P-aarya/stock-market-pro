"""
The four US indices: their levels (one shared request to Yahoo a minute, the funds' prices if that fails), the stocks in each
(lists kept in index_members.py and refreshed daily, a bad download ignored), the route that opens one on the Market tab, and the
page: the cards on Home and the Market tab, Home's new order, and the look changes made with them.
"""
import os
import re
import unittest
from unittest import mock

import pandas as pd

import _path  # noqa: F401
import api
import index_members as im
import tiers
from _accounts import signed_in_client

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def page():
    with open(os.path.join(ROOT, "dashboard.html"), encoding="utf-8") as f:
        return f.read()


class Lists(unittest.TestCase):
    def test_the_lists(self):
        self.assertTrue(500 <= len(im.SP500) <= 506)
        self.assertTrue(100 <= len(im.NASDAQ100) <= 103)
        self.assertEqual(len(im.DOW30), 30)
        self.assertIn("GOOGL", im.DOW30); self.assertNotIn("VZ", im.DOW30)           # Alphabet replaced Verizon in June 2026
        for t in im.SP500 + im.NASDAQ100 + im.DOW30:
            self.assertNotIn(".", t)                                                # written as the site writes them: BRK-B

    def test_one_share_class_per_company(self):
        with mock.patch.object(im, "_maybe_refresh"):
            nasdaq = im.members("nasdaq")
            self.assertNotIn("GOOG", nasdaq); self.assertIn("GOOGL", nasdaq)
            self.assertEqual(len(nasdaq), len(set(nasdaq)))
            self.assertIsNone(im.members("russell"))                                # no free list of its 2,000 stocks

    def test_a_download_is_used_only_when_it_looks_right(self):
        good = "Symbol,Security\n" + "\n".join(f"T{i},Co" for i in range(490)) + "\nBRK.B,Berkshire\n"
        got = im.parse_list(good, "Symbol", (480, 520))
        self.assertIn("BRK-B", got)
        self.assertIsNone(im.parse_list("Symbol\nAAPL\nMSFT\n", "Symbol", (480, 520)))           # far too few
        self.assertIsNone(im.parse_list(good, "Ticker", (480, 520)))                             # wrong column
        self.assertIsNone(im.parse_list("<html>rate limited</html>", "Symbol", (480, 520)))

    def test_a_failed_refresh_keeps_the_last_good_list(self):
        before = list(im._members["sp500"])
        with mock.patch.object(im.requests, "get", side_effect=OSError("offline")):
            im._refresh()
        self.assertEqual(im._members["sp500"], before)
        bad = mock.Mock(text="Symbol\nAAPL\n", raise_for_status=lambda: None)
        with mock.patch.object(im.requests, "get", return_value=bad):
            im._refresh()
        self.assertEqual(im._members["sp500"], before)

    def test_refreshing_is_daily_and_never_waits(self):
        started = []
        with mock.patch.object(im.threading, "Thread", side_effect=lambda **kw: mock.Mock(start=lambda: started.append(1))):
            im._checked[0] = 0
            im._maybe_refresh(now=10 * 86400)
            im._maybe_refresh(now=10 * 86400 + 60)                                  # within the day: not again
        self.assertEqual(started, [1])
        if im._refreshing.locked():
            im._refreshing.release()


def fake_download(prices):
    """A stand-in for yfinance.download: two daily closes per symbol."""
    def download(symbols, **kw):
        cols = pd.MultiIndex.from_product([["Close"], symbols])
        rows = [[prices.get(s, (None, None))[i] for s in symbols] for i in (0, 1)]
        return pd.DataFrame(rows, columns=cols, dtype=float)
    return mock.Mock(download=download)


class Levels(unittest.TestCase):
    def setUp(self):
        im._levels.update(at=0.0, data=None)

    def test_levels_from_the_indices(self):
        yf = fake_download({"^GSPC": (6800.0, 6834.0), "^NDX": (25000, 24900), "^DJI": (47000, 47100), "^RUT": (2400, 2400)})
        funds = mock.Mock(return_value={})
        out = im.levels(yf, funds)
        self.assertEqual([r["key"] for r in out], ["sp500", "nasdaq", "dow", "russell"])
        self.assertEqual((out[0]["level"], out[0]["change"], out[0]["change_pct"], out[0]["fund"]), (6834.0, 34.0, 0.5, None))
        funds.assert_not_called()                                                   # the funds are only read when an index is missing
        self.assertFalse(out[3]["has_list"])

    def test_the_funds_stand_in_when_yahoo_fails(self):
        yf = mock.Mock(download=mock.Mock(side_effect=RuntimeError("429")))
        out = im.levels(yf, lambda: {"SPY": (680.1, 3.2, 0.47)})
        self.assertEqual((out[0]["level"], out[0]["fund"]), (680.1, "SPY"))
        self.assertIsNone(out[1]["level"])

    def test_asked_at_most_once_a_minute(self):
        yf = fake_download({"^GSPC": (1, 2)})
        yf.download = mock.Mock(wraps=yf.download)
        im.levels(yf, dict); im.levels(yf, dict)
        self.assertEqual(yf.download.call_count, 1)


class Routes(unittest.TestCase):
    def setUp(self):
        api._shared.clear()

    def tearDown(self):
        mock.patch.stopall()
        api._shared.clear()

    def test_plans(self):
        self.assertEqual(tiers.feature_for("GET", "/api/market/index/sp500"), "market")
        self.assertEqual(tiers.feature_for("GET", "/api/market/index-levels"), tiers.feature_for("GET", "/api/market/summary"))

    def test_an_index_and_its_stocks(self):
        mock.patch.object(im, "_maybe_refresh").start()
        seen = {}
        rows = [{"ticker": "AAPL", "company_name": "Apple", "sector": "Technology", "current_price": 200.0, "price_change_pct": 1.0, "market_cap": 3e12},
                {"ticker": "KO", "company_name": "Coca-Cola", "sector": "Consumer", "current_price": 60.0, "price_change_pct": -0.5, "market_cap": 2e11},
                {"ticker": "MSFT", "company_name": "Microsoft", "sector": "Technology", "current_price": 400.0, "price_change_pct": 2.0, "market_cap": 3e12}]
        mock.patch.object(api, "query", side_effect=lambda sql, p=None: seen.update(sql=sql, p=p) or rows).start()
        d = signed_in_client(5).get("/api/market/index/DOW").json()
        self.assertEqual((d["key"], d["name"], d["in_index"], len(d["stocks"])), ("dow", "Dow Jones", 30, 3))
        self.assertEqual(sorted(seen["p"]), sorted(im.DOW30))                       # only the index's own stocks, as parameters
        self.assertEqual(seen["sql"].count("%s"), 30)
        self.assertEqual(d["summary"], {"up": 2, "down": 1, "flat": 0, "avg_change_pct": 0.83})
        self.assertEqual(d["sectors"][0], {"sector": "Technology", "count": 2, "avg_change_pct": 1.5})

    def test_an_empty_answer_is_not_kept(self):
        mock.patch.object(im, "_maybe_refresh").start()
        q = mock.patch.object(api, "query", return_value=[]).start()
        self.assertEqual(signed_in_client(5).get("/api/market/index/dow").json(), {})    # the page says it couldn't load
        signed_in_client(5).get("/api/market/index/dow")
        self.assertEqual(q.call_count, 2)                                          # asked again, not served from the minute's store

    def test_russell_has_no_list_and_an_unknown_index_is_refused(self):
        mock.patch.object(api, "query", side_effect=AssertionError("no list, nothing to ask")).start()
        d = signed_in_client(5).get("/api/market/index/russell").json()
        self.assertFalse(d["has_list"]); self.assertEqual(d["stocks"], [])
        self.assertEqual(signed_in_client(5).get("/api/market/index/ftse").status_code, 404)

    def test_levels_route(self):
        mock.patch.object(api.index_members, "levels", return_value=[{"key": "sp500"}]).start()
        self.assertEqual(signed_in_client(5).get("/api/market/index-levels").json(), {"indices": [{"key": "sp500"}]})


class ThePage(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = page()
        cls.home = cls.html[cls.html.index('id="page-home"'):cls.html.index('id="page-market"')]

    def test_home_order(self):
        marks = ['id="hpf-body"', 'id="h-idx"', 'id="h-tb-g"', 'id="hrv-row"', 'id="hwl-row"', 'id="hcm-row"', 'id="hnw-row"', 'id="h-mktcap-c"', 'id="h-upside-c"']
        where = [self.home.index(m) for m in marks]
        self.assertEqual(where, sorted(where), "portfolio, indices, movers, recently viewed, saved + commodities, news, then the charts")

    def test_search_bar_stays_under_the_top_bar(self):
        rule = re.search(r"\.msearch\{[^}]*\}", self.html).group(0)
        self.assertIn("position:sticky", rule)
        self.assertIn("top:var(--navh,62px)", rule)
        self.assertIn("function stickyHeights()", self.html)            # measures the top bar, which is taller on phones

    def test_no_data_source_line_only_the_short_notice(self):
        self.assertNotIn("Yahoo Finance", self.html)
        self.assertNotIn("Wall Street consensus", self.html)
        notices = re.findall(r'<div class="disclaimer"[^>]*>(.*?)</div>', self.html)
        self.assertGreaterEqual(len(notices), 5)
        for n in notices:
            self.assertTrue(n.endswith("For informational purposes only. Not financial advice."), n)

    def test_sector_heatmap_is_on_market_before_earnings(self):
        market = self.html[self.html.index('id="page-market"'):self.html.index('id="page-ipos"')]
        self.assertIn('id="heatmap-wrap"', market)
        self.assertLess(market.index('id="top5-card"'), market.index('id="heatmap-wrap"'))
        self.assertLess(market.index('id="heatmap-wrap"'), market.index('id="earn-cal-title"'))
        self.assertNotIn("homeSector", self.html)

    def test_home_shows_four_charts(self):
        for gone in ("h-g-score", "h-rsi-d", "h-pe-c", "h-sec-donut", "h-vspike-c", "h-div-c", "h-heatmap-wrap"):
            self.assertNotIn(f'id="{gone}"', self.html)                         # removed from the site
        for kept in ("h-mktcap-c", "h-w52-c", "h-vol-c", "h-upside-c"):
            self.assertIn(f'id="{kept}"', self.home)
        self.assertIn("const HOME_CHARTS=new Set(['mktcap-c','w52-c','vol-c','upside-c']);", self.html)
        self.assertNotIn("api('/api/market/pe-vs-growth')", self.html)          # nothing fetched for charts that aren't shown
        self.assertNotIn("api('/api/market/rsi-distribution')", self.html)
        self.assertNotIn("api('/api/market/dividend-leaders", self.html)

    def test_back_returns_to_the_tab_the_index_was_opened_from(self):
        self.assertIn('<button class="idx-back" type="button" onclick="indexBack()">← Back</button>', self.html)
        self.assertIn("function indexBack(){const to=ivFrom;closeIndex();ivFrom='market';if(to&&to!=='market')goTab(to);}", self.html)

    def test_price_chart_tab_has_the_full_pulse_chart(self):
        charts = self.html[self.html.index('id="fss-charts"'):self.html.index('id="fss-financials"')]
        self.assertIn('<div id="fs-pro" class="pxc"></div>', charts)
        self.assertLess(charts.index('id="fs-pro"'), charts.index('id="rg-card"'))     # the chart comes first, then Today's Range
        for gone in ('px-c', 'volh-c', 'rsi-c', 'macd-c', 'px-wrap'):                   # the old Chart.js price, volume, RSI and MACD charts
            self.assertNotIn(f'id="{gone}"', self.html)
        self.assertIn('<script src="/lightweight-charts.js"></script>', self.html)
        self.assertIn("proChartLoad('fs-pro',curTick,{w52:w});", self.html)

    def test_overview_starts_with_the_simple_chart(self):
        ov = self.html[self.html.index('id="fss-overview"'):self.html.index('id="fss-charts"')]
        self.assertLess(ov.index('<div id="fs-simple"></div>'), ov.index('id="fs-met"'))
        self.assertIn("simpleChartLoad('fs-simple',ticker);", self.html)

    def test_indicators_people_can_choose_and_the_ones_on_at_first(self):
        keys = re.findall(r"\['(\w+)', '[^']+', '#[0-9a-f]{6}', '[^']+'(, 1)?", self.html[self.html.index('const PX_IND = ['):])
        names = [k for k, _ in keys][:12]
        self.assertEqual(names, ['sma20', 'sma50', 'sma200', 'ema20', 'boll', 'trend', 'sr', 'cross', 'w52', 'vol', 'rsi', 'macd'])
        self.assertEqual([k for k, auto in keys[:12] if auto], ['sma50', 'sma200', 'trend', 'sr', 'cross', 'w52', 'vol'])
        self.assertIn("'52-week high & low'", self.html)

    def test_index_page_chart_is_pulse(self):
        self.assertIn('<div id="iv-chart" style="position:absolute;inset:0"></div>', self.html)
        self.assertNotIn("charts['iv-chart']", self.html)
        self.assertIn("const {bars,from,intraday}=await pxBars(sym,per);", self.html)

    def test_sector_tiles_list_their_stocks_under_the_heatmap(self):
        market = self.html[self.html.index('id="page-market"'):self.html.index('id="page-ipos"')]
        self.assertLess(market.index('id="heatmap-wrap"'), market.index('<div class="sec-list" id="sec-list" hidden></div>'))
        self.assertIn("wrap.innerHTML=tiles('openSectorList');", self.html)
        self.assertIn('data-sec="${escapeHtml(s.sector)}" role="button" tabindex="0"', self.html)   # the sector name is never pasted into code
        self.assertIn("rows=await api('/api/stocks?sector='+encodeURIComponent(name)+'&limit=1000');", self.html)

    def test_no_tradingview_logo_or_text_under_charts_credit_on_about_us(self):
        self.assertNotIn('pxc-credit', self.html)
        self.assertIn('attributionLogo: false', self.html)
        self.assertNotIn('attributionLogo: !o.nologo', self.html)
        with open(os.path.join(_path.ROOT, 'settings.html'), encoding='utf-8') as f:
            settings = f.read()
        about = settings[settings.index('id="sec-about"'):]
        self.assertIn('Price charts by <a href="https://www.tradingview.com/"', about)

    def test_commodity_cards_open_their_own_window(self):
        self.assertIn('<div class="fsm cmm" id="cmm" role="dialog"', self.html)
        self.assertLess(self.html.index('id="cmm"'), self.html.index('id="fsm"'))         # the stock window opens on top of it
        self.assertIn('onclick="openCommodity(this.dataset.com)"', self.html)
        for part in ('id="cm-pro"', 'id="cm-ov"', 'id="cm-cos"'):
            self.assertIn(part, self.html)

    def test_the_market_tab_opens_an_index_in_place(self):
        self.assertIn('id="m-idx"', self.html)
        self.assertIn('<section class="idx-view" id="idx-view" hidden', self.html)
        self.assertIn('<div id="mkt-main">', self.html)
        self.assertIn("function openIndex(key)", self.html)
        self.assertIn("if(!can('market')){showUpgrade('market');return;}", self.html)
        self.assertIn("if(n!=='market'&&typeof closeIndex==='function')closeIndex(true);", self.html)      # leaving the tab closes it

    def test_kpi_cards_are_plain(self):
        sc = re.search(r"\n\.sc\{[^}]*\}", self.html).group(0)
        ic = re.search(r"\n\.ic\{[^}]*\}", self.html).group(0)
        self.assertNotIn("border-top", sc); self.assertNotIn("border-left", ic)
        self.assertIn(".sc-v.b,.sc-v.c,.sc-v.y,.sc-v.p", self.html)

    def test_short_titles_and_one_font(self):
        titles = re.findall(r'class="ctitle"[^>]*>([^<]*)<', self.html)
        self.assertFalse([t for t in titles if "—" in t], "no long 'Title — explanation' headings")
        self.assertNotIn("JetBrains", self.html)
        self.assertIn("--mono:'Inter'", self.html)

    def test_the_ai_stock_finder_line(self):
        self.assertNotIn("plain English", self.html.split("<script")[0])
        self.assertIn("Find the right stocks for you: describe what you want, or use the filters below.", self.html)

    def test_signals_are_green_red_or_silver(self):
        self.assertNotIn(":'var(--yellow)';", self.html)                           # no signal falls back to yellow
        self.assertNotIn("'Sell':'by'", self.html)
        self.assertIn("const sigTone=", self.html)

    def test_only_kpi_numbers_are_bold(self):
        self.assertIn(":where(body *:not(.nav):not(.nav *):not(button):not(select)){font-weight:400!important;}", self.html)
        self.assertIn(".sc-v,.ic-v,#iv-level,.fin-kv,.prof-val,.gscore{font-weight:600!important;}", self.html)
        self.assertIn("#fs-px,#fs-sym{font-weight:700!important;}", self.html)
        self.assertIn(".ai-title,h1,h2,h3", self.html)
        self.assertIn(".fsm .sc-v,.fsm .ic-v", self.html)                       # the stock window: only its price
        for name in ("settings.html", "admin.html"):
            with open(os.path.join(ROOT, name), encoding="utf-8") as f:
                other = f.read()
            self.assertIn(":where(body *:not(.top):not(.top *):not(button):not(select)){font-weight:400!important;}", other)
            self.assertNotIn("JetBrains", other)

    def test_economic_events_are_a_table_five_dates_a_page(self):
        self.assertIn("const ECO_DAYS=5;", self.html)
        self.assertIn('<table class="eco-t">', self.html)
        self.assertNotIn('class="eco-grid"', self.html)


if __name__ == "__main__":
    unittest.main()
