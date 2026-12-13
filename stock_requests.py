"""
Stock requests: people ask for stocks that aren't on Aymetrix yet, the server checks them, an administrator adds them.

How it works
  1. Someone types a stock we don't have and presses Enter: in the search bar, the Watchlist's add box, or the Add Transaction
     "Stock" box (there is no separate Request button). The server finds the real
     company on Yahoo's search (by ticker or by name: "lucid motors" finds LCID), notes that this person wants it, and starts
     checking it straight away in the background, so the search itself stays fast.
  2. The checks (run_checks) look at Yahoo and Nasdaq. To be added a stock must be on a US exchange, cost at least MIN_PRICE,
     be worth at least MIN_MARKET_CAP (an unknown value doesn't stop it), trade now, have prices that look right and be a real
     company (not a SPAC or shell): MUST_PASS. How much it trades, its years of prices and results, its news and whether there
     is enough history for a forecast are shown too, but only for the administrator to see. Within about half a minute the
     Admin Center shows it as "Passed: ready to add" or "Failed", with the reason.
  3. An administrator clicks Add. The stock is loaded into the database the same way every other stock is (prices, company
     details, fundamentals, dividends, analyst numbers, technical indicators, earnings dates, yearly results and news), and
     from then on the price worker and the daily jobs keep it up to date. Its first forecast comes with the next nightly
     prediction run, once it has enough price history.
  4. Everyone who searched for it or requested it gets a bell notification, with an "Add to Watchlist" button. Nothing is
     added to anyone's Watchlist unless they click it.

New listings (IPOs) pass the same way: they can't have years of prices or results yet, and those don't stop a stock.
The Admin Center also lists the IPOs of the last two months that aren't on Aymetrix (new_listings), so an administrator can
check and add them even if nobody asked. Nothing is ever added without an administrator clicking Add.

Every administrator gets a bell notification the moment someone asks for a stock (Enter on a search), and can
open the Admin Center from it. Failed stocks can be deleted from the list (they start fresh if someone asks again).

Limits: each person can start 10 new stocks in any 24 hours (searches and requests together; administrators have no limit).
Searching or requesting the same stock again is free. A stock is checked again automatically at most once a week, however
many people ask; an administrator can check one again at any time. Administrators see how many people asked, never who.

Tables (created the first time they are needed):
  stock_requests        one row per stock: name, exchange, suggested sector, status, the check results
  stock_request_users   who wanted which stock, and how (searched or requested); deleted with the account
  stock_request_events  the Admin Center's "Recent activity" list (kept 90 days)

Tests swap `store`, `sources`, `loader` and `run_later` for stand-ins.
"""
import json
import logging
import math
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

log = logging.getLogger("stock_requests")

DAILY_LIMIT = 10                   # new stocks one person can start in any 24 hours
LIMIT_WINDOW = 24 * 3600
RECHECK_AFTER = 7 * 24 * 3600      # a stock is checked again automatically at most once a week
STUCK_AFTER = 15 * 60              # a check or an add that hasn't finished after this long is started again
EVENT_DAYS = 90                    # how long the Recent activity list keeps things
LOOKUPS_PER_HOUR = 40              # Yahoo searches one person can cause in an hour (pressing Enter again and again)
MAX_QUERY = 60

# what a stock must have
MIN_PRICE = 1.0
MIN_MARKET_CAP = 100_000_000
MIN_AVG_VOLUME = 100_000
MIN_HISTORY_DAYS = 730             # two years of daily prices...
MIN_HISTORY_ROWS = 480             # ...with real trading days in them
FRESH_DAYS = 7                     # the last daily price must be at most this old (the stock still trades)
MIN_NEWS = 3
NEWS_DAYS = 30
MIN_RESULT_YEARS = 2
MODEL_ROWS = 200                   # the prediction model skips stocks with fewer daily prices than this (predict_aarya.py)
MAX_GAP = 0.60                     # today's price this far from the last close means mixed-up data (remove_broken_stocks.py)

# New listings: a company that started trading less than MIN_HISTORY_DAYS ago can't have two years of prices or results yet,
# so it gets lighter checks: it must trade on a US exchange now, be big enough, trade enough, have news, and not be a SPAC
# (a blank-check shell). Results and the forecast come later; the dashboard says when (dashboard.html, fsNewListing).
NEW_LISTINGS_DAYS = 60             # the Admin Center lists IPOs from this many days back that aren't on Aymetrix yet
SPAC_NAME = re.compile(r"\b(acquisition|merger|blank check|spac)\b|\b(corp|corporation|inc|ltd|co)\.?\s+[IVX]+$", re.I)
SHELL_INDUSTRY = "shell companies"         # Yahoo's industry for SPACs and other blank-check companies
# The checks a stock must pass to be added (run_checks): a US exchange, a price of at least MIN_PRICE, a company value of at
# least MIN_MARKET_CAP (an unknown value doesn't stop it), trading now, prices that look right, and a real company (not a
# SPAC or shell). The others (daily trading, years of prices and results, news, enough history for a forecast) are shown
# so the administrator can see them, but don't stop a stock: they are marked "info" and verdict() leaves them out.
MUST_PASS = ("exchange", "price", "market_cap", "trading", "data", "type")

US_EXCHANGES = {"NMS": "NASDAQ", "NGM": "NASDAQ", "NCM": "NASDAQ", "NAS": "NASDAQ", "NASDAQ": "NASDAQ",
                "NYQ": "NYSE", "NYS": "NYSE", "NYSE": "NYSE", "ASE": "NYSE American", "AMEX": "NYSE American",
                "NYSE AMERICAN": "NYSE American", "NYSEAMERICAN": "NYSE American"}

# The dashboard's sectors (tickers.py). The Admin Center offers these when adding a stock.
SECTORS = ["Technology", "Semiconductors", "Cloud & SaaS", "Healthcare", "Biotech", "Financials", "Banking", "Insurance",
           "Consumer Discretionary", "Consumer Staples", "Energy", "Automotive", "Media & Entertainment", "Retail", "Real Estate",
           "Utilities", "Industrials", "Aerospace & Defense", "Materials", "Crypto & Fintech", "Physical AI", "Robotics",
           "Commodities"]

STATUS_LABELS = {"checking": "Checking…", "ready": "Passed · ready to add", "failed": "Failed", "unchecked": "Couldn't finish checks",
                 "adding": "Adding…", "added": "Added", "declined": "Not adding"}
# the Admin Center's tabs: which statuses each one shows
TABS = {"ready": ("ready",), "checking": ("checking", "adding"), "failed": ("failed", "unchecked"), "added": ("added",),
        "declined": ("declined",)}

# what still needs an administrator: the number on the Admin button and the Stock requests tab
WAITING = ("ready", "checking", "adding", "failed", "unchecked")

_TICKER = re.compile(r"^[A-Z][A-Z0-9.\-]{0,9}$")
# Not shares: warrants (QSPC-WT, ABCDW), units (ABCD-U, ABCDU) and rights (ABCD-R) trade next to some companies' shares.
_NOT_SHARES = re.compile(r"[-.](W|WS|WT|U|UN|R|RT)$|^[A-Z]{4}[WUR]$")   # Nasdaq's 5th letter W/U/R: warrant, unit, right
_NOT_SHARES_NAME = re.compile(r"\b(warrants?|units?|rights?|WT|WS)\b\.?$|\bwarrant", re.I)


def is_share(symbol, name):
    """An ordinary share, not a warrant, unit or right."""
    return not _NOT_SHARES.search(symbol or "") and not _NOT_SHARES_NAME.search((name or "").strip())


class RequestError(Exception):
    """A problem the person can act on, worded for them."""
    keeps_connection = True

    def __init__(self, message, status=400):
        super().__init__(message)
        self.message, self.status = message, status


class SourceDown(Exception):
    """Yahoo's search couldn't be reached."""


# ── small helpers ──

def clean_query(q):
    q = " ".join(str(q or "").split())[:MAX_QUERY]
    return q if re.search(r"[A-Za-z0-9]", q) else ""


def clean_ticker(t):
    t = str(t or "").strip().upper()
    return t if _TICKER.match(t) else ""


def money(n):
    n = float(n)
    for size, unit in ((1e12, "T"), (1e9, "B"), (1e6, "M")):
        if abs(n) >= size:
            return f"${n / size:.1f}{unit}"
    return f"${n:,.0f}"


def shares(n):
    n = float(n)
    if n >= 1e6:
        return f"{n / 1e6:.1f}M".replace(".0M", "M")
    if n >= 1e3:
        return f"{n / 1e3:.0f}K"
    return f"{n:.0f}"


def _num(v):
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(v) or math.isinf(v) else v


def suggest_sector(yahoo_sector, industry):
    """Yahoo's sector and industry -> the closest of the dashboard's sectors. The administrator can change it before adding."""
    s, i = (yahoo_sector or "").lower(), (industry or "").lower()
    if "semiconductor" in i:
        return "Semiconductors"
    if s == "technology":
        return "Cloud & SaaS" if "software" in i else "Technology"
    if s == "communication services":
        return "Media & Entertainment" if any(w in i for w in ("entertainment", "broadcast", "publish", "gaming", "advertis")) else "Technology"
    if s == "healthcare":
        return "Biotech" if "biotech" in i else "Healthcare"
    if s == "financial services":
        if "bank" in i:
            return "Banking"
        if "insurance" in i:
            return "Insurance"
        return "Financials"
    if s == "consumer cyclical":
        if "auto" in i:
            return "Automotive"
        if "retail" in i or "department store" in i:
            return "Retail"
        return "Consumer Discretionary"
    if s == "consumer defensive":
        return "Retail" if ("grocery" in i or "discount store" in i) else "Consumer Staples"
    if s == "industrials":
        return "Aerospace & Defense" if "aerospace" in i or "defense" in i else "Industrials"
    if s == "basic materials":
        return "Commodities" if any(w in i for w in ("gold", "silver", "precious")) else "Materials"
    return {"energy": "Energy", "utilities": "Utilities", "real estate": "Real Estate"}.get(s, "")


# ── where the data comes from (tests replace this) ──

class YahooSources:
    """Yahoo's search, prices and news, and Nasdaq's financial statements. Every one of these answers our server on Render
    (Yahoo refuses only its per-stock "details" call there, which nothing here uses)."""

    def search(self, q):
        """US-listed common stocks matching a ticker or a company name, best match first."""
        import yfinance as yf
        try:
            s = yf.Search(q, max_results=10, news_count=0, lists_count=0, recommended=0, timeout=10, raise_errors=True)
            if not s.response:                                # Yahoo answered with something that wasn't search results
                raise SourceDown("no answer")
            found = s.quotes or []
        except SourceDown:
            raise
        except Exception as e:
            raise SourceDown(str(e)[:120])
        out = []
        for x in found:
            if str(x.get("quoteType") or "").upper() != "EQUITY":
                continue
            ex = US_EXCHANGES.get(str(x.get("exchange") or "").upper()) or US_EXCHANGES.get(str(x.get("exchDisp") or "").upper())
            sym = clean_ticker(x.get("symbol"))
            name = (x.get("longname") or x.get("shortname") or sym or "").strip()
            if not ex or not sym or not is_share(sym, name) or not is_share(sym, x.get("shortname")):
                continue
            out.append({"ticker": sym, "name": name, "exchange": ex,
                        "yahoo_sector": x.get("sectorDisp") or x.get("sector") or "", "industry": x.get("industryDisp") or x.get("industry") or ""})
        return out

    def history(self, ticker):
        import yfinance as yf
        h = yf.Ticker(ticker).history(period="5y", auto_adjust=True, timeout=30)
        return h.dropna(subset=["Close"]) if h is not None and not h.empty else None

    def quote(self, ticker):
        from yahoo_batch import _one_batch, reset_yahoo_key
        for attempt in (1, 2):
            try:
                return _one_batch([ticker]).get(ticker) or {}
            except Exception:
                reset_yahoo_key()
                if attempt == 1:
                    time.sleep(3)
        return None

    def shares(self, ticker):
        """Shares outstanding from Nasdaq (answers our server on Render), for the company value when Yahoo's is refused."""
        try:
            import company_profile
            return (company_profile.holders(ticker) or {}).get("shares_outstanding")
        except Exception:
            return None

    def market_cap(self, ticker):
        """The company value from Nasdaq's quote page (it has one for new listings too), else from Yahoo's chart data."""
        try:
            import requests
            import company_profile
            r = requests.get(f"https://api.nasdaq.com/api/quote/{ticker.replace('-', '.')}/summary", params={"assetclass": "stocks"},
                             headers=company_profile.NASDAQ_HEADERS, timeout=10)
            r.raise_for_status()
            data = ((r.json() or {}).get("data") or {}).get("summaryData") or {}
            v = company_profile.number((data.get("MarketCap") or {}).get("value"))
            if v and v > 0:
                return v
        except Exception:
            pass
        try:
            import yfinance as yf
            v = yf.Ticker(ticker).fast_info.get("marketCap")
            return v if _num(v) and v > 0 else None
        except Exception:
            return None

    def news_times(self, ticker):
        """When each recent headline about the stock was published (UTC), from Yahoo's news and its RSS feed."""
        import news_store
        import yfinance as yf
        seen, out = set(), []
        try:
            for a in news_store.fetch(news_store.stock_feed(ticker), "Yahoo Finance"):
                key = news_store.title_key(a["title"])
                if key not in seen and a.get("published_at"):
                    seen.add(key)
                    out.append(a["published_at"])
        except Exception:
            pass
        try:
            for item in yf.Ticker(ticker).news or []:
                c = item.get("content") or {}
                title, when = (c.get("title") or item.get("title") or ""), (c.get("pubDate") or c.get("displayTime"))
                key = news_store.title_key(title) if title else None
                if not key or key in seen:
                    continue
                ts = None
                if when:
                    try:
                        ts = datetime.fromisoformat(str(when).replace("Z", "+00:00")).astimezone(timezone.utc).replace(tzinfo=None)
                    except ValueError:
                        ts = None
                elif item.get("providerPublishTime"):
                    ts = datetime.fromtimestamp(int(item["providerPublishTime"]), timezone.utc).replace(tzinfo=None)
                if ts:
                    seen.add(key)
                    out.append(ts)
        except Exception:
            pass
        return out

    def result_years(self, ticker):
        """How many yearly financial results there are (Nasdaq's statements, or Yahoo's)."""
        try:
            import company_profile
            years = company_profile.financials(ticker) or []
            n = sum(1 for y in years if y.get("revenue") is not None or y.get("net_income") is not None)
            if n:
                return n
        except Exception:
            pass
        try:
            import yfinance as yf
            stmt = yf.Ticker(ticker).income_stmt
            return 0 if stmt is None or stmt.empty else int(stmt.shape[1])
        except Exception:
            return None


sources = YahooSources()


# ── the checks ──

def run_checks(info, src=None, now=None):
    """Every check for one stock: [{key, label, ok, value}], ok True / False, or None when the data couldn't be fetched."""
    src = src or sources
    now = now or datetime.now(timezone.utc).replace(tzinfo=None)
    t = info["ticker"]
    out = []

    def add(key, label, ok, value):
        out.append({"key": key, "label": label, "ok": ok, "value": value})

    ex = US_EXCHANGES.get(str(info.get("exchange") or "").upper())
    add("exchange", "Exchange", bool(ex), ex or (info.get("exchange") or "Not a US exchange"))

    try:
        hist = src.history(t)
    except Exception as e:
        log.warning("Price history for %s failed: %s", t, e)
        hist = False                                    # False: couldn't ask; None: Yahoo has none
    try:
        quote = src.quote(t)
    except Exception:
        quote = None

    rows = 0 if hist is None or hist is False else len(hist)
    closes = hist["Close"] if rows else None
    last_close = _num(closes.iloc[-1]) if rows else None
    last_day = hist.index[-1].date() if rows else None
    first_day = hist.index[0].date() if rows else None
    price = _num((quote or {}).get("regularMarketPrice")) or last_close

    if price is None:
        add("price", "Price", None if hist is False else False, "No price")
    else:
        add("price", "Price", price >= MIN_PRICE, f"${price:,.2f}")

    # Company value: Yahoo's own number when Yahoo answers, otherwise shares outstanding (Nasdaq) x today's price, which is
    # how the company value is worked out anyway.
    cap = _num((quote or {}).get("marketCap"))
    if cap is None and price:
        try:
            n = _num(src.shares(t))
        except Exception:
            n = None
        cap = n * price if n else None
    if cap is None and hasattr(src, "market_cap"):          # a new company: no shareholder filings yet, so Nasdaq's quote
        try:
            cap = _num(src.market_cap(t))
        except Exception:
            cap = None
    if cap is None:
        add("market_cap", "Company value", None, "Company value unknown")
    else:
        add("market_cap", "Company value", cap >= MIN_MARKET_CAP, money(cap))

    vol = None
    if rows and "Volume" in hist:
        recent = hist["Volume"].tail(63)
        vol = _num(recent.mean()) if len(recent) else None
    vol = vol if vol is not None else _num((quote or {}).get("averageDailyVolume3Month"))
    if vol is None:
        add("volume", "Daily trading", None, "Trading unknown")
    else:
        add("volume", "Daily trading", vol >= MIN_AVG_VOLUME, f"{shares(vol)}/day")

    # trading now: a price in the last FRESH_DAYS days
    fresh = bool(last_day) and (now.date() - last_day).days <= FRESH_DAYS
    if hist is False:
        add("trading", "Trading now", None, "Couldn't check")
    else:
        add("trading", "Trading now", fresh, f"Last traded {last_day:%d %b %Y}" if last_day else "No trades found")

    span = (last_day - first_day).days if rows else 0
    new = bool(rows) and span < MIN_HISTORY_DAYS and (now.date() - first_day).days < MIN_HISTORY_DAYS
    if hist is False:
        add("history", "Price history", None, "Couldn't check")
    elif new:
        add("history", "Price history", True, f"New listing · trading since {first_day:%d %b %Y}")
        out[-1].update(new=True, since=first_day.isoformat())
    else:
        years = span / 365.25
        text = "No prices" if not rows else ("5+ yrs prices" if years >= 4.9 else f"{years:.1f} yrs prices".replace(".0 yrs", " yrs"))
        add("history", "Price history", span >= MIN_HISTORY_DAYS and rows >= MIN_HISTORY_ROWS, text)

    try:
        cutoff = now - timedelta(days=NEWS_DAYS)
        n = sum(1 for ts in (src.news_times(t) or []) if ts and ts >= cutoff)
        add("news", "News", n >= MIN_NEWS, f"{n} news in {NEWS_DAYS} days")
    except Exception:
        add("news", "News", None, "News unknown")

    try:
        years = src.result_years(t)
    except Exception:
        years = None
    if years is None:
        add("results", "Results", None, "Results unknown")
    elif new and years < MIN_RESULT_YEARS:
        add("results", "Results", True, f"{years} yrs results (new listing)" if years else "Results come later (new listing)")
    else:
        add("results", "Results", years >= MIN_RESULT_YEARS, f"{years} yrs results")

    # prices that look right: today's price not wildly off the last close, and no zero or negative closes
    if hist is False:
        add("data", "Price data", None, "Couldn't check")
    else:
        clean = closes[closes > 0] if rows else []
        sane = (not (price and last_close) or abs(price / last_close - 1) <= MAX_GAP) and len(clean) == rows
        add("data", "Price data", sane, "Prices look right" if sane else "Price data looks wrong")
        if rows >= MODEL_ROWS:
            add("prediction", "Forecast", True, "Enough history for a forecast")
        else:
            weeks = math.ceil((MODEL_ROWS - rows) / 5)
            add("prediction", "Forecast", False, f"Forecast in about {weeks} weeks")

    spac = bool(SPAC_NAME.search(str(info.get("name") or ""))) or str(info.get("industry") or "").strip().lower() == SHELL_INDUSTRY
    share = is_share(t, info.get("name"))
    add("type", "Company type", not spac and share,
        "SPAC or shell company" if spac else "Warrant, unit or right, not a share" if not share else "Operating company")
    for c in out:                                           # shown for the administrator, but never what stops a stock
        if c["key"] not in MUST_PASS:
            c["info"] = True
    return out


def verdict(checks):
    """failed: a must-pass check failed. unchecked: a must-pass check couldn't be done (an unknown company value is
    fine). ready: the administrator can add it. The other checks (marked "info") never decide."""
    must = [c for c in checks if c["key"] in MUST_PASS]
    if any(c["ok"] is False for c in must):
        return "failed"
    if any(c["ok"] is None and c["key"] != "market_cap" for c in must):
        return "unchecked"
    return "ready"


def some_unknown(checks):
    """A stock that passed with a detail we couldn't find (Passed · some details unknown)."""
    return any(c.get("ok") is None for c in checks)


# ── the database ──

TABLES = {
    "stock_requests": """CREATE TABLE IF NOT EXISTS stock_requests (
  ticker VARCHAR(20) NOT NULL,
  company_name VARCHAR(200) NOT NULL DEFAULT '',
  exchange VARCHAR(40) NOT NULL DEFAULT '',
  yahoo_sector VARCHAR(60) NOT NULL DEFAULT '',
  industry VARCHAR(100) NOT NULL DEFAULT '',
  sector VARCHAR(50) NOT NULL DEFAULT '',
  status VARCHAR(12) NOT NULL DEFAULT 'checking',
  checks TEXT NULL,
  note VARCHAR(300) NOT NULL DEFAULT '',
  check_started INT NULL,
  checked_at INT NULL,
  check_seconds INT NULL,
  first_seen INT NOT NULL,
  last_seen INT NOT NULL,
  decided_at INT NULL,
  decided_by INT NULL,
  added_at INT NULL,
  PRIMARY KEY (ticker),
  KEY idx_stock_requests_status (status)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
    "stock_request_users": """CREATE TABLE IF NOT EXISTS stock_request_users (
  id INT NOT NULL AUTO_INCREMENT,
  ticker VARCHAR(20) NOT NULL,
  user_id INT NOT NULL,
  how VARCHAR(10) NOT NULL,
  created_at INT NOT NULL,
  notified_at INT NULL DEFAULT NULL,
  PRIMARY KEY (id),
  UNIQUE KEY uq_stock_request_user (ticker, user_id),
  KEY idx_stock_request_users_user (user_id, created_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
    "stock_request_events": """CREATE TABLE IF NOT EXISTS stock_request_events (
  id INT NOT NULL AUTO_INCREMENT,
  ticker VARCHAR(20) NOT NULL,
  kind VARCHAR(20) NOT NULL,
  detail VARCHAR(200) NOT NULL DEFAULT '',
  created_at INT NOT NULL,
  PRIMARY KEY (id),
  KEY idx_stock_request_events_at (created_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
}

_ROW_COLS = ("ticker, company_name, exchange, yahoo_sector, industry, sector, status, checks, note, check_started, checked_at, "
             "check_seconds, first_seen, last_seen, decided_at, decided_by, added_at")
_UPDATABLE = {"company_name", "exchange", "yahoo_sector", "industry", "sector", "status", "checks", "note", "check_started",
              "checked_at", "check_seconds", "last_seen", "decided_at", "decided_by", "added_at"}


class MySQLRequestStore:
    def __init__(self):
        self._ready = False
        self._lock = threading.Lock()

    def _run(self, work):
        import dbpool
        with dbpool.borrow() as conn:
            if not self._ready:
                with self._lock:
                    if not self._ready:
                        cur = conn.cursor()
                        for ddl in TABLES.values():
                            cur.execute(ddl)
                        conn.commit()
                        self._ready = True
            return work(conn)

    def _rows(self, sql, params=()):
        def work(conn):
            cur = conn.cursor(dictionary=True)
            cur.execute(sql, params)
            return cur.fetchall()
        return self._run(work)

    def _write(self, sql, params=()):
        def work(conn):
            cur = conn.cursor()
            cur.execute(sql, params)
            conn.commit()
            return cur.rowcount
        return self._run(work)

    def get(self, ticker):
        rows = self._rows(f"SELECT {_ROW_COLS} FROM stock_requests WHERE ticker = %s", (ticker,))
        return rows[0] if rows else None

    def create(self, row):
        """Adds the stock unless it is already there (two people at once). True when this call added it."""
        cols = list(row)
        return self._write(f"INSERT IGNORE INTO stock_requests ({', '.join(cols)}) VALUES ({', '.join(['%s'] * len(cols))})",
                           [row[c] for c in cols]) == 1

    def update(self, ticker, only_if_status=None, **fields):
        fields = {k: v for k, v in fields.items() if k in _UPDATABLE}
        if not fields:
            return 0
        sql = f"UPDATE stock_requests SET {', '.join(f'{k} = %s' for k in fields)} WHERE ticker = %s"
        params = [*fields.values(), ticker]
        if only_if_status:
            sql += f" AND status IN ({', '.join(['%s'] * len(only_if_status))})"
            params += list(only_if_status)
        return self._write(sql, params)

    def interest(self, ticker, user_id):
        rows = self._rows("SELECT how, created_at FROM stock_request_users WHERE ticker = %s AND user_id = %s", (ticker, user_id))
        return rows[0] if rows else None

    def add_interest(self, ticker, user_id, how, now):
        return self._write("INSERT IGNORE INTO stock_request_users (ticker, user_id, how, created_at) VALUES (%s, %s, %s, %s)",
                           (ticker, user_id, how, now)) == 1

    def set_how(self, ticker, user_id, how):
        return self._write("UPDATE stock_request_users SET how = %s WHERE ticker = %s AND user_id = %s", (how, ticker, user_id))

    def started_since(self, user_id, since):
        """When this person started each new stock since `since` (seconds), oldest first."""
        return [int(r["created_at"]) for r in self._rows(
            "SELECT created_at FROM stock_request_users WHERE user_id = %s AND created_at >= %s ORDER BY created_at", (user_id, since))]

    def have(self, tickers):
        """Which of these the dashboard already has (with a price)."""
        if not tickers:
            return set()
        rows = self._rows(f"SELECT ticker FROM stocks_live WHERE current_price IS NOT NULL AND ticker IN ({', '.join(['%s'] * len(tickers))})",
                          list(tickers))
        return {str(r["ticker"]).upper() for r in rows}

    def all_with_counts(self):
        return self._rows(f"""SELECT {', '.join('r.' + c.strip() for c in _ROW_COLS.split(','))},
              (SELECT COUNT(*) FROM stock_request_users u WHERE u.ticker = r.ticker AND u.how = 'search') AS searched,
              (SELECT COUNT(*) FROM stock_request_users u WHERE u.ticker = r.ticker AND u.how = 'request') AS requested,
              (SELECT COUNT(*) FROM stock_request_users u WHERE u.ticker = r.ticker AND u.notified_at IS NOT NULL) AS notified
            FROM stock_requests r ORDER BY r.last_seen DESC LIMIT 500""")

    def for_user(self, user_id):
        return self._rows("""SELECT u.ticker, u.how, u.created_at, r.company_name, r.status
            FROM stock_request_users u LEFT JOIN stock_requests r ON r.ticker = u.ticker
            WHERE u.user_id = %s ORDER BY u.created_at DESC LIMIT 200""", (user_id,))

    def waiting(self):
        rows = self._rows("SELECT COUNT(*) AS n FROM stock_requests WHERE status IN ('ready', 'checking', 'adding', 'failed', 'unchecked')")
        return int(rows[0]["n"]) if rows else 0

    def people(self, ticker):
        rows = self._rows("SELECT COUNT(*) AS n FROM stock_request_users WHERE ticker = %s", (ticker,))
        return int(rows[0]["n"]) if rows else 0

    def delete(self, ticker):
        """The stock and who asked for it. Its lines in Recent activity stay."""
        def work(conn):
            cur = conn.cursor()
            cur.execute("DELETE FROM stock_request_users WHERE ticker = %s", (ticker,))
            cur.execute("DELETE FROM stock_requests WHERE ticker = %s", (ticker,))
            conn.commit()
            return cur.rowcount
        return self._run(work)

    def delete_event(self, event_id):
        return self._write("DELETE FROM stock_request_events WHERE id = %s", (int(event_id),))

    def clear_events(self):
        return self._write("DELETE FROM stock_request_events")

    def waiting_users(self, ticker):
        return [int(r["user_id"]) for r in self._rows(
            "SELECT user_id FROM stock_request_users WHERE ticker = %s AND notified_at IS NULL", (ticker,))]

    def mark_notified(self, ticker, user_ids, now):
        if not user_ids:
            return 0
        return self._write(f"UPDATE stock_request_users SET notified_at = %s WHERE ticker = %s AND user_id IN ({', '.join(['%s'] * len(user_ids))})",
                           (now, ticker, *user_ids))

    def add_event(self, ticker, kind, detail, now):
        self._write("INSERT INTO stock_request_events (ticker, kind, detail, created_at) VALUES (%s, %s, %s, %s)",
                    (ticker, kind, str(detail or "")[:200], now))

    def events(self, limit, since):
        self._write("DELETE FROM stock_request_events WHERE created_at < %s", (since,))
        return self._rows("SELECT id, ticker, kind, detail, created_at FROM stock_request_events ORDER BY id DESC LIMIT %s", (int(limit),))


store = MySQLRequestStore()


# ── running things in the background ──
# Two at a time: a check is mostly waiting for Yahoo, and the web server has little memory to spare.
_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="stock-request")
_busy = set()
_busy_lock = threading.Lock()


def run_later(fn, *args):
    _pool.submit(fn, *args)


def _once(key, fn, *args):
    """Run fn in the background unless the same job is already running."""
    with _busy_lock:
        if key in _busy:
            return False
        _busy.add(key)

    def job():
        try:
            fn(*args)
        except Exception:
            log.exception("Stock request job %s failed", key)
        finally:
            with _busy_lock:
                _busy.discard(key)
    run_later(job)
    return True


def _now(now):
    return int(time.time() if now is None else now)


def _event(ticker, kind, detail, now):
    try:
        store.add_event(ticker, kind, detail, now)
    except Exception as e:                                   # noqa: BLE001 - the list is a convenience
        log.warning("Could not record %s for %s: %s", kind, ticker, e)


def start_check(ticker, now=None):
    now = _now(now)
    store.update(ticker, status="checking", check_started=now, note="")
    _once(("check", ticker), _check_job, ticker)


def _check_job(ticker):
    row = store.get(ticker)
    if not row:
        return
    started = time.time()
    try:
        checks = run_checks({"ticker": ticker, "exchange": row.get("exchange"), "name": row.get("company_name"),
                             "industry": row.get("industry")})
        status, note = verdict(checks), ""
    except Exception:                                        # noqa: BLE001
        log.exception("Checking %s failed", ticker)
        checks, status, note = [], "unchecked", "The checks stopped with an error. Try Check again in a few minutes."
    took = max(1, int(round(time.time() - started)))
    done = int(time.time())
    if not store.update(ticker, only_if_status=("checking",), status=status, checks=json.dumps(checks), note=note,
                        checked_at=done, check_seconds=took):
        return                                               # an administrator decided meanwhile
    if status == "ready":
        _event(ticker, "checked", f"passed all checks in {took} sec", done)
    elif status == "failed":
        _event(ticker, "checked", "failed: " + ", ".join(c["label"].lower() for c in checks if c["ok"] is False), done)
    else:
        _event(ticker, "checked", "couldn't finish the checks", done)


# ── people asking for a stock ──

_lookups = {}                       # query -> (time, candidates): Yahoo is asked once for the same words within 10 minutes
_lookup_lock = threading.Lock()
_user_lookups = {}                  # user id -> times they made us ask Yahoo (for LOOKUPS_PER_HOUR)


def lookup(q, user_id=None, now=None):
    now = time.time() if now is None else now
    key = q.lower()
    with _lookup_lock:
        hit = _lookups.get(key)
        if hit and now - hit[0] < 600:
            return hit[1]
        if user_id is not None:
            recent = [t for t in _user_lookups.get(user_id, []) if now - t < 3600]
            if len(recent) >= LOOKUPS_PER_HOUR:
                raise RequestError("You've searched for new stocks a lot in the last hour. Please try again a little later.", 429)
            _user_lookups[user_id] = recent + [now]
    found = sources.search(q)
    with _lookup_lock:
        if len(_lookups) > 500:
            _lookups.clear()
        _lookups[key] = (now, found)
    return found


def _usage(user_id, is_admin, now):
    """(new stocks left in the 24 hours, hours until another one frees up)."""
    if is_admin:
        return None, 0
    started = store.started_since(user_id, now - LIMIT_WINDOW)
    left = max(0, DAILY_LIMIT - len(started))
    wait = math.ceil((started[0] + LIMIT_WINDOW - now) / 3600) if started and not left else 0
    return left, max(wait, 1) if not left else 0


def _note(user_id, info, how, is_admin, now):
    """Remember that this person wants this stock. Returns (outcome, left, wait_hours): outcome is "new" (counted, and a check
    started if needed), "upgraded" (searched before, requested now), "already", or "limit"."""
    t = info["ticker"]
    had = store.interest(t, user_id)
    if had:
        if how == "request" and had.get("how") == "search":
            store.set_how(t, user_id, "request")
            store.update(t, last_seen=now)
            _event(t, "requested", "", now)
            tell_admins(t, info.get("name") or t, "request", now)
            return ("upgraded",) + _usage(user_id, is_admin, now)
        return ("already",) + _usage(user_id, is_admin, now)
    left, wait = _usage(user_id, is_admin, now)
    if left == 0:
        return "limit", 0, wait
    created = store.create({"ticker": t, "company_name": info.get("name") or t, "exchange": info.get("exchange") or "",
                            "yahoo_sector": info.get("yahoo_sector") or "", "industry": info.get("industry") or "",
                            "sector": suggest_sector(info.get("yahoo_sector"), info.get("industry")), "status": "checking",
                            "check_started": now, "first_seen": now, "last_seen": now})
    store.add_interest(t, user_id, how, now)
    _event(t, "searched" if how == "search" else "requested", "", now)
    if created:
        _once(("check", t), _check_job, t)
    else:
        row = store.get(t) or {}
        store.update(t, last_seen=now)
        st = row.get("status")
        stale = now - int(row.get("checked_at") or 0) >= RECHECK_AFTER
        stuck = st == "checking" and now - int(row.get("check_started") or 0) >= STUCK_AFTER
        if (st in ("ready", "failed", "unchecked") and stale) or stuck:
            start_check(t, now)
    tell_admins(t, info.get("name") or t, how, now)
    left, wait = _usage(user_id, is_admin, now)
    return "new", left, wait


def _nth(n):
    return f"{n}{'th' if 10 <= n % 100 <= 20 else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')}"


def admin_ids():
    import auth
    return [int(u["id"]) for u in auth.store.list_users() if u.get("is_admin") and u.get("status") == "approved"]


def tell_admins(ticker, name, how, now):
    """A bell notification for every administrator, the moment someone asks for a stock. It never says who asked."""
    try:
        import support
        row = store.get(ticker) or {}
        st = row.get("status")
        if st in ("declined", "added"):
            return 0
        n = store.people(ticker)
        who = "Someone " + ("requested" if how == "request" else "looked for")
        count = f", {_nth(n)} person asking" if n > 1 else ""
        state = {"ready": "It passed its checks: ready to add.", "failed": "It failed its checks earlier.",
                 "unchecked": "Its checks couldn't finish earlier."}.get(st, "Checking it now.")
        title = f"{ticker} {'requested' if how == 'request' else 'searched'}"
        body = f"{who} {name} ({ticker}){count}. {state}"
        sent = 0
        for uid in admin_ids():
            try:
                support.store.add_notice(uid, "stock_admin", title, body, "/admin#stocks", now)
                sent += 1
            except Exception as e:                           # noqa: BLE001
                log.error("Could not tell administrator %s about %s: %s", uid, ticker, e)
        return sent
    except Exception as e:                                   # noqa: BLE001 - never stops the person's search
        log.error("Could not tell the administrators about %s: %s", ticker, e)
        return 0


def _public(info):
    return {"ticker": info["ticker"], "name": info.get("name") or info["ticker"], "exchange": info.get("exchange") or ""}


def search(user_id, q, is_admin=False, now=None):
    """Enter pressed on a search that found nothing on Aymetrix. Finds the real stock, notes the interest and starts the checks."""
    now = _now(now)
    q = clean_query(q)
    if not q:
        raise RequestError("Type a ticker or a company name.")
    try:
        found = lookup(q, user_id, now)
    except SourceDown:
        return {"status": "unavailable", "query": q}
    if not found:
        return {"status": "not_found", "query": q}
    exact = [f for f in found if f["ticker"] == q.upper()]          # "ANT" means ANT, even if a name contains "ant"
    found = exact + [f for f in found if f["ticker"] != q.upper()]
    have = store.have([f["ticker"] for f in found[:4]])
    top = found[0]
    if top["ticker"] in have:
        return {"status": "have", "query": q, "stock": _public(top)}
    others = [_public(f) for f in found[1:4] if f["ticker"] not in have][:2]
    outcome, left, wait = _note(user_id, top, "search", is_admin, now)
    had = store.interest(top["ticker"], user_id) or {}
    return {"status": "limit" if outcome == "limit" else "noted", "query": q, "stock": _public(top), "others": others,
            "requested": had.get("how") == "request", "left": left, "wait_hours": wait, "daily_limit": DAILY_LIMIT}


def request(user_id, ticker, is_admin=False, now=None):
    """The Request button."""
    now = _now(now)
    t = clean_ticker(ticker)
    if not t:
        raise RequestError("That isn't a ticker.")
    try:
        found = lookup(t, user_id, now)
    except SourceDown:
        raise RequestError("We couldn't reach our stock data source just now. Please try again in a minute.", 503)
    info = next((f for f in found if f["ticker"] == t), None)
    if not info:
        raise RequestError(f"{t} isn't a stock listed on a US exchange, so we can't add it.", 404)
    if t in store.have([t]):
        return {"status": "have", "stock": _public(info)}
    outcome, left, wait = _note(user_id, info, "request", is_admin, now)
    if outcome == "limit":
        return {"status": "limit", "stock": _public(info), "left": 0, "wait_hours": wait, "daily_limit": DAILY_LIMIT}
    return {"status": "already" if outcome == "already" else "requested", "stock": _public(info), "left": left, "wait_hours": wait,
            "daily_limit": DAILY_LIMIT}


def mine(user_id):
    """Settings → My stock requests."""
    out = []
    for r in store.for_user(user_id):
        st = r.get("status") or "checking"
        state = "added" if st == "added" else "declined" if st == "declined" else "reviewing"
        out.append({"ticker": r["ticker"], "company_name": r.get("company_name") or r["ticker"],
                    "how": "requested" if r.get("how") == "request" else "searched", "at": int(r["created_at"]), "state": state,
                    "label": {"added": "Added", "declined": "Not added", "reviewing": "Being reviewed"}[state]})
    return out


# ── the Admin Center ──

def _view(r):
    try:
        checks = json.loads(r.get("checks") or "[]")
    except ValueError:
        checks = []
    st = r.get("status") or "checking"
    return {"ticker": r["ticker"], "company_name": r.get("company_name") or r["ticker"], "exchange": r.get("exchange") or "",
            "sector": r.get("sector") or "", "yahoo_sector": r.get("yahoo_sector") or "", "industry": r.get("industry") or "",
            "status": st, "status_label": "Passed · some details unknown" if st == "ready" and some_unknown(checks) else STATUS_LABELS.get(st, st),
            "checks": checks, "note": r.get("note") or "",
            "checked_at": r.get("checked_at"), "check_seconds": r.get("check_seconds"), "first_seen": r.get("first_seen"),
            "last_seen": r.get("last_seen"), "added_at": r.get("added_at"), "searched": int(r.get("searched") or 0),
            "requested": int(r.get("requested") or 0), "notified": int(r.get("notified") or 0)}


def waiting_count():
    """Stocks waiting for an administrator: ready to add, still being checked or added, or failed and not deleted yet."""
    try:
        return store.waiting()
    except Exception:                                        # noqa: BLE001 - never stops the Admin button's other numbers
        return 0


def admin_list(now=None):
    now = _now(now)
    rows = store.all_with_counts()
    for r in rows:                                          # restart anything a server restart interrupted
        if r.get("status") == "checking" and now - int(r.get("check_started") or 0) >= STUCK_AFTER:
            start_check(r["ticker"], now)
            r["status"], r["check_started"] = "checking", now
        elif r.get("status") == "adding" and now - int(r.get("decided_at") or 0) >= STUCK_AFTER:
            store.update(r["ticker"], only_if_status=("adding",), status="ready", note="Adding didn't finish. Click Add again.")
            r["status"], r["note"] = "ready", "Adding didn't finish. Click Add again."
    items = [_view(r) for r in rows]
    counts = {tab: sum(1 for i in items if i["status"] in sts) for tab, sts in TABS.items()}
    counts["all"] = len(items)
    counts["waiting"] = sum(1 for i in items if i["status"] in WAITING)
    try:
        events = [{"id": int(e["id"]), "ticker": e["ticker"], "kind": e["kind"], "detail": e.get("detail") or "", "at": int(e["created_at"])}
                  for e in store.events(12, now - EVENT_DAYS * 86400)]
    except Exception:
        events = []
    rules = {"daily_limit": DAILY_LIMIT, "min_price": MIN_PRICE, "min_market_cap": MIN_MARKET_CAP, "min_volume": MIN_AVG_VOLUME,
             "min_history_years": MIN_HISTORY_DAYS // 365, "min_news": MIN_NEWS, "news_days": NEWS_DAYS,
             "min_result_years": MIN_RESULT_YEARS, "model_rows": MODEL_ROWS, "new_listings_days": NEW_LISTINGS_DAYS,
             "must_pass": list(MUST_PASS)}
    return {"requests": items, "counts": counts, "events": events, "sectors": SECTORS, "rules": rules}


def _must(ticker):
    t = clean_ticker(ticker)
    row = store.get(t) if t else None
    if not row:
        raise RequestError("That stock isn't on the requested list.", 404)
    return t, row


def admin_add(admin_id, ticker, sector, now=None):
    now = _now(now)
    t, row = _must(ticker)
    if sector not in SECTORS:
        raise RequestError("Choose the sector the stock belongs to.")
    if row["status"] != "ready":
        raise RequestError({"adding": f"{t} is being added already.", "added": f"{t} is already on Aymetrix."}.get(
            row["status"], f"{t} hasn't passed every check, so it can't be added."), 409)
    if not store.update(t, only_if_status=("ready",), status="adding", sector=sector, decided_at=now, decided_by=admin_id, note=""):
        raise RequestError(f"{t} changed just now. Refresh and try again.", 409)
    _once(("add", t), _add_job, t, admin_id)
    return {"ticker": t, "state": "adding"}


# Called after a stock is added, so the web server's own copies of the stock list are refreshed (api.py sets it).
after_add = []


def _add_job(ticker, admin_id):
    row = store.get(ticker)
    if not row or row.get("status") != "adding":
        return
    try:
        loader(ticker, row)
    except Exception as e:                                   # noqa: BLE001
        log.exception("Adding %s failed", ticker)
        msg = e.message if isinstance(e, RequestError) else "Loading its data failed. Click Add again in a few minutes."
        store.update(ticker, only_if_status=("adding",), status="ready", note=msg[:300])
        _event(ticker, "add_failed", msg[:120], int(time.time()))
        return
    now = int(time.time())
    store.update(ticker, status="added", added_at=now, note="")
    for fn in after_add:
        try:
            fn(ticker)
        except Exception:                                    # noqa: BLE001
            log.exception("After-add step failed for %s", ticker)
    told = notify(ticker, row.get("company_name") or ticker, now)
    _event(ticker, "added", f"{told} {'person' if told == 1 else 'people'} notified", now)


def notify(ticker, name, now):
    """A bell notification for everyone who searched for or requested the stock."""
    import support
    users = store.waiting_users(ticker)
    done = []
    for uid in users:
        try:
            support.store.add_notice(uid, "stock", f"{ticker} is now on Aymetrix",
                                     f"{name}, which you looked for, has been added. Do you want to add a transaction for it?",
                                     f"/?stock={ticker}", now)
            done.append(uid)
        except Exception as e:                               # noqa: BLE001
            log.error("Could not tell user %s that %s was added: %s", uid, ticker, e)
    store.mark_notified(ticker, done, now)
    return len(done)


def admin_decline(admin_id, ticker, now=None):
    now = _now(now)
    t, row = _must(ticker)
    if row["status"] in ("adding", "added"):
        raise RequestError(f"{t} is {'being added' if row['status'] == 'adding' else 'already added'}.", 409)
    store.update(t, status="declined", decided_at=now, decided_by=admin_id, note="")
    _event(t, "declined", "", now)
    return {"ticker": t, "state": "declined"}


def admin_recheck(admin_id, ticker, now=None):
    now = _now(now)
    t, row = _must(ticker)
    if row["status"] in ("adding", "added"):
        raise RequestError(f"{t} is {'being added' if row['status'] == 'adding' else 'already added'}.", 409)
    start_check(t, now)
    _event(t, "recheck", "", now)
    return {"ticker": t, "state": "checking"}


DELETABLE = ("failed", "unchecked", "declined")


def admin_delete(admin_id, ticker, now=None):
    """Removes a stock that didn't pass (or that you marked Not adding) from the list completely, with who asked for it.
    If someone asks for it again, it starts fresh."""
    now = _now(now)
    t, row = _must(ticker)
    if row["status"] not in DELETABLE:
        raise RequestError(f"Only stocks that failed their checks or are marked Not adding can be deleted. {t} is {STATUS_LABELS.get(row['status'], row['status']).lower()}.", 409)
    store.delete(t)
    _event(t, "deleted", "", now)
    return {"ticker": t, "state": "deleted"}


def admin_delete_failed(admin_id, now=None):
    now = _now(now)
    gone = [r["ticker"] for r in store.all_with_counts() if r.get("status") in ("failed", "unchecked")]
    for t in gone:
        store.delete(t)
    if len(gone) == 1:
        _event(gone[0], "deleted", "", now)
    elif gone:
        _event("", "deleted_failed", f"{len(gone)} failed stocks: " + ", ".join(gone[:8]) + ("…" if len(gone) > 8 else ""), now)
    return {"deleted": gone}


def admin_delete_event(admin_id, event_id):
    try:
        n = store.delete_event(int(event_id))
    except (TypeError, ValueError):
        n = 0
    if not n:
        raise RequestError("That line is already gone.", 404)
    return {"deleted": 1}


def admin_clear_events(admin_id):
    store.clear_events()
    return {"deleted": "all"}


# ── new listings (IPOs) nobody has asked for yet ──

def new_listings(now=None):
    """The IPO calendar's companies that started trading in the last NEW_LISTINGS_DAYS days and aren't on Aymetrix, so an
    administrator can check and add them even if nobody searched for them. SPACs are left out (they never pass)."""
    import ipo_data
    now = _now(now)
    cal = ipo_data.get_ipos(days_back=NEW_LISTINGS_DAYS, days_ahead=0)
    rows = [r for r in cal["ipos"] if r.get("ticker") and not r.get("in_database") and not r.get("is_spac") and r["days_until"] <= 0
            and is_share(r["ticker"], r.get("company")) and not SPAC_NAME.search(r.get("company") or "")]
    have = store.have([r["ticker"] for r in rows])
    out = []
    for r in rows:
        if r["ticker"] in have:
            continue
        req = store.get(r["ticker"]) or {}
        if str(req.get("industry") or "").strip().lower() == SHELL_INDUSTRY:
            continue                                             # Yahoo says it's a SPAC or shell company
        st = req.get("status") or ""
        try:
            checks = json.loads(req.get("checks") or "[]")
        except ValueError:
            checks = []
        label = ("Passed · some details unknown" if st == "ready" and some_unknown(checks) else STATUS_LABELS.get(st, st)) if st else "Not checked yet"
        out.append({"ticker": r["ticker"], "company": r.get("company") or r["ticker"], "exchange": r.get("exchange") or "",
                    "date": r["date"], "deal_value": r.get("deal_value"), "status": st, "status_label": label})
    out.sort(key=lambda r: r["date"], reverse=True)
    return {"listings": out, "days": NEW_LISTINGS_DAYS, "warnings": cal.get("warnings") or []}


def admin_check_listing(admin_id, ticker, now=None):
    """An administrator checks a new listing from the list above. It then shows in the requested stocks like any other,
    and is added the same way (Add). Nobody is notified, because nobody asked."""
    now = _now(now)
    t = clean_ticker(ticker)
    if not t:
        raise RequestError("That isn't a ticker.")
    if t in store.have([t]):
        raise RequestError(f"{t} is already on Aymetrix.", 409)
    row = store.get(t)
    if row:
        if row["status"] in ("checking", "adding", "ready", "added"):
            return {"ticker": t, "state": row["status"]}
        start_check(t, now)
        _event(t, "recheck", "new listing", now)
        return {"ticker": t, "state": "checking"}
    try:
        found = lookup(t, None, now)
    except SourceDown:
        raise RequestError("We couldn't reach Yahoo just now. Please try again in a minute.", 503)
    info = next((f for f in found if f["ticker"] == t), None)
    if not info:
        raise RequestError(f"Yahoo doesn't list {t} as a US stock yet. Try again after its first full trading day.", 404)
    store.create({"ticker": t, "company_name": info.get("name") or t, "exchange": info.get("exchange") or "",
                  "yahoo_sector": info.get("yahoo_sector") or "", "industry": info.get("industry") or "",
                  "sector": suggest_sector(info.get("yahoo_sector"), info.get("industry")), "status": "checking",
                  "check_started": now, "first_seen": now, "last_seen": now})
    _event(t, "listing", "new listing, checking", now)
    _once(("check", t), _check_job, t)
    return {"ticker": t, "state": "checking"}


def listed_since(ticker):
    """For a new listing added from a request: the day it started trading (YYYY-MM-DD), so the stock page can say which
    numbers need more trading days. None for every other stock."""
    try:
        row = store.get(clean_ticker(ticker))
        if not row or row.get("status") != "added":
            return None
        for c in json.loads(row.get("checks") or "[]"):
            if c.get("key") == "history" and c.get("new"):
                return c.get("since")
    except Exception:                                        # noqa: BLE001 - the stock page works without it
        pass
    return None


def added_tickers(cursor):
    """Stocks added from requests, for the jobs that otherwise read tickers.py (fetch_earnings.py, fetch_stocks.py,
    clean_old_stocks.py). Empty when the table doesn't exist yet."""
    try:
        cursor.execute("SELECT ticker FROM stock_requests WHERE status = 'added'")
        return [str(r[0] if not isinstance(r, dict) else r["ticker"]).upper() for r in cursor.fetchall()]
    except Exception:
        return []


# ── loading an added stock into the database ──

def load_stock(ticker, row):
    """Everything the dashboard shows for a stock, saved the same way the regular jobs save it. Raises RequestError if Yahoo
    has no price for it right now (nothing is saved then)."""
    import yfinance as yf
    import company_profile
    import fetch_earnings
    import fetch_fundamentals
    import fetch_stocks
    import news_store
    from screener import get_db_connection
    from yahoo_batch import DetailGate

    quote = sources.quote(ticker) or {}
    stock = yf.Ticker(ticker)
    hist = fetch_stocks.get_history(stock, "1y")
    info = dict(quote)
    info["averageVolume"] = quote.get("averageDailyVolume3Month")
    p = fetch_stocks.price_block(stock, info, hist)
    if not p:
        raise RequestError("Yahoo sent no price for it just now. Click Add again in a few minutes.", 503)
    try:
        years = company_profile.financials(ticker) or []
    except Exception:
        years = []
    cap = _num(quote.get("marketCap"))
    if cap is None:                                          # Yahoo refused: shares outstanding (Nasdaq) x price
        n = _num(sources.shares(ticker))
        cap = n * p["current_price"] if n else None
    if cap is None:                                          # a new listing: Nasdaq's quote page
        cap = _num(sources.market_cap(ticker))

    now = datetime.now()
    conn = get_db_connection()
    try:
        cur = conn.cursor()
        fetch_stocks.upsert(cur, "stocks_live", dict(ticker=ticker, sector=row.get("sector"), industry=row.get("industry") or None,
                                                     company_name=row.get("company_name") or None, market_cap=cap,
                                                     last_updated=now, **p))
        cur.execute("UPDATE stocks_live SET sector = %s WHERE ticker = %s", (row.get("sector"), ticker))
        conn.commit()
        # the same full load fetch_stocks.py does for every stock: fundamentals, dividends, analyst, ownership, earnings,
        # technical indicators (moving averages, RSI, MACD, volatility) and yearly results
        fetch_stocks.fetch_and_save(ticker, cur, conn)
        gate = DetailGate(limit=1, pause=0, max_rests=0)    # one try at Yahoo's per-stock details, no waiting
        if quote:
            fetch_fundamentals.fetch_one(ticker, quote, gate, cur, conn)
            fetch_earnings.fetch_earnings(ticker, quote, gate, cur, conn)
        for y in years[:5]:                                  # yearly results from Nasdaq (Yahoo's refuse our server)
            try:
                year = int(str(y.get("period_ending"))[:4])
            except ValueError:
                continue
            fetch_stocks.upsert(cur, "stocks_historical", {
                "ticker": ticker, "year": year, "revenue": y.get("revenue"), "net_income": y.get("net_income"),
                "operating_income": y.get("operating_income"), "total_assets": y.get("total_assets"),
                "total_debt": y.get("total_debt"), "equity": y.get("total_equity"), "last_updated": now}, keys=("ticker", "year"))
        try:                                                 # the size (small / mid / large) the screener and AI filter on
            cur.execute("""UPDATE stocks_fundamentals f JOIN stocks_live l ON l.ticker = f.ticker
                           SET f.market_cap = COALESCE(f.market_cap, l.market_cap),
                               f.fifty_two_week_high = COALESCE(f.fifty_two_week_high, l.week_52_high),
                               f.fifty_two_week_low = COALESCE(f.fifty_two_week_low, l.week_52_low),
                               f.market_cap_category = COALESCE(f.market_cap_category, CASE WHEN l.market_cap IS NULL OR l.market_cap <= 0 THEN NULL
                                   WHEN l.market_cap < 2000000000 THEN 'small' WHEN l.market_cap < 10000000000 THEN 'mid' ELSE 'large' END)
                           WHERE f.ticker = %s""", (ticker,))
            conn.commit()
        except Exception as e:                               # noqa: BLE001 - an older table without these columns
            conn.rollback()
            log.warning("Size for %s not set: %s", ticker, e)
        try:                                                 # the starting point the price worker keeps live (live_numbers.py)
            import live_numbers
            b = live_numbers.bases_from_quote(quote) if quote else None
            if b:
                live_numbers.save_bases(cur, ticker, b)
                conn.commit()
            else:
                live_numbers.backfill(conn)                  # from what was just saved: company value, P/E from earnings
        except Exception as e:                               # noqa: BLE001 - before the worker added its columns
            conn.rollback()
            log.warning("Live starting point for %s not set: %s", ticker, e)
        cur.execute("SELECT current_price FROM stocks_live WHERE ticker = %s", (ticker,))
        got = cur.fetchone()
        if not got or got[0] is None:
            raise RequestError("Its price couldn't be saved. Click Add again in a few minutes.", 503)
    finally:
        try:
            conn.close()
        except Exception:
            pass
    try:
        news_store.fetch_stock_now(get_db_connection, ticker)
    except Exception as e:                                   # noqa: BLE001 - the news collector picks it up later anyway
        log.warning("First news for %s failed: %s", ticker, e)


loader = load_stock
