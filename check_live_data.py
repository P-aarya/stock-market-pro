"""
How fresh is every number on Aymetrix, and which data sources answer our server right now?

Run it in the Render Shell of the price worker (aymetrix-prices) or the website (aymetrix):
    python check_live_data.py

It changes nothing. Part 1 shows, for each kind of number, how many stocks have it and how old the newest and oldest are.
Part 2 asks Yahoo and Nasdaq once each for one stock (AAPL) and says which answered.
"""
import os
import time
from datetime import datetime

from dotenv import load_dotenv

load_dotenv()

CHECKS = [
    ("Prices (live, every minute)", "stocks_live", "last_updated", "current_price"),
    ("Company value / P/E starting point (Yahoo)", "stocks_live", "base_at", "base_price"),
    ("Indicators (RSI, averages, MACD)", "stocks_technicals", "last_updated", "rsi_14"),
    ("Fundamentals (EPS, margins, growth)", "stocks_fundamentals", "last_updated", "eps"),
    ("Dividends", "stocks_dividends", "last_updated", "dividend_rate"),
    ("Analyst targets", "stocks_analyst", "last_updated", "target_price"),
    ("Earnings dates", "stocks_earnings", "last_updated", "next_earnings_date"),
    ("Forecasts", "stocks_predictions", "last_updated", "target_1m"),
]


def age(dt):
    if not dt:
        return "never"
    s = (datetime.now() - dt).total_seconds()
    if s < 3600:
        return f"{s / 60:.0f} min ago"
    if s < 2 * 86400:
        return f"{s / 3600:.0f} hours ago"
    return f"{s / 86400:.0f} days ago"


def part1():
    from screener import get_db_connection
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("SELECT COUNT(*) FROM stocks_live WHERE current_price IS NOT NULL")
    total = cur.fetchone()[0]
    print(f"\n1. HOW FRESH THE SAVED NUMBERS ARE ({total} stocks with a price)\n")
    print(f"  {'What':44} {'stocks':>7}  {'newest':>14}  {'oldest':>14}  older than 8 days")
    for label, table, when, col in CHECKS:
        try:
            cur.execute(f"SELECT COUNT({col}), MAX({when}), MIN({when}), "
                        f"SUM({when} < NOW() - INTERVAL 8 DAY) FROM {table} WHERE {col} IS NOT NULL")
            n, newest, oldest, old = cur.fetchone()
            print(f"  {label:44} {n:>7}  {age(newest):>14}  {age(oldest):>14}  {int(old or 0)}")
        except Exception as e:                               # noqa: BLE001
            print(f"  {label:44} not available ({str(e)[:60]})")
    conn.close()


def try_it(label, fn):
    started = time.time()
    try:
        result = fn()
        print(f"  ✅ {label:46} {result}  ({time.time() - started:.1f} s)")
    except Exception as e:                                   # noqa: BLE001
        print(f"  ❌ {label:46} {type(e).__name__}: {str(e)[:90]}")


def part2():
    import yfinance as yf
    print("\n2. WHICH SOURCES ANSWER THIS SERVER (one request each, for AAPL)\n")

    def spark():
        import scheduler
        rows = scheduler.fetch_spark(["AAPL"])
        return f"price {rows['AAPL']['current_price']}"

    def chart():
        h = yf.Ticker("AAPL").history(period="1y")
        return f"{len(h)} daily prices"

    def batch_quote():
        from yahoo_batch import _one_batch
        q = _one_batch(["AAPL"]).get("AAPL") or {}
        if not q:
            raise RuntimeError("empty answer")
        return f"company value {q.get('marketCap')}, P/E {q.get('trailingPE')}"

    def details():
        info = yf.Ticker("AAPL").info
        if not info or len(info) < 20:
            raise RuntimeError("refused or empty")
        return f"{len(info)} fields, margin {info.get('profitMargins')}"

    def search():
        q = yf.Search("apple", max_results=3, news_count=0, raise_errors=True).quotes
        return f"{len(q)} results"

    def nasdaq_shares():
        import company_profile
        h = company_profile.holders("AAPL") or {}
        return f"shares outstanding {h.get('shares_outstanding')}"

    def nasdaq_results():
        import company_profile
        return f"{len(company_profile.financials('AAPL') or [])} years of results"

    try_it("Yahoo spark (live prices)", spark)
    try_it("Yahoo chart (price history, indicators)", chart)
    try_it("Yahoo batch quote (company value, P/E)", batch_quote)
    try_it("Yahoo details (margins, growth, targets)", details)
    try_it("Yahoo search (stock requests)", search)
    try_it("Nasdaq shares outstanding", nasdaq_shares)
    try_it("Nasdaq financial results", nasdaq_results)


if __name__ == "__main__":
    print("=" * 70)
    print(f"  AYMETRIX DATA CHECK  {datetime.now():%Y-%m-%d %H:%M} (server time)  DB: {os.getenv('DB_HOST', '?')}")
    print("=" * 70)
    try:
        part1()
    except Exception as e:                                   # noqa: BLE001
        print(f"\n  Could not read the database: {e}")
    part2()
    print()
