"""
Keeps every saved number that depends on the share price as live as the price itself, and the technical indicators current.
Runs inside the price worker (scheduler.py).

Why this is needed
  The price worker gets live prices every minute from Yahoo's "spark" route, which needs no sign-in key. Yahoo's other
  numbers (company value, P/E, P/B, P/S...) come from its batch quote or "details", which need a sign-in key that Yahoo often
  refuses to cloud servers like Render. Before this file, those numbers simply stayed at whatever was saved last, so with a
  moving price they drifted away from Yahoo's. And the saved indicators (RSI, moving averages, MACD, volatility) had no job
  refreshing them at all.

1. Price-based numbers, every price round (about once a minute):
     company value, P/E, forward P/E, P/B, P/S   = the value Yahoo last gave x (price now / price at that moment)
     dividend yield                              = yearly dividend / price now
     analyst upside                              = (analyst target - price now) / price now
     relative volume                             = today's volume / average volume
   This is exactly how Yahoo's own numbers move between company reports: the company's earnings, book value, sales and
   share count don't change with the price, only the price does. Whenever Yahoo answers with fresh values (the worker asks
   every 30 minutes, the fundamentals job every weekday), they become the new starting point ("base" columns below).

2. Technical indicators, every 5 minutes:
     a year of daily closes per stock is downloaded once a day after the US market closes (and when the worker starts),
     through Yahoo's chart route (no sign-in key, the same one the dashboard's charts use). Every 5 minutes today's live
     price is put in as today's close, and the 50- and 200-day averages, RSI (14), MACD, golden / death cross, volatility
     and the 3-month average volume are worked out again with the same maths as the Price Chart tab, then saved.

Columns added to stocks_live (once, when the worker starts):
  base_price   the price at the moment Yahoo gave the values below
  base_cap, base_pe, base_fpe, base_pb, base_ps   Yahoo's company value and ratios at that moment
  base_at      when that was
  market_time  when the live price was traded (from the spark route), so "today" is known on weekends and holidays
  change_52w, price_52w_ago   the 52-week change in percent (like Yahoo's "52 Week Change") and the price a year ago, from
               the daily prices and the live price, every 5 minutes (the Home and Market tabs' "52-Week Change" chart)
"""
import math
import threading
import time
from datetime import datetime, timedelta, timezone

try:
    from zoneinfo import ZoneInfo
    NEW_YORK = ZoneInfo("America/New_York")
except Exception:                                            # noqa: BLE001 - without tz data, a fixed offset is close enough
    NEW_YORK = timezone(timedelta(hours=-5))

BASE_COLUMNS = [("base_price", "DOUBLE"), ("base_cap", "DOUBLE"), ("base_pe", "DOUBLE"), ("base_fpe", "DOUBLE"),
                ("base_pb", "DOUBLE"), ("base_ps", "DOUBLE"), ("base_at", "DATETIME"), ("market_time", "DATETIME"),
                ("change_52w", "DOUBLE"), ("price_52w_ago", "DOUBLE")]

INDICATORS_EVERY = 5 * 60          # seconds between indicator refreshes
HISTORY_PAUSE = 0.5                # seconds between history downloads (about 20 minutes for 2,000 stocks), gentle on Yahoo
HISTORY_REST = 5 * 60              # if Yahoo says "too many requests", the download waits this long before going on
SAVE_FIRST_AFTER = 40              # the biggest stocks come first: their numbers are saved after this many are downloaded,
SAVE_EVERY = 200                   # ... and again after every this many, so nothing waits for the whole download
HISTORY_HOUR_UTC = (21, 15)        # the daily download, after the 4 pm New York close in summer and winter time


def _ok(v):
    try:
        return v is not None and math.isfinite(float(v))
    except (TypeError, ValueError):
        return False


# ── 1. price-based numbers ──

_ready = [False]


def ready():
    """True once the columns below exist (add_columns ran). Until then the worker saves prices the old way."""
    return _ready[0]


def add_columns(conn, log=print):
    cur = conn.cursor()
    cur.execute("SELECT COLUMN_NAME FROM INFORMATION_SCHEMA.COLUMNS WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'stocks_live'")
    have = {str(r[0]).lower() for r in cur.fetchall()}
    added = []
    for name, kind in BASE_COLUMNS:
        if name not in have:
            cur.execute(f"ALTER TABLE stocks_live ADD COLUMN {name} {kind} NULL")
            added.append(name)
    conn.commit()
    cur.close()
    _ready[0] = True
    if added:
        log(f"  Live numbers: added columns {', '.join(added)}")
    return added


# The first starting point for stocks that never had one, from what is saved now:
#   company value: shares outstanding x price when that agrees with the saved company value (it doesn't for companies with
#   several share classes, whose saved value is then kept); P/E: price / earnings per share, exact; the other ratios: the
#   saved ones. Each becomes exact the first time Yahoo answers for that stock.
BACKFILL_SQL = """
UPDATE stocks_live l LEFT JOIN stocks_fundamentals f ON f.ticker = l.ticker
SET l.base_price = l.current_price,
    l.base_cap = CASE WHEN f.shares_outstanding > 0 AND l.market_cap > 0
                       AND ABS(f.shares_outstanding * l.current_price / l.market_cap - 1) < 0.35
                      THEN f.shares_outstanding * l.current_price ELSE l.market_cap END,
    l.base_pe = CASE WHEN f.eps > 0 THEN l.current_price / f.eps WHEN f.eps <= 0 THEN NULL ELSE f.pe_ratio END,
    l.base_fpe = f.forward_pe, l.base_pb = f.pb_ratio, l.base_ps = f.ps_ratio,
    l.base_at = NOW()
WHERE l.base_price IS NULL AND l.current_price > 0
"""


def backfill(conn):
    cur = conn.cursor()
    try:
        cur.execute(BACKFILL_SQL)
    except Exception:                                        # noqa: BLE001 - an older stocks_fundamentals without some columns
        conn.rollback()
        cur.execute("""UPDATE stocks_live l LEFT JOIN stocks_fundamentals f ON f.ticker = l.ticker
                       SET l.base_price = l.current_price, l.base_cap = l.market_cap,
                           l.base_pe = CASE WHEN f.eps > 0 THEN l.current_price / f.eps WHEN f.eps <= 0 THEN NULL ELSE f.pe_ratio END,
                           l.base_fpe = f.forward_pe, l.base_pb = f.pb_ratio, l.base_ps = f.ps_ratio, l.base_at = NOW()
                       WHERE l.base_price IS NULL AND l.current_price > 0""")
    n = cur.rowcount
    conn.commit()
    cur.close()
    return n


def bases_from_quote(q):
    """Yahoo's batch quote -> the base columns, or None when it has no price. Yahoo leaves P/E out when earnings are
    negative, so a missing P/E with negative earnings is saved as "none"; any other missing value keeps the old base."""
    price = q.get("regularMarketPrice")
    if not _ok(price) or float(price) <= 0:
        return None
    price = float(price)
    eps = q.get("epsTrailingTwelveMonths")
    pe = q.get("trailingPE")
    if not _ok(pe):
        pe = "none" if _ok(eps) and float(eps) <= 0 else None
    out = {"base_price": price, "base_cap": q.get("marketCap"), "base_pe": pe, "base_fpe": q.get("forwardPE"),
           "base_pb": q.get("priceToBook"), "base_ps": None}
    return {k: (v if v == "none" or _ok(v) else None) for k, v in out.items()}


# MySQL works through SET from left to right with the new values, so base_price changes last: the carried-over values are
# scaled with the old one.
SAVE_BASES_SQL = """
UPDATE stocks_live SET
  base_cap = COALESCE(%s, base_cap * %s / base_price),
  base_pe = CASE WHEN %s = 'none' THEN NULL ELSE COALESCE(%s, base_pe * %s / base_price) END,
  base_fpe = COALESCE(%s, base_fpe * %s / base_price),
  base_pb = COALESCE(%s, base_pb * %s / base_price),
  base_ps = COALESCE(%s, base_ps * %s / base_price),
  base_price = %s,
  base_at = %s
WHERE ticker = %s
"""


def save_bases(cursor, ticker, b, now=None):
    """New starting point for one stock. Values Yahoo didn't send are carried over to the new price, so they keep moving
    with it (base x new price / old price)."""
    if not b:
        return
    p = b["base_price"]
    pe = b.get("base_pe")
    num = lambda v: None if v in (None, "none") else float(v)   # noqa: E731
    cursor.execute(SAVE_BASES_SQL, (num(b.get("base_cap")), p, "none" if pe == "none" else "", num(pe), p,
                                    num(b.get("base_fpe")), p, num(b.get("base_pb")), p, num(b.get("base_ps")), p,
                                    p, now or datetime.now(), ticker))


# Each statement runs over every stock at once; together they take well under a second.
REFRESH_SQL = [
    # company value and the ratios that move with the price
    """UPDATE stocks_live SET market_cap = ROUND(base_cap * current_price / base_price)
       WHERE base_price > 0 AND base_cap > 0 AND current_price > 0""",
    """UPDATE stocks_fundamentals f JOIN stocks_live l ON l.ticker = f.ticker SET
         f.pe_ratio = ROUND(l.base_pe * l.current_price / l.base_price, 2),
         f.forward_pe = ROUND(l.base_fpe * l.current_price / l.base_price, 2),
         f.pb_ratio = ROUND(l.base_pb * l.current_price / l.base_price, 2),
         f.ps_ratio = ROUND(l.base_ps * l.current_price / l.base_price, 2)
       WHERE l.base_price > 0 AND l.current_price > 0""",
    # the copies kept in stocks_fundamentals (columns fetch_fundamentals.py adds)
    """UPDATE stocks_fundamentals f JOIN stocks_live l ON l.ticker = f.ticker SET
         f.market_cap = l.market_cap,
         f.market_cap_category = CASE WHEN l.market_cap IS NULL OR l.market_cap <= 0 THEN f.market_cap_category
              WHEN l.market_cap < 2000000000 THEN 'small' WHEN l.market_cap < 10000000000 THEN 'mid' ELSE 'large' END,
         f.fifty_two_week_high = COALESCE(l.week_52_high, f.fifty_two_week_high),
         f.fifty_two_week_low = COALESCE(l.week_52_low, f.fifty_two_week_low)
       WHERE l.current_price > 0 AND l.market_cap > 0""",
    # dividend yield from the yearly dividend
    """UPDATE stocks_dividends d JOIN stocks_live l ON l.ticker = d.ticker
       SET d.dividend_yield = CASE WHEN d.dividend_rate > 0 THEN ROUND(d.dividend_rate / l.current_price * 100, 2) ELSE 0 END
       WHERE d.dividend_rate IS NOT NULL AND l.current_price > 0""",
    """UPDATE stocks_fundamentals f JOIN stocks_dividends d ON d.ticker = f.ticker
       SET f.dividend_yield = d.dividend_yield WHERE d.dividend_rate IS NOT NULL""",
    # how far the analysts' average target is from the price
    """UPDATE stocks_analyst a JOIN stocks_live l ON l.ticker = a.ticker
       SET a.upside_pct = ROUND((a.target_price - l.current_price) / l.current_price * 100, 2)
       WHERE a.target_price > 0 AND l.current_price > 0""",
    # today's volume against the 3-month average
    """UPDATE stocks_live SET relative_volume = ROUND(volume / avg_volume, 2) WHERE avg_volume > 0 AND volume IS NOT NULL""",
]

# a table without some of these columns (an older database) skips that statement instead of stopping the rest
_skip = set()


def refresh(conn, log=print):
    """Brings every price-based number in line with the live price. Returns how many statements ran."""
    ran = 0
    cur = conn.cursor()
    for i, sql in enumerate(REFRESH_SQL):
        if i in _skip:
            continue
        try:
            cur.execute(sql)
            conn.commit()
            ran += 1
        except Exception as e:                               # noqa: BLE001
            conn.rollback()
            if "Unknown column" in str(e) or "doesn't exist" in str(e):
                _skip.add(i)
                log(f"  Live numbers: skipping one update for good ({str(e)[:100]})")
            else:
                log(f"  Live numbers: one update failed this round ({type(e).__name__}: {str(e)[:100]})")
    cur.close()
    return ran


# ── 2. technical indicators ──
# The same maths as the dashboard's Price Chart tab (dashboard.html: indSMA, indEMA, indRSI, indMACD), so the saved numbers
# and the chart agree.

def sma(c, n):
    return sum(c[-n:]) / n if len(c) >= n else None


def ema_series(c, n):
    """Seeded with the average of the first n closes, like the chart."""
    if len(c) < n:
        return []
    k, e = 2 / (n + 1), sum(c[:n]) / n
    out = [None] * (n - 1) + [e]
    for v in c[n:]:
        e = v * k + e * (1 - k)
        out.append(e)
    return out


def rsi(c, n=14):
    """Wilder's RSI, the one Yahoo's and the dashboard's charts use."""
    if len(c) <= n:
        return None
    g = l = 0.0
    for i in range(1, n + 1):
        d = c[i] - c[i - 1]
        g += max(d, 0) / n
        l += max(-d, 0) / n
    for i in range(n + 1, len(c)):
        d = c[i] - c[i - 1]
        g = (g * (n - 1) + max(d, 0)) / n
        l = (l * (n - 1) + max(-d, 0)) / n
    return 100.0 if not l else 100 - 100 / (1 + g / l)


def macd(c):
    a, b = ema_series(c, 12), ema_series(c, 26)
    if not b:
        return None, None, None
    m = [x - y for x, y in zip(a[25:], b[25:])]
    s, sig = None, []
    for v in m:
        s = v if s is None else v * 0.2 + s * 0.8
        sig.append(s)
    if len(m) < 9:
        return round(m[-1], 4), None, None
    return round(m[-1], 4), round(sig[-1], 4), round(m[-1] - sig[-1], 4)


def indicators(closes, volumes):
    """The saved indicators from daily closes (today's live price last) and the completed days' volumes."""
    c = [float(x) for x in closes if _ok(x) and float(x) > 0]
    if len(c) < 15:
        return None
    ma50, ma200 = sma(c, 50), sma(c, 200)
    m, s, h = macd(c)
    r = rsi(c)
    rets = [c[i] / c[i - 1] - 1 for i in range(1, len(c))][-252:]
    vol = None
    if len(rets) > 1:
        mean = sum(rets) / len(rets)
        vol = round((sum((x - mean) ** 2 for x in rets) / (len(rets) - 1)) ** 0.5 * (252 ** 0.5) * 100, 2)
    v = [float(x) for x in volumes if _ok(x)][-63:]
    return {"ma_50": round(ma50, 4) if ma50 is not None else None, "ma_200": round(ma200, 4) if ma200 is not None else None,
            "rsi_14": round(r, 2) if r is not None else None, "macd": m, "macd_signal": s, "macd_hist": h,
            "golden_cross": bool(ma50 and ma200 and ma50 > ma200), "death_cross": bool(ma50 and ma200 and ma50 < ma200),
            "volatility": vol, "avg_volume": int(sum(v) / len(v)) if v else None}


def year_ago(days, closes, today):
    """The close 52 weeks before `today`: the last trading day on or before that date. None when the history doesn't
    reach back that far (a stock listed less than a year ago)."""
    target = today - timedelta(days=365)
    best = None
    for d, c in zip(days, closes):
        if d > target:
            break
        best = c
    if best is None and days and (days[0] - target).days <= 5:       # a year of history starts a day or two after
        best = closes[0]
    return float(best) if _ok(best) and float(best) > 0 else None


def ny_date(dt):
    """The New York calendar day of a time saved without a zone (the worker saves UTC times from Yahoo)."""
    return dt.replace(tzinfo=timezone.utc).astimezone(NEW_YORK).date()


def with_today(days, closes, live_price, market_time):
    """Daily closes with today's live price as the last one. `days` are the dates of `closes`. If the live price was traded
    on a day after the last daily close, it is added; on the same day it replaces that day's close (the history was
    downloaded during trading); if it is older (no trading today, a weekend or holiday), nothing changes."""
    closes = list(closes)
    if not _ok(live_price) or not days:
        return closes
    if market_time is None:
        return closes
    today = ny_date(market_time)
    if today > days[-1]:
        closes.append(float(live_price))
    elif today == days[-1]:
        closes[-1] = float(live_price)
    return closes


class History:
    """A year of daily closes and volumes per stock, kept in memory (about 10 MB for 2,000 stocks)."""

    def __init__(self):
        self.data = {}                       # ticker -> (dates, closes, volumes)
        self.loaded_on = None                # the New York day of the last full download
        self.lock = threading.Lock()

    def download(self, ticker):
        import yfinance as yf
        h = yf.Ticker(ticker).history(period="1y", interval="1d", timeout=20)
        if h is None or h.empty:
            return None
        h = h.dropna(subset=["Close"])
        days = [ts.date() for ts in h.index]
        return days, [float(x) for x in h["Close"]], [float(x) if _ok(x) else None for x in h["Volume"]]

    def load_all(self, tickers, log=print, pause=HISTORY_PAUSE, rest=HISTORY_REST, on_progress=None):
        """Downloads every stock's year of prices, biggest first (the worker's list is in company-value order). Every so
        often `on_progress()` saves what is downloaded so far, so the indicators and the 52-week change of the biggest
        stocks appear within a minute of the worker starting, not after the whole download (30 minutes or more)."""
        got, missed, rests = 0, 0, 0
        started = time.time()
        tickers = [t for t in tickers if not (t.startswith("^") or "=" in t)]
        log(f"  Indicators: downloading a year of daily prices for {len(tickers)} stocks, biggest first")
        for t in tickers:
            if t.startswith("^") or "=" in t:
                continue
            try:
                d = self.download(t)
            except Exception as e:                           # noqa: BLE001 - one stock never stops the rest
                d = None
                if "Too Many Requests" in str(e) or "RateLimit" in type(e).__name__:
                    rests += 1                                # be gentle: the live prices share Yahoo with this
                    time.sleep(rest)
            if d:
                with self.lock:
                    self.data[t] = d
                got += 1
            else:
                missed += 1
            done = got + missed
            if on_progress and (done == SAVE_FIRST_AFTER or (done > SAVE_FIRST_AFTER and done % SAVE_EVERY == 0)):
                try:
                    on_progress()
                    log(f"  Indicators: saved for the first {got} stocks ({done} of {len(tickers)} downloaded)")
                except Exception as e:                       # noqa: BLE001 - the download goes on; the next save tries again
                    log(f"  Indicators: saving during the download failed ({type(e).__name__}: {str(e)[:100]})")
            time.sleep(pause)
        self.loaded_on = datetime.now(NEW_YORK).date()
        log(f"  Indicators: a year of daily prices loaded for {got} stocks ({missed} without) in {(time.time() - started) / 60:.0f} min"
            + (f", after waiting {rests} times for Yahoo" if rests else ""))
        return got


SAVE_TECH_SQL = """
INSERT INTO stocks_technicals (ticker, ma_50, ma_200, rsi_14, macd, macd_signal, macd_hist, golden_cross, death_cross,
                               volatility, last_updated)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
ON DUPLICATE KEY UPDATE ma_50 = VALUES(ma_50), ma_200 = VALUES(ma_200), rsi_14 = VALUES(rsi_14), macd = VALUES(macd),
  macd_signal = VALUES(macd_signal), macd_hist = VALUES(macd_hist), golden_cross = VALUES(golden_cross),
  death_cross = VALUES(death_cross), volatility = VALUES(volatility), last_updated = VALUES(last_updated)
"""


def refresh_indicators(conn, history, log=print):
    """Works out and saves every stock's indicators with today's live price. Returns how many were saved."""
    cur = conn.cursor()
    cur.execute("SELECT ticker, current_price, market_time FROM stocks_live WHERE current_price > 0")
    live = {r[0]: (r[1], r[2]) for r in cur.fetchall()}
    now = datetime.now()
    tech, avgs = [], []
    with history.lock:
        items = list(history.data.items())
    today = datetime.now(NEW_YORK).date()
    for t, (days, closes, vols) in items:
        if t not in live:
            continue
        price, mtime = live[t]
        ind = indicators(with_today(days, closes, price, mtime), vols)
        if not ind:
            continue
        tech.append((t, ind["ma_50"], ind["ma_200"], ind["rsi_14"], ind["macd"], ind["macd_signal"], ind["macd_hist"],
                     ind["golden_cross"], ind["death_cross"], ind["volatility"], now))
        then = year_ago(days, closes, today)
        change = round((float(price) / then - 1) * 100, 2) if then and _ok(price) and float(price) > 0 else None
        avgs.append((ind["avg_volume"], change, round(then, 4) if then else None, t))
    # stocks_live is also being written every minute by the price loop, so these are saved in small pieces, each its own
    # commit, and a piece that clashes with the price loop ("deadlock" / "lock wait timeout") is tried again. One failed
    # piece is reported and skipped; it never stops the other stocks (before, one clash lost the whole 52-week change).
    lost = _save_in_pieces(conn, cur, YEAR_SQL, avgs) + _save_in_pieces(conn, cur, SAVE_TECH_SQL, tech)
    cur.close()
    if lost:
        log(f"  Indicators: {lost} stocks could not be saved this round (the database was busy); the next round tries again")
    log(f"  Indicators: 52-week change saved for {sum(1 for r in avgs if r[1] is not None)} of {len(avgs)} stocks")
    return len(tech)


YEAR_SQL = "UPDATE stocks_live SET avg_volume = COALESCE(%s, avg_volume), change_52w = %s, price_52w_ago = %s WHERE ticker = %s"
BUSY_ERRORS = (1205, 1213)        # MySQL: lock wait timeout, deadlock


def _save_in_pieces(conn, cur, sql, rows, size=100, tries=3, wait=2):
    """Saves rows `size` at a time; returns how many could not be saved."""
    lost = 0
    for i in range(0, len(rows), size):
        piece = rows[i:i + size]
        for attempt in range(tries):
            try:
                cur.executemany(sql, piece)
                conn.commit()
                break
            except Exception as e:                           # noqa: BLE001
                try: conn.rollback()
                except Exception: pass
                if getattr(e, "errno", None) not in BUSY_ERRORS or attempt == tries - 1:
                    if getattr(e, "errno", None) not in BUSY_ERRORS:
                        raise                                # a real error (a missing column...): the round reports it
                    lost += len(piece)
                    break
                time.sleep(wait * (attempt + 1))
    return lost


def due_for_download(history, now_utc=None):
    """True when the daily download should run: never loaded yet, or it's past the daily time and today's isn't done."""
    now_utc = now_utc or datetime.now(timezone.utc)
    if history.loaded_on is None:
        return True
    today_ny = now_utc.astimezone(NEW_YORK).date()
    after = (now_utc.hour, now_utc.minute) >= HISTORY_HOUR_UTC
    return after and history.loaded_on < today_ny


def run_indicators_forever(get_db, get_tickers, log=print):
    """The worker's indicator thread: the daily download, then a refresh every 5 minutes. It never marks the price worker's
    progress, so the worker's safety timer still notices if the prices stop."""
    history = History()

    def save():
        conn = get_db()
        try:
            return refresh_indicators(conn, history, log)
        finally:
            conn.close()

    while True:
        try:
            if due_for_download(history):
                history.load_all(get_tickers(), log=log, on_progress=save)
            n = save()
            log(f"  Indicators: RSI, moving averages, MACD and volatility updated for {n} stocks")
        except Exception as e:                               # noqa: BLE001 - try again next time; prices are never affected
            log(f"  Indicators: this round failed ({type(e).__name__}: {str(e)[:120]})")
        time.sleep(INDICATORS_EVERY)


def start_indicators(get_db, get_tickers, log=print):
    threading.Thread(target=run_indicators_forever, args=(get_db, get_tickers, log), name="indicators", daemon=True).start()
