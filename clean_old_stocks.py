"""
clean_old_stocks.py - removes old stocks the site no longer tracks.

The database still holds rows from an older, longer stock list: junk entries (AAON2, AKAMAI), and tickers of
companies that were renamed, merged or bought (ATVI, CYCN). Nothing updates them, so they sit in search, the
stock counts and the tables with prices frozen on the day they stopped.

A stock is removed only when BOTH are true:
  - it is not in tickers.py (the 2,095 stocks the site tracks), and
  - its price has not updated for more than 7 days (so the index funds and commodities, which update, are safe).
Users who have an old stock that is only a new name for one we track (a plain rename such as SQ -> XYZ, or a
duplicate entry such as ZOOM or AMAT2) are moved to the tracked ticker first, with the same number of shares, so
their pages show the live price again. A stock that became part of another company with a different number of
shares (CYCN -> KRSA, COG -> DVN) is never moved: it is kept and listed with what it became, to sort out by hand.

    python clean_old_stocks.py            # look only: says what it would remove, changes nothing
    python clean_old_stocks.py --delete   # moves the renames, then removes the old stocks (the stock rows are
                                          # saved first to old_stocks_backup.csv)

Users and their accounts are never changed; only the ticker on their entries moves, for the renames above.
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

# Same company, same shares, new ticker: users' entries can simply move. (Checked against each company's notices.)
RENAMED = {"SQ": "XYZ", "NLOK": "GEN", "FBHS": "FBIN", "PEAK": "DOC", "NRZ": "RITM", "TMK": "GL", "GPS": "GAP", "ABC": "COR",
           "HFC": "DINO", "IIVI": "COHR", "II": "COHR", "ELY": "CALY", "TASER": "AXON",
           # entries written as a name rather than the ticker
           "AKAMAI": "AKAM", "AMSFT": "MSFT", "APTIV": "APTV", "ARHAUS": "ARHS", "ATLASSIAN": "TEAM", "AXCELIS": "ACLS",
           "BAIDU": "BIDU", "BALLARD": "BLDP", "CALUMET": "CLMT", "COPART": "CPRT", "DOCUSIGN": "DOCU", "DROPBOX": "DBX",
           "EDGEWELL": "EPC", "ELANCO": "ELAN", "ELASTIC": "ESTC", "ENOVIS": "ENOV", "EZCORP": "EZPW", "FIVERR": "FVRR",
           "GARTNER": "IT", "H.B.FULLER": "FUL", "HBFR": "FUL", "HEICO": "HEI", "LEIDOS": "LDOS", "MACOM": "MTSI",
           "MOBILEYE": "MBLY", "MOELIS": "MC", "PAYLOCITY": "PCTY", "TYLER": "TYL", "WATTS": "WTS", "WESCO": "WCC",
           "WORKDAY": "WDAY", "ZOOM": "ZM", "ZURN": "ZWS", "AAR": "AIR"}
# Became part of another company, with a different number of shares: listed, never moved.
MERGED = {"CYCN": "KRSA (Korsana; merger and 1-for-7 consolidation)", "COG": "DVN (0.70 Devon per share, via Coterra CTRA)",
          "BCEI": "SM (1.45 SM per Civitas share)", "CREE": "WOLF (old shares mostly cancelled in Wolfspeed's 2025 restructuring)",
          "COLFAX": "ENOV (1-for-3 consolidation)", "UMPQ": "COLB (merger)", "PACW": "BANC (merger)", "LGF-A": "LION (split)",
          "LGF-B": "LION (split)", "CDEV": "PR (merger)", "ARCH": "CNR (merger)", "CEIX": "CNR (merger)", "SWN": "EXE (merger)",
          "NCR": "VYX (split)", "RXN": "ZWS and RRX (split)"}


def renamed_to(old, tracked):
    """The tracked ticker an old one is simply another name for, or None: a plain rename, or a duplicate entry such as
    AMAT2 for AMAT."""
    if old in RENAMED and RENAMED[old] in tracked:
        return RENAMED[old]
    base = old.rstrip("0123456789")
    if base != old and base in tracked:
        return base
    return None


def move_users(cur, present, old, new):
    """Move users' entries from an old ticker to the tracked one it is another name for. Where someone already has the
    new one (a watchlist or wishlist entry, a portfolio holding), the old duplicate entry goes and nothing is added up.
    Returns how many entries moved, and the portfolio holdings left for a person to merge."""
    moved, left = 0, []
    for table, col, extra in USER_TABLES:
        if table not in present:
            continue
        if table in ("watchlist", "user_wishlist", "portfolio"):
            # an entry that would duplicate one the user already has stays put (removed below, except holdings)
            cur.execute(f"UPDATE {table} SET {col}=%s WHERE {col}=%s{extra} AND user_id NOT IN "
                        f"(SELECT user_id FROM (SELECT user_id FROM {table} WHERE {col}=%s{extra}) AS x)", (new, old, new))
            moved += cur.rowcount or 0
            if table == "portfolio":
                cur.execute(f"SELECT user_id FROM portfolio WHERE ticker=%s", (old,))
                left += [(r[0], old, new) for r in cur.fetchall()]
            else:
                cur.execute(f"DELETE FROM {table} WHERE {col}=%s{extra}", (old,))
        else:
            cur.execute(f"UPDATE {table} SET {col}=%s WHERE {col}=%s{extra}", (new, old))
            moved += cur.rowcount or 0
    return moved, left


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
    import stock_requests
    tracked_list = list(dict.fromkeys(list(tickers.ALL_TICKERS) + stock_requests.added_tickers(cur)))   # + stocks added from requests
    tracked = set(tracked_list)
    old = old_stocks(cur, tracked_list)
    held = held_by_users(cur, present, old)
    moves = {t: renamed_to(t, tracked) for t in held if renamed_to(t, tracked)}
    left = []
    if delete and moves:
        total = 0
        for o, n in sorted(moves.items()):
            m, l = move_users(cur, present, o, n)
            total += m
            left += l
        conn.commit()
        print(f"Moved {total} user entries from old tickers to the tracked ones: "
              + ", ".join(f"{o} -> {n}" for o, n in sorted(moves.items())))
        held = held_by_users(cur, present, old)                  # what is still held after the move

    print(f"Tracked stocks (tickers.py): {len(tickers.ALL_TICKERS)}")
    print(f"Old stocks not tracked and not updated for {STALE_DAYS}+ days: {len(old)}")
    if not delete and moves:
        print(f"  held by users, to move to the tracked ticker (same shares): {len(moves)}")
        for o, n in sorted(moves.items()):
            print(f"    {o:10s} -> {n:8s} ({', '.join(held[o])})")
    kept = {t: w for t, w in held.items() if delete or t not in moves}
    print(f"  kept because a user has them: {len(kept)}")
    for t, where in sorted(kept.items()):
        became = f"  became {MERGED[t]}" if t in MERGED else ""
        print(f"    {t:10s} in {', '.join(where)}{became}")
    for uid, o, n in left:
        print(f"    user {uid} holds both {o} and {n} in their portfolio: merge those by hand")
    # what goes: nobody has it (in a look-only run, also what the moves above would free)
    remove = [t for t in old if t not in held or (not delete and t in moves)]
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
