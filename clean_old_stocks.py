"""
clean_old_stocks.py - removes old stocks the site no longer tracks.

The database still holds rows from an older, longer stock list: junk entries (AAON2, AKAMAI), and tickers of
companies that were renamed, merged or bought (ATVI, CYCN). Nothing updates them, so they sit in search, the
stock counts and the tables with prices frozen on the day they stopped.

A stock is removed only when BOTH are true:
  - it is not in tickers.py (the 2,095 stocks the site tracks), and
  - its price has not updated for more than 7 days (so the index funds and commodities, which update, are safe).
A stock that anyone still holds, watches, has an alert on or has on their wishlist is kept, and listed, so their
page keeps its last price; those are better handled one by one.

    python clean_old_stocks.py            # look only: says what it would remove, changes nothing
    python clean_old_stocks.py --delete   # removes them (the stock rows are saved first to old_stocks_backup.csv)

Only the stock-data tables are touched. Users, portfolios, transactions and the rest are never changed.
"""
import csv
import os
import sys

from dotenv import load_dotenv

import tickers

load_dotenv()

STALE_DAYS = 7
# where a stock's data lives, by table; all keyed by "ticker"
STOCK_TABLES = ["stocks_live", "stocks_fundamentals", "stocks_technicals", "stocks_analyst", "stocks_dividends",
                "stocks_smartmoney", "stocks_earnings", "stocks_historical", "stocks_predictions", "stocks_prediction_log",
                "stocks_peers", "stocks_sentiment", "stocks_sentiment_history"]
# where users keep stocks: (table, column, extra condition)
USER_TABLES = [("portfolio", "ticker", ""), ("transactions", "ticker", ""), ("watchlist", "ticker", ""),
               ("price_alerts", "ticker", ""), ("user_wishlist", "name", " AND kind='stock'")]


def get_db():
    import mysql.connector
    config = {"host": os.getenv("DB_HOST", "localhost"), "port": int(os.getenv("DB_PORT", 3306)),
              "user": os.getenv("DB_USER", "root"), "password": os.getenv("DB_PASSWORD") or os.getenv("DB_PASS") or "",
              "database": os.getenv("DB_NAME", "stock_market_pro_db"), "connection_timeout": 20}
    if os.getenv("DB_SSL", "false").lower() == "true":
        config["ssl_disabled"] = False
    return mysql.connector.connect(**config)


def tables_present(cur):
    cur.execute("SHOW TABLES")
    return {r[0] for r in cur.fetchall()}


def old_stocks(cur, tracked):
    """Tickers in stocks_live that the site doesn't track and whose price stopped updating."""
    cur.execute(f"SELECT ticker FROM stocks_live WHERE last_updated IS NULL OR last_updated < NOW() - INTERVAL {STALE_DAYS} DAY")
    return sorted({r[0] for r in cur.fetchall()} - set(tracked))


def held_by_users(cur, present, candidates):
    """The candidates that some user still holds, watches, has an alert on or wishes for: {ticker: [where]}."""
    held = {}
    want = set(candidates)
    for table, col, extra in USER_TABLES:
        if table not in present:
            continue
        cur.execute(f"SELECT DISTINCT {col} FROM {table} WHERE {col} IS NOT NULL{extra}")
        for (t,) in cur.fetchall():
            t = str(t).upper().strip()
            if t in want:
                held.setdefault(t, []).append(table)
    return held


def chunks(items, n=200):
    for i in range(0, len(items), n):
        yield items[i:i + n]


def main(argv):
    delete = "--delete" in argv
    conn = get_db()
    cur = conn.cursor()
    present = tables_present(cur)
    old = old_stocks(cur, tickers.ALL_TICKERS)
    held = held_by_users(cur, present, old)
    remove = [t for t in old if t not in held]

    print(f"Tracked stocks (tickers.py): {len(tickers.ALL_TICKERS)}")
    print(f"Old stocks not tracked and not updated for {STALE_DAYS}+ days: {len(old)}")
    print(f"  kept because a user has them: {len(held)}")
    for t, where in sorted(held.items()):
        print(f"    {t:10s} in {', '.join(where)}")
    print(f"  to remove: {len(remove)}")
    if remove:
        print("    " + " ".join(remove[:40]) + (" ..." if len(remove) > 40 else ""))
    counts = {}
    for table in STOCK_TABLES:
        if table not in present:
            continue
        n = 0
        for part in chunks(remove):
            cur.execute(f"SELECT COUNT(*) FROM {table} WHERE ticker IN ({','.join(['%s'] * len(part))})", part)
            n += cur.fetchone()[0]
        counts[table] = n
    print("Rows by table: " + ", ".join(f"{t} {n}" for t, n in counts.items() if n))

    if not delete:
        print("\nNothing was changed. When this looks right, run:  python clean_old_stocks.py --delete")
        return 0
    if not remove:
        print("\nNothing to remove.")
        return 0

    # a copy of the stock rows first, so a mistake can be put back
    cur.execute(f"SELECT * FROM stocks_live WHERE ticker IN ({','.join(['%s'] * len(remove))})", remove)
    with open("old_stocks_backup.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow([d[0] for d in cur.description])
        w.writerows(cur.fetchall())
    print("\nSaved the stock rows to old_stocks_backup.csv")
    for table in counts:
        for part in chunks(remove):
            cur.execute(f"DELETE FROM {table} WHERE ticker IN ({','.join(['%s'] * len(part))})", part)
    conn.commit()
    print(f"Removed {len(remove)} old stocks from {len(counts)} tables.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
