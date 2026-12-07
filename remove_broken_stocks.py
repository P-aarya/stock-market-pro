"""
remove_broken_stocks.py - removes every stock whose prices aren't real any more.

A stock is broken, and removed from the database, when any of these is true:
  - no current price, or a junk one (below 1 cent), or its price hasn't updated for a week;
  - Yahoo has no daily price history for it that reaches this week (a ticker that stopped trading, like CYCN after
    it became KRSA: Yahoo may still answer with a price, but its history ends the day it stopped);
  - fewer than 10 days of history (not enough for any chart);
  - its current price is far off (more than 60%) from its own last closing price, which is what a dead ticker's
    mixed-up data looks like (CYCN showed -85.71%).

Safety:
  - A stock Yahoo couldn't be asked about (a batch that came back completely empty, a network error) is never
    removed: it is listed as "couldn't check". If more than 15% couldn't be checked, nothing is removed at all.
  - Commodities and indices (tickers with = or ^ in them) are never touched.
  - Only the stock-data tables change. If a user had a removed stock, they are listed; their own entries stay
    (they just won't show a price for it).
  - If more than 10% of all stocks look broken, nothing is removed: that would mean the check went wrong.

    python remove_broken_stocks.py            # look only: lists every broken stock and why, changes nothing
    python remove_broken_stocks.py --delete   # removes them (the stock rows are saved first to broken_stocks_backup.csv)

Afterwards, any of them still in tickers.py must come out of it too, or fetch_missing_stocks.py would add them back.
"""
import csv
import sys
import time
from datetime import date, datetime, timedelta

import tickers
from clean_old_stocks import STOCK_TABLES, chunks, get_db, held_by_users, tables_present

BATCH = 50
MIN_DAYS = 10
RECENT_DAYS = 7            # the last daily price must be at most this old
STALE_PRICE_DAYS = 7      # a long holiday weekend is never mistaken for a dead stock
MAX_GAP = 0.60             # current price vs last close
MAX_UNCHECKED = 0.15
MAX_BROKEN = 0.10          # more than this looking broken means the check itself went wrong: nothing is removed


def history_summaries(symbols, yf=None, pause=1.0):
    """{ticker: {"days": n, "last_date": date, "last_close": x}} for what Yahoo answered, and the set it couldn't be
    asked about. Only a short summary is kept per stock, never the full history (the shell shares the site's memory)."""
    if yf is None:
        import yfinance as yf
    import pandas as pd
    got, unchecked = {}, set()

    def summary(df):
        df = df.dropna(subset=["Close"])
        if df.empty:
            return {"days": 0, "last_date": None, "last_close": None}
        return {"days": len(df), "last_date": pd.Timestamp(df.index[-1]).date(), "last_close": float(df["Close"].iloc[-1])}

    for i in range(0, len(symbols), BATCH):
        part = symbols[i:i + BATCH]
        print(f"  asking Yahoo {i + 1}-{i + len(part)} of {len(symbols)} ...", flush=True)
        df = None
        for attempt in range(3):
            try:
                df = yf.download(part, period="1y", interval="1d", group_by="ticker", threads=False,
                                 progress=False, auto_adjust=False)
                break
            except Exception as e:
                print(f"    retrying ({type(e).__name__}) ...", flush=True)
                time.sleep(5 * (attempt + 1))
        answered = {}
        if df is not None and not df.empty:
            for t in part:
                try:
                    if isinstance(df.columns, pd.MultiIndex):
                        if t in df.columns.get_level_values(0):
                            answered[t] = summary(df[t])
                    elif len(part) == 1:
                        answered[t] = summary(df)
                except Exception:
                    pass
        if not any(s["days"] for s in answered.values()):
            unchecked.update(part)           # the whole batch came back empty: Yahoo didn't answer, nothing is judged
        else:
            for t in part:
                if t in answered:
                    got[t] = answered[t]
                else:
                    unchecked.add(t)
        del df
        time.sleep(pause)
    return got, unchecked


def judge(row, hist, today):
    """Why a stock is broken (a short reason), or None when it is fine."""
    price, updated = row.get("current_price"), row.get("last_updated")
    if price is None or float(price) < 0.01:
        return f"no real current price ({price})"
    if updated is None or updated < datetime.combine(today - timedelta(days=STALE_PRICE_DAYS), datetime.min.time()):
        return f"price not updated since {updated:%d %b %Y}" if updated else "price never updated"
    if not hist or not hist["days"]:
        return "Yahoo has no price history for it"
    if hist["last_date"] < today - timedelta(days=RECENT_DAYS):
        return f"price history stops on {hist['last_date']:%d %b %Y}"
    if hist["days"] < MIN_DAYS:
        return f"only {hist['days']} days of price history"
    if hist["last_close"] and abs(float(price) / hist["last_close"] - 1) > MAX_GAP:
        return f"current price ${float(price):,.2f} doesn't match its last close ${hist['last_close']:,.2f}"
    return None


def main(argv, yf=None, today=None):
    delete = "--delete" in argv
    today = today or date.today()
    conn = get_db()
    cur = conn.cursor(dictionary=True)
    cur.execute("SELECT ticker,company_name,current_price,last_updated FROM stocks_live ORDER BY ticker")
    rows = [r for r in cur.fetchall() if not any(c in r["ticker"] for c in "=^")]
    print(f"Stocks to check: {len(rows)}")
    hist, unchecked = history_summaries([r["ticker"] for r in rows], yf=yf)

    broken = {}
    for r in rows:
        if r["ticker"] in unchecked:
            continue
        why = judge(r, hist.get(r["ticker"]), today)
        if why:
            broken[r["ticker"]] = (r.get("company_name") or "", why)

    plain = conn.cursor()
    present = tables_present(plain)
    held = held_by_users(plain, present, list(broken))
    in_list = sorted(t for t in broken if t in set(tickers.ALL_TICKERS))

    print(f"\nChecked: {len(rows) - len(unchecked)} | couldn't check: {len(unchecked)} | broken: {len(broken)}")
    for t, (name, why) in sorted(broken.items()):
        note = f"   [users have it: {', '.join(held[t])}]" if t in held else ""
        print(f"  {t:8s} {name[:32]:32s} {why}{note}")
    if unchecked:
        print(f"Couldn't check (kept): {' '.join(sorted(unchecked)[:60])}{' ...' if len(unchecked) > 60 else ''}")
    if in_list:
        print(f"In tickers.py, to take out of it too: {' '.join(in_list)}")

    if not delete:
        print("\nNothing was changed. When this looks right, run:  python remove_broken_stocks.py --delete")
        return 0
    if rows and len(unchecked) / len(rows) > MAX_UNCHECKED:
        print(f"\nNot removing anything: {len(unchecked)} stocks couldn't be checked, so Yahoo may be having trouble. "
              "Try again later.")
        return 1
    if rows and len(broken) / len(rows) > MAX_BROKEN:
        print(f"\nNot removing anything: {len(broken)} stocks look broken, far more than expected, so the check itself "
              "may have gone wrong. Send this list to be looked at.")
        return 1
    if not broken:
        print("\nNothing to remove.")
        return 0

    remove = sorted(broken)
    plain.execute(f"SELECT * FROM stocks_live WHERE ticker IN ({','.join(['%s'] * len(remove))})", remove)
    with open("broken_stocks_backup.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow([d[0] for d in plain.description])
        w.writerows(plain.fetchall())
    print("\nSaved the stock rows to broken_stocks_backup.csv")
    for table in STOCK_TABLES:
        if table in present:
            for part in chunks(remove):
                plain.execute(f"DELETE FROM {table} WHERE ticker IN ({','.join(['%s'] * len(part))})", part)
    conn.commit()
    print(f"Removed {len(remove)} broken stocks.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
