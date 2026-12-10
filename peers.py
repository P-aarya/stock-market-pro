"""
Peer comparison: pick a stock's closest competitors and build a side-by-side metric table.

Peer selection is a hybrid:
  1. The database builds a candidate pool (same industry, then same sector, nearest market cap).
  2. The LLM picks the closest real competitors, but only from that pool, so it cannot invent tickers.
  3. If the LLM is unavailable, the first candidates in database order are used.
"""
import json
import math
import re
import statistics
import threading
import time
from datetime import date, datetime
from decimal import Decimal

from screener import get_db_connection

POOL_SIZE = 25
MAX_STOCKS = 6                      # the stock itself plus up to five peers
AI_CACHE_TTL = 7 * 24 * 3600        # a company's competitors change slowly
FALLBACK_CACHE_TTL = 10 * 60        # retry the AI soon after a fallback
_peer_cache = {}
_cache_lock = threading.Lock()


# ── database helpers ───────────────────────────────────────

def _plain(value):
    if isinstance(value, Decimal):
        value = float(value)
    if isinstance(value, float) and not math.isfinite(value):
        return None  # NaN / Infinity are not valid JSON
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return value


def _query(sql, params=()):
    conn = get_db_connection()
    try:
        cursor = conn.cursor(dictionary=True)
        cursor.execute(sql, params)
        return [{k: _plain(v) for k, v in row.items()} for row in cursor.fetchall()]
    finally:
        conn.close()


def _name_key(name):
    return re.sub(r"[^a-z0-9]", "", (name or "").lower())


# ── candidate pool ─────────────────────────────────────────

_POOL_COLUMNS = "l.ticker, l.company_name, l.sector, l.industry, l.market_cap"
_POOL_FILTER = ("l.current_price IS NOT NULL AND l.market_cap IS NOT NULL AND (l.sector != 'Indices' OR l.sector IS NULL)"
                " AND l.last_updated >= DATE_SUB((SELECT MAX(last_updated) FROM stocks_live), INTERVAL 14 DAY)")  # no update for two weeks usually means delisted


def get_target(ticker):
    rows = _query(f"SELECT {_POOL_COLUMNS} FROM stocks_live l WHERE l.ticker = %s AND l.current_price IS NOT NULL", (ticker,))
    return rows[0] if rows else None


def candidate_pool(target, size=POOL_SIZE):
    """Same industry first, then same sector, each ordered by closeness in market cap."""
    cap = target.get("market_cap") or 1
    nearest = "ORDER BY ABS(LN(l.market_cap) - LN(%s)) ASC"
    pool, seen = [], {target["ticker"]}
    seen_names = {_name_key(target["company_name"])}

    def add(rows):
        for r in rows:
            name = _name_key(r["company_name"])
            if r["ticker"] in seen or name in seen_names:
                continue  # skip the stock itself and duplicate share classes (GOOG / GOOGL)
            seen.add(r["ticker"])
            seen_names.add(name)
            pool.append(r)

    if target.get("industry"):
        add(_query(f"SELECT {_POOL_COLUMNS} FROM stocks_live l WHERE l.industry = %s AND l.ticker != %s AND {_POOL_FILTER} {nearest} LIMIT %s",
                   (target["industry"], target["ticker"], cap, size + 2)))
    if len(pool) < size and target.get("sector"):
        add(_query(f"SELECT {_POOL_COLUMNS} FROM stocks_live l WHERE l.sector = %s AND l.ticker != %s AND {_POOL_FILTER} {nearest} LIMIT %s",
                   (target["sector"], target["ticker"], cap, size * 2)))
    return pool[:size]


# ── peer selection ─────────────────────────────────────────

def _money(n):
    n = float(n or 0)
    return f"${n / 1e12:.1f}T" if n >= 1e12 else f"${n / 1e9:.0f}B" if n >= 1e9 else f"${n / 1e6:.0f}M"


def _ai_pick(target, pool, n):
    """Ask the LLM for the n closest competitors from the pool. Returns a list of tickers (may be short or empty)."""
    from agent import llm_create  # imported here so peers.py and agent.py can import each other later

    lines = "\n".join(f"{r['ticker']} - {r['company_name']} ({r.get('industry') or r.get('sector') or 'n/a'}, {_money(r['market_cap'])})" for r in pool)
    prompt = f"""You are an equity analyst choosing peer companies for a comparison.

Target: {target['ticker']} - {target['company_name']} ({target.get('industry') or target.get('sector')}, {_money(target['market_cap'])})

Candidates:
{lines}

Choose the {n} candidates that are the closest DIRECT competitors of the target: companies that sell similar products to similar customers. Prefer real competitors over companies that are only similar in size. Use only tickers from the candidate list, closest first.
Return ONLY JSON: {{"peers": ["TICKER", ...]}}"""
    response = llm_create(messages=[{"role": "user", "content": prompt}], temperature=0, max_tokens=1500,
                          response_format={"type": "json_object"})
    data = json.loads(response.choices[0].message.content)
    allowed = {r["ticker"] for r in pool}
    picked = []
    for t in data.get("peers", []) if isinstance(data, dict) else []:
        t = str(t).strip().upper()
        if t in allowed and t not in picked:
            picked.append(t)
    return picked[:n]


_peers_table_ready = False

def _ensure_peers_table():
    global _peers_table_ready
    if _peers_table_ready:
        return
    conn = get_db_connection()
    try:
        cur = conn.cursor()
        cur.execute("""CREATE TABLE IF NOT EXISTS stocks_peers (
                           ticker VARCHAR(20) NOT NULL, n TINYINT NOT NULL, peers JSON NOT NULL,
                           updated_at DATETIME NOT NULL, PRIMARY KEY (ticker, n))""")
        conn.commit()
        _peers_table_ready = True
    finally:
        conn.close()


def _stored_peers(ticker, n):
    """AI-chosen peers saved by an earlier run (and still fresh), as the same shape suggest_peers returns, or None."""
    try:
        _ensure_peers_table()
        rows = _query("SELECT peers FROM stocks_peers WHERE ticker = %s AND n = %s AND updated_at >= DATE_SUB(NOW(), INTERVAL 7 DAY)", (ticker, n))
        if not rows:
            return None
        tickers = rows[0]["peers"] if isinstance(rows[0]["peers"], list) else json.loads(rows[0]["peers"])
        target = get_target(ticker)
        if not target or not tickers:
            return None
        found = {r["ticker"]: r for r in _query(
            f"SELECT {_POOL_COLUMNS} FROM stocks_live l WHERE l.ticker IN (%s) AND l.current_price IS NOT NULL" % ",".join(["%s"] * len(tickers)), tickers)}
        peers = [found[t] for t in tickers if t in found]
        return {"target": target, "peers": peers, "source": "ai"} if len(peers) == len(tickers) else None
    except Exception as e:
        print(f"Stored peers lookup failed: {e}")
        return None


def _store_peers(ticker, n, value):
    try:
        _ensure_peers_table()
        conn = get_db_connection()
        try:
            cur = conn.cursor()
            cur.execute("""INSERT INTO stocks_peers (ticker, n, peers, updated_at) VALUES (%s, %s, %s, NOW())
                           ON DUPLICATE KEY UPDATE peers = VALUES(peers), updated_at = VALUES(updated_at)""",
                        (ticker, n, json.dumps([p["ticker"] for p in value["peers"]])))
            conn.commit()
        finally:
            conn.close()
    except Exception as e:
        print(f"Could not save peers: {e}")


def suggest_peers(ticker, n=4):
    """Returns {"target", "peers", "source"} or None if the ticker is unknown. source is 'ai' or 'database'."""
    ticker = ticker.upper()
    n = max(1, min(n, MAX_STOCKS - 1))
    key = (ticker, n)
    with _cache_lock:
        hit = _peer_cache.get(key)
        if hit and hit["expires"] > time.time():
            return hit["value"]

    stored = _stored_peers(ticker, n)
    if stored:
        with _cache_lock:
            _peer_cache[key] = {"value": stored, "expires": time.time() + AI_CACHE_TTL}
        return stored

    target = get_target(ticker)
    if not target:
        return None
    pool = candidate_pool(target)
    by_ticker = {r["ticker"]: r for r in pool}

    picked, source = [], "database"
    if len(pool) > n:
        try:
            picked = _ai_pick(target, pool, n)
            if picked:
                source = "ai"
        except Exception as e:
            print(f"Peer AI pick failed for {ticker}: {e}")
    # top up from database order (also the whole answer when the AI is unavailable)
    for r in pool:
        if len(picked) >= n:
            break
        if r["ticker"] not in picked:
            picked.append(r["ticker"])

    value = {"target": target, "peers": [by_ticker[t] for t in picked], "source": source}
    ttl = AI_CACHE_TTL if source == "ai" or len(pool) <= n else FALLBACK_CACHE_TTL
    with _cache_lock:
        _peer_cache[key] = {"value": value, "expires": time.time() + ttl}
    if source == "ai":
        _store_peers(ticker, n, value)
    return value


# ── comparison table ───────────────────────────────────────

# key, label, format, which direction is better, how to treat non-positive values
#   format: ratio (12.3x), pct (fraction -> %), pp (already a percent), num, usd, text
#   better: "higher" / "lower" / None (shown, but never highlighted)
#   positive_only: zero or negative values are not comparable (e.g. a negative P/E)
METRIC_GROUPS = [
    ("Valuation", [
        ("pe_ratio", "P/E", "ratio", "lower", True),
        ("forward_pe", "Forward P/E", "ratio", "lower", True),
        ("peg_ratio", "PEG", "ratio", "lower", True),
        ("ps_ratio", "Price / Sales", "ratio", "lower", True),
        ("ev_ebitda", "EV / EBITDA", "ratio", "lower", True),
    ]),
    ("Growth", [
        ("revenue_growth", "Revenue growth", "pct", "higher", False),
        ("earnings_growth", "Earnings growth", "pct", "higher", False),
    ]),
    ("Profitability", [
        ("gross_margin", "Gross margin", "pct", "higher", False),
        ("operating_margin", "Operating margin", "pct", "higher", False),
        ("profit_margin", "Profit margin", "pct", "higher", False),
        ("roe", "Return on equity", "pct", "higher", False),
    ]),
    ("Financial health", [
        ("debt_to_equity", "Debt / equity", "num", "lower", True),   # the plain ratio (0.02 = debt is 2% of equity), see _COMPARE_SQL
        ("current_ratio", "Current ratio", "num", "higher", True),
        ("free_cash_flow", "Free cash flow", "usd", "higher", False),
    ]),
    ("Dividend", [
        ("dividend_yield", "Dividend yield", "pp", "higher", False),
        ("payout_ratio", "Payout ratio", "pct", None, False),
    ]),
    ("Risk", [
        ("beta", "Beta", "num", "lower", False),
        ("volatility", "Volatility", "pp", "lower", False),          # saved in percent (52.4 = 52.4% a year)
        ("rsi_14", "RSI (14)", "num", None, False),
    ]),
    ("Model outlook", [
        ("buy_signal", "Model signal", "text", "higher", False),
        ("model_move_1w", "1-week model estimate", "pp", "higher", False),
        ("confidence_pct", "Model confidence", "pp", "higher", False),
        ("risk_level", "Model risk level", "text", "lower", False),
        ("analyst_rating", "Analyst rating", "text", None, False),
        ("upside_pct", "Upside to analyst target", "pp", "higher", False),
    ]),
    ("News", [
        ("news_sentiment", "News sentiment (AI)", "sent", "higher", False),
    ]),
    ("Size", [
        ("market_cap", "Market cap", "usd", None, False),
    ]),
]

# Text values that have a natural order, so they can still be ranked
TEXT_RANKS = {
    "buy_signal": {"strong sell": 1, "sell": 2, "hold": 3, "buy": 4, "strong buy": 5},
    "risk_level": {"low": 1, "medium": 2, "high": 3},
}

SIMILAR_WITHIN = 0.05   # within 5% of the peer median counts as "in line"
OUTLIER_PCT = 2.0       # a percentage metric beyond +/-200% is flagged: usually a tiny base or a data error

_COMPARE_SQL = """
    SELECT l.ticker, l.company_name, l.sector, l.industry, l.current_price, l.price_change_pct,
           l.market_cap, l.last_updated AS price_updated,
           f.pe_ratio, f.forward_pe, f.peg_ratio, f.ps_ratio, f.ev_ebitda,
           f.revenue_growth, f.earnings_growth, f.gross_margin, f.operating_margin, f.profit_margin, f.roe,
           f.debt_to_equity / 100 AS debt_to_equity, f.current_ratio, f.free_cash_flow, f.dividend_yield, f.payout_ratio, f.beta,
           t.rsi_14, t.volatility,
           p.buy_signal, p.risk_level, p.confidence_pct, p.target_1w, p.run_date AS prediction_date,
           a.analyst_rating, a.upside_pct
    FROM stocks_live l
    LEFT JOIN stocks_fundamentals f ON f.ticker = l.ticker
    LEFT JOIN stocks_technicals t ON t.ticker = l.ticker
    LEFT JOIN stocks_predictions p ON p.ticker = l.ticker
    LEFT JOIN stocks_analyst a ON a.ticker = l.ticker
    WHERE l.ticker IN ({placeholders}) AND l.current_price IS NOT NULL
"""


def _number(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) else None


def _comparable(key, v, positive_only):
    """The value as a rankable number, or None if it should be left out of rankings and medians."""
    if key in TEXT_RANKS:
        return TEXT_RANKS[key].get(str(v).strip().lower()) if v else None
    v = _number(v)
    if v is None or (positive_only and v <= 0):
        return None
    return v


def build_comparison(tickers):
    """Side-by-side table for 2+ tickers. The first ticker is the target the others are compared against."""
    wanted = []
    for t in tickers:
        t = t.strip().upper()
        if t and t not in wanted:
            wanted.append(t)
    wanted = wanted[:MAX_STOCKS]
    rows = {r["ticker"]: r for r in _query(_COMPARE_SQL.format(placeholders=",".join(["%s"] * len(wanted))), wanted)} if wanted else {}

    found = [t for t in wanted if t in rows]
    missing = [t for t in wanted if t not in rows]
    sentiments = {}
    if found:
        try:
            sentiments = {r["ticker"]: r["score"] for r in _query(
                "SELECT ticker, score FROM stocks_sentiment WHERE score IS NOT NULL AND updated_at >= DATE_SUB(NOW(), INTERVAL 3 DAY) AND ticker IN (%s)"
                % ",".join(["%s"] * len(found)), found)}
        except Exception:
            pass  # sentiment has never been scored
    for t in found:
        rows[t]["news_sentiment"] = sentiments.get(t)
    for r in rows.values():
        price, target_price = r.get("current_price"), r.get("target_1w")
        r["model_move_1w"] = round((target_price - price) / price * 100, 2) if _number(price) and _number(target_price) else None
        r["upside_pct"] = _number(r.get("upside_pct"))

    target = found[0] if found else None
    groups = []
    for group_name, metrics in METRIC_GROUPS:
        out = []
        for key, label, fmt, better, positive_only in metrics:
            values = {t: rows[t].get(key) for t in found}
            comparable = {t: _comparable(key, v, positive_only) for t, v in values.items()}
            usable = {t: c for t, c in comparable.items() if c is not None}

            best = None
            if better and len(usable) >= 2:
                pick = max if better == "higher" else min
                top = pick(usable.values())
                winners = [t for t, c in usable.items() if c == top]
                best = winners[0] if len(winners) == 1 else None  # a tie highlights no one

            median = position = None
            peer_values = [c for t, c in usable.items() if t != target]
            if key not in TEXT_RANKS and len(peer_values) >= 2:
                median = statistics.median(peer_values)
                mine = usable.get(target)
                if better and mine is not None:
                    # "in line" = within 5% of the median, or within 1 percentage point for percentages
                    tolerance = max(SIMILAR_WITHIN * abs(median), {"pct": 0.01, "pp": 1.0, "sent": 0.15}.get(fmt, 0))
                    if abs(mine - median) <= tolerance:
                        position = "similar"
                    else:
                        position = "better" if (mine > median) == (better == "higher") else "worse"

            outliers = [t for t, v in values.items() if fmt == "pct" and _number(v) is not None and abs(v) > OUTLIER_PCT]
            out.append({"key": key, "label": label, "format": fmt, "better": better,
                        "values": values, "best": best, "median": median, "position": position, "outliers": outliers})
        groups.append({"name": group_name, "metrics": out})

    companies = {t: {k: rows[t][k] for k in ("company_name", "sector", "industry", "current_price", "price_change_pct", "market_cap")} for t in found}
    stamps = [rows[t]["price_updated"] for t in found if rows[t].get("price_updated")]
    return {"target": target, "tickers": found, "missing": missing, "companies": companies,
            "groups": groups, "prices_as_of": max(stamps) if stamps else None}


# ── rebased price chart ───────────────────────────────────

_price_cache = {}
PRICE_CACHE_TTL = 1800
MAX_CACHED_SERIES = 100        # comparisons kept in memory
MAX_CHART_POINTS = 400         # points sent to the chart; the change over the period always counts every trading day
LATE_START_DAYS = 10           # a first price this many days after the period begins means a stock was not trading yet


def _one_year_back(today):
    try:
        return today.replace(year=today.year - 1)
    except ValueError:                                  # 29 February
        return today.replace(year=today.year - 1, day=28)


def _no_prices(missing, start, end):
    return {"dates": [], "series": {}, "changes": {}, "missing": missing, "start": None, "end": None,
            "requested_start": start.isoformat() if start else None, "requested_end": end.isoformat(), "starts_late": False, "limited_by": []}


def rebased_prices(tickers, start=None, end=None, to_max=False, today=None):
    """
    Closing prices of each ticker over a period (adjusted for splits and dividends), rebased so every line starts at 100 on the
    first day they all have prices. The period is `start` to `end`, the last year when neither is given, or everything there is
    when `to_max`. Raises stock_period.PeriodError for dates that make no sense.

    Returns {"dates", "series", "changes" (percent change over the period), "missing", "start", "end" (first and last day
    charted), "requested_start", "requested_end", "starts_late", "limited_by"}. When a stock began trading after the period
    began, the chart starts on the first day they all have prices and `limited_by` names the stock that decided it.
    """
    import pandas as pd
    import stock_period
    from concurrent.futures import ThreadPoolExecutor

    today = today or date.today()
    if to_max:
        req_start, req_end = None, today
    elif start is None and end is None:
        req_start, req_end = _one_year_back(today), today
    elif start is None or end is None:
        raise stock_period.PeriodError("Give both a start date and an end date.")
    else:
        req_start, req_end = stock_period.validate_dates(start, end, today)

    wanted = []
    for t in tickers:
        t = t.strip().upper()
        if t and t not in wanted:
            wanted.append(t)
    # Only stocks we track: Yahoo can hang for minutes on a symbol it does not know
    tracked = {r["ticker"] for r in _query("SELECT ticker FROM stocks_live WHERE ticker IN (%s)" % ",".join(["%s"] * len(wanted)), wanted)} if wanted else set()
    unknown = [t for t in wanted if t not in tracked]
    wanted = [t for t in wanted if t in tracked][:MAX_STOCKS]
    key = (tuple(wanted), req_start, req_end, to_max)
    hit = _price_cache.get(key)
    if hit and hit["expires"] > time.time():
        return hit["value"]

    def history(t):
        try:
            return stock_period.full_history(t)         # downloaded once per stock and kept, so changing the period is instant
        except Exception as e:
            print(f"Price history failed for {t}: {e}")
            return None

    with ThreadPoolExecutor(max_workers=max(1, len(wanted))) as pool:
        histories = dict(zip(wanted, pool.map(history, wanted)))
    low, high = (pd.Timestamp(req_start) if req_start else None), pd.Timestamp(req_end)
    have = {}
    for t, h in histories.items():
        if h is None:
            continue
        c = (h.loc[low:high] if low is not None else h.loc[:high]).dropna()
        if len(c) >= 2:
            have[t] = c
    missing = unknown + [t for t in wanted if t not in have]
    if not have:
        return _no_prices(missing, req_start, req_end)

    common = None
    for c in have.values():
        common = set(c.index) if common is None else common & set(c.index)
    dates = sorted(common or [])
    if len(dates) < 2:
        return _no_prices(missing + list(have), req_start, req_end)

    index = pd.DatetimeIndex(dates)
    full = {}
    for t, c in have.items():
        values = c.reindex(index).to_numpy(dtype=float)
        full[t] = values / values[0] * 100
    changes = {t: round(float(v[-1]) - 100, 2) for t, v in full.items()}
    step = max(1, math.ceil(len(dates) / MAX_CHART_POINTS))
    keep = list(range(0, len(dates), step))
    if keep[-1] != len(dates) - 1:
        keep.append(len(dates) - 1)                      # a thinned chart still ends on the last day
    series = {t: [round(float(v[i]), 2) for i in keep] for t, v in full.items()}
    shown = [dates[i].strftime("%Y-%m-%d") for i in keep]

    firsts = {t: c.index[0] for t, c in have.items()}
    reference = pd.Timestamp(req_start) if req_start else min(firsts.values())
    starts_late = (dates[0] - reference).days > LATE_START_DAYS
    latest = max(firsts.values())
    value = {"dates": shown, "series": series, "changes": changes, "missing": missing, "start": shown[0], "end": shown[-1],
             "requested_start": req_start.isoformat() if req_start else None, "requested_end": req_end.isoformat(),
             "starts_late": bool(starts_late), "limited_by": sorted(t for t, f in firsts.items() if f == latest) if starts_late else []}
    if len(_price_cache) >= MAX_CACHED_SERIES:           # forget the oldest comparison
        del _price_cache[min(_price_cache, key=lambda k: _price_cache[k]["expires"])]
    _price_cache[key] = {"value": value, "expires": time.time() + PRICE_CACHE_TTL}
    return value


# ── AI verdict ────────────────────────────────────────────

_verdict_cache = {}
VERDICT_CACHE_TTL = 3600


def verdict(tickers):
    """A short written comparison of these stocks, grounded in their stored data. Cached for an hour."""
    from agent import generate_comparison  # imported here so peers.py and agent.py can import each other
    from screener import get_stock_snapshot

    wanted = []
    for t in tickers:
        t = t.strip().upper()
        if t and t not in wanted:
            wanted.append(t)
    wanted = wanted[:MAX_STOCKS]
    key = tuple(wanted)
    hit = _verdict_cache.get(key)
    if hit and hit["expires"] > time.time():
        return hit["value"]
    snapshots = [x for x in (get_stock_snapshot(t) for t in wanted) if x]
    if len(snapshots) < 2:
        return None
    text = generate_comparison(f"Compare {', '.join(x['ticker'] for x in snapshots)}, treating {snapshots[0]['ticker']} as the main stock", snapshots)
    value = {"verdict": text, "tickers": [x["ticker"] for x in snapshots]}
    _verdict_cache[key] = {"value": value, "expires": time.time() + VERDICT_CACHE_TTL}
    return value
