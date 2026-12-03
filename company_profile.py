"""
The stock window's Company section: what the company does, who owns it and its yearly financial statements.

Yahoo's company-details service refuses our server, so this reads Nasdaq's public data instead (the same service
nasdaq.com's own pages use, and the one the IPO calendar already reads from the server):
  company-profile         what the company does, its address, website, phone and key executives
  institutional-holdings  how much of the company funds and other institutions own (from their 13F filings), its top
                          holders and how many bought or sold last quarter
  financials              the yearly income statement and balance sheet (Nasdaq writes them in thousands of dollars)

Each answer is kept for a while (a profile changes rarely, holdings once a quarter) in small, size-limited stores, so a
stock opened twice costs one request. Anything Nasdaq doesn't answer is left out, never guessed.
"""
import html
import re
import threading
import time

import requests

from ipo_data import NASDAQ_HEADERS

BASE = "https://api.nasdaq.com/api/company/{ticker}/{what}"
TIMEOUT = 10
PROFILE_TTL = 7 * 86400
HOLDERS_TTL = 86400
FINANCIALS_TTL = 86400
FAILED_TTL = 600                     # an answer that failed is asked for again after 10 minutes, not on every click
MOST = 300                           # companies kept per store

_stores = {"profile": {}, "holders": {}, "financials": {}}
_lock = threading.Lock()
_TICKER = re.compile(r"^[A-Z][A-Z0-9.\-]{0,9}$")


def _get(store, ticker, what, params, ttl, parse, now=None, key=None):
    """The parsed answer for one ticker from one Nasdaq page, from the store when it is fresh enough."""
    now = now or time.time()
    key = key or ticker
    with _lock:
        hit = _stores[store].get(key)
        if hit and now - hit[0] < (ttl if hit[1] is not None else FAILED_TTL):
            return hit[1]
    value = None
    try:
        r = requests.get(BASE.format(ticker=ticker.replace("-", "."), what=what), params=params,
                         headers=NASDAQ_HEADERS, timeout=TIMEOUT)
        r.raise_for_status()
        value = parse((r.json() or {}).get("data") or {}) or None
    except Exception as e:
        print(f"Nasdaq {what} for {ticker} failed: {e}")
    with _lock:
        s = _stores[store]
        if len(s) >= MOST:
            for k in sorted(s, key=lambda k: s[k][0])[:MOST // 4]:          # make room: the oldest quarter goes
                del s[k]
        s[key] = (now, value)
    return value


# ── reading Nasdaq's text ──
def number(v):
    """'$1,234' → 1234.0, '(1,234)' → -1234.0, '14.5%' → 14.5; None for '--', 'N/A' and the like."""
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip().replace("$", "").replace(",", "").replace("%", "").strip()
    if s.startswith("(") and s.endswith(")"):
        s = "-" + s[1:-1]
    try:
        return float(s)
    except ValueError:
        return None


def _value(data, key):
    v = data.get(key)
    return v.get("value") if isinstance(v, dict) else v


def clean_text(text):
    """Nasdaq's description is HTML from a filing: tags, &nbsp;, hard line breaks and a 'More' link at the end."""
    if not text:
        return None
    t = re.sub(r"<a\b[^>]*>.*?</a>", " ", str(text), flags=re.S | re.I)     # the "More" link
    t = re.sub(r"<[^>]+>", " ", t)
    t = html.unescape(t).replace("\xa0", " ")
    t = re.sub(r"\s+", " ", t).strip()
    t = re.sub(r"(\s*\.\.\.\s*)+$", "", t).strip()                          # the "... More ..." left behind
    if t and t[-1] not in ".!?)\"'":
        t = t + "…"                                                         # Nasdaq cut it short
    return t or None


def tidy_address(text):
    """'THREE LAKES DRIVE, NORTHFIELD, Illinois' → 'Three Lakes Drive, Northfield, Illinois' (short codes like NE or PO stay)."""
    if not text:
        return None
    return re.sub(r"\b[A-Z][A-Z']{2,}\b", lambda m: m.group(0).capitalize(), str(text).strip()) or None


def _date(v):
    """'6/30/2026' → '2026-06-30'."""
    m = re.match(r"^\s*(\d{1,2})/(\d{1,2})/(\d{4})\s*$", str(v or ""))
    return f"{m.group(3)}-{int(m.group(1)):02d}-{int(m.group(2)):02d}" if m else None


# ── the three pages ──
def parse_profile(data):
    if not isinstance(data, dict) or not data:
        return None
    execs = []
    for e in _value(data, "KeyExecutives") or []:
        if isinstance(e, dict) and e.get("name"):
            execs.append({"name": str(e["name"]).strip(), "title": str(e.get("title") or "").strip()})
    ceo = next((e["name"] for e in execs if re.search(r"chief executive|\bceo\b", e["title"], re.I)), None)
    website = (_value(data, "CompanyUrl") or "").strip()
    if website and not re.match(r"^https?://", website, re.I):
        website = "https://" + website
    out = {"company_name": (_value(data, "CompanyName") or "").strip() or None,
           "description": clean_text(_value(data, "CompanyDescription")),
           "address": tidy_address(_value(data, "Address")),
           "phone": (_value(data, "Phone") or "").strip() or None,
           "website": website if re.match(r"^https?://[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}(:\d+)?([/?#][^\s\"'<>]*)?$", website or "") else None,
           "industry": (_value(data, "Industry") or "").strip() or None,
           "sector": (_value(data, "Sector") or "").strip() or None,
           "ceo": ceo, "executives": execs[:6]}
    return out if out["description"] or out["address"] or execs else None


def parse_holders(data):
    """Institutional ownership: the share of the company institutions hold, its top holders and last quarter's buying and
    selling. Nasdaq writes shares outstanding and the total value in millions, and each holder's value in thousands."""
    if not isinstance(data, dict):
        return None
    summary = data.get("ownershipSummary") or {}
    outstanding = number(_value(summary, "ShareoutstandingTotal"))
    outstanding = outstanding * 1e6 if outstanding else None
    pct = number(_value(summary, "SharesOutstandingPCT"))
    value = number(_value(summary, "TotalHoldingsValue"))
    positions = {}
    for block in ("activePositions", "newSoldOutPositions"):
        for r in ((data.get(block) or {}).get("rows") or []):
            if isinstance(r, dict) and r.get("positions"):
                positions[str(r["positions"]).strip()] = {"holders": number(r.get("holders")), "shares": number(r.get("shares"))}
    trans = data.get("holdingsTransactions") or {}
    top = []
    for r in ((trans.get("table") or {}).get("rows") or []):
        if not isinstance(r, dict) or not r.get("ownerName"):
            continue
        shares = number(r.get("sharesHeld"))
        v = number(r.get("marketValue"))
        top.append({"name": str(r["ownerName"]).strip(), "shares": shares,
                    "pct_held": shares / outstanding if shares and outstanding else None,
                    "value": v * 1000 if v is not None else None,
                    "change": number(r.get("sharesChange")), "change_pct": number(r.get("sharesChangePCT")),
                    "date": _date(r.get("date"))})
    top.sort(key=lambda h: -(h["shares"] or 0))
    out = {"institution_pct": pct / 100 if pct is not None else None, "shares_outstanding": outstanding,
           "holdings_value": value * 1e6 if value is not None else None,
           "holders_count": number(trans.get("totalRecords")), "positions": positions, "top_holders": top[:10],
           "as_of": max((h["date"] for h in top if h["date"]), default=None)}
    return out if out["institution_pct"] is not None or top else None


INCOME_ROWS = {"Total Revenue": "revenue", "Cost of Revenue": "cost_of_revenue", "Gross Profit": "gross_profit",
               "Operating Expenses": "operating_expenses", "Operating Income": "operating_income", "Net Income": "net_income"}
BALANCE_ROWS = {"Cash and Cash Equivalents": "cash", "Total Current Assets": "current_assets", "Total Assets": "total_assets",
                "Short-Term Debt / Current Portion of Long-Term Debt": "short_debt", "Total Current Liabilities": "current_liabilities",
                "Long-Term Debt": "long_debt", "Total Liabilities": "total_liabilities", "Total Equity": "total_equity"}


def _table(data, name, rows_map, years):
    t = data.get(name) or {}
    headers = t.get("headers") or {}
    cols = [c for c in headers if c != "value1"]
    for c in cols:
        end = _date(headers.get(c))
        if not end:
            continue
        rec = years.setdefault(end, {"period_ending": end})
        for r in t.get("rows") or []:
            field = rows_map.get(str(r.get("value1") or "").strip())
            if field and field not in rec:                                  # the first "Net Income" row is the company's own
                v = number(r.get(c))
                if v is not None:
                    rec[field] = v * 1000                                   # Nasdaq writes thousands of dollars


def parse_financials(data):
    """Each period, newest first: the income statement and balance sheet in dollars."""
    if not isinstance(data, dict):
        return None
    years = {}
    _table(data, "incomeStatementTable", INCOME_ROWS, years)
    _table(data, "balanceSheetTable", BALANCE_ROWS, years)
    out = []
    for end in sorted(years, reverse=True):
        rec = years[end]
        if len(rec) <= 1:
            continue
        if "short_debt" in rec or "long_debt" in rec:
            rec["total_debt"] = (rec.pop("short_debt", 0) or 0) + (rec.pop("long_debt", 0) or 0)
        out.append(rec)
    return out or None


def profile(ticker):
    return _get("profile", ticker, "company-profile", None, PROFILE_TTL, parse_profile)


def holders(ticker):
    return _get("holders", ticker, "institutional-holdings",
                {"limit": 10, "type": "TOTAL", "sortColumn": "marketValue", "sortOrder": "DESC"}, HOLDERS_TTL, parse_holders)


def financials(ticker, quarterly=False):
    return _get("financials", ticker, "financials", {"frequency": 2 if quarterly else 1}, FINANCIALS_TTL, parse_financials,
                key=ticker + (":q" if quarterly else ":y"))


def valid(ticker):
    return bool(_TICKER.match(ticker or ""))
