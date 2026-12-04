"""
The four US indices on the Home and Market tabs: their levels today, and which stocks are in each.

Levels come from Yahoo's price charts (^GSPC, ^NDX, ^DJI, ^RUT), asked for at most once a minute and shared by everyone. If Yahoo
can't be reached, the prices of the funds that follow each index (SPY, QQQ, DIA, IWM) are shown instead, marked as such.

Which stocks are in an index: the lists below, as they were on AS_OF. Once a day the S&P 500 and Nasdaq-100 lists are refreshed in
the background from two public lists on GitHub that are kept up to date every day (both read from the index providers' and
Wikipedia's published lists). A download that looks wrong (too few or too many stocks) is ignored and the last good list is kept.
The Dow (30 stocks, changed about once a year) only changes here. The Russell 2000 has about 2,000 stocks and no free published
list, so it shows its level and chart but no stock list.
"""
import csv
import io
import logging
import threading
import time

import requests

log = logging.getLogger(__name__)

AS_OF = "3 Dec 2026"

# key -> (name, Yahoo symbol of the index, the fund that follows it)
INDEXES = {
    "sp500":  ("S&P 500", "^GSPC", "SPY"),
    "nasdaq": ("Nasdaq 100", "^NDX", "QQQ"),
    "dow":    ("Dow Jones", "^DJI", "DIA"),
    "russell": ("Russell 2000", "^RUT", "IWM"),
}
ORDER = list(INDEXES)

SP500 = [
    "A", "AAPL", "ABBV", "ABNB", "ABT", "ACGL", "ACN", "ADBE", "ADI", "ADM", "ADP", "ADSK", "AEE", "AEP", "AES", "AFL", "AIG",
    "AIZ", "AJG", "AKAM", "ALB", "ALGN", "ALL", "ALLE", "AMAT", "AMCR", "AMD", "AME", "AMGN", "AMP", "AMT", "AMZN", "ANET",
    "AON", "AOS", "APA", "APD", "APH", "APO", "APP", "APTV", "ARE", "ARES", "ATO", "AVGO", "AVY", "AWK", "AXON", "AXP", "AZO",
    "BA", "BAC", "BALL", "BAX", "BBY", "BDX", "BE", "BEN", "BF-B", "BG", "BIIB", "BKNG", "BKR", "BLK", "BMY", "BNY", "BR",
    "BRK-B", "BRO", "BSX", "BX", "BXP", "C", "CAH", "CARR", "CASY", "CAT", "CB", "CBOE", "CBRE", "CCI", "CCL", "CDNS", "CDW",
    "CEG", "CF", "CFG", "CHD", "CHRW", "CHTR", "CI", "CIEN", "CINF", "CL", "CLX", "CMCSA", "CME", "CMG", "CMI", "CMS", "CNC",
    "CNP", "COF", "COHR", "COIN", "COO", "COP", "COR", "COST", "CPAY", "CPRT", "CPT", "CRH", "CRL", "CRM", "CRWD", "CSCO",
    "CSGP", "CSX", "CTAS", "CTSH", "CVNA", "CVS", "CVX", "D", "DAL", "DASH", "DD", "DDOG", "DE", "DECK", "DELL", "DG", "DGX",
    "DHI", "DHR", "DIS", "DLR", "DLTR", "DOC", "DOV", "DOW", "DPZ", "DRI", "DTE", "DUK", "DVA", "DVN", "DXCM", "EBAY", "ECHO",
    "ECL", "ED", "EFX", "EG", "EIX", "EL", "ELV", "EME", "EMR", "EOG", "EQIX", "EQT", "ERIE", "ES", "ESS", "ETN", "ETR",
    "EVRG", "EW", "EXC", "EXE", "EXPD", "EXPE", "EXR", "F", "FANG", "FAST", "FCX", "FDS", "FDX", "FDXF", "FE", "FERG", "FFIV",
    "FICO", "FIS", "FISV", "FITB", "FIX", "FLEX", "FOX", "FOXA", "FRT", "FSLR", "FTNT", "FTV", "GD", "GDDY", "GE", "GEHC",
    "GEN", "GEV", "GILD", "GIS", "GL", "GLW", "GM", "GNRC", "GOOG", "GOOGL", "GPC", "GPN", "GRMN", "GS", "GWW", "HAL", "HAS",
    "HBAN", "HCA", "HD", "HIG", "HII", "HLT", "HON", "HONA", "HOOD", "HPE", "HPQ", "HRL", "HSIC", "HST", "HSY", "HUBB", "HUM",
    "HWM", "IBKR", "IBM", "ICE", "IDXX", "IEX", "IFF", "ILMN", "INCY", "INTC", "INTU", "INVH", "IP", "IQV", "IR", "IRM",
    "ISRG", "IT", "ITW", "IVZ", "J", "JBHT", "JBL", "JCI", "JKHY", "JNJ", "JPM", "KDP", "KEY", "KEYS", "KHC", "KIM", "KKR",
    "KLAC", "KMB", "KMI", "KO", "KR", "L", "LDOS", "LEN", "LH", "LHX", "LII", "LIN", "LITE", "LLY", "LMT", "LNT", "LOW",
    "LRCX", "LULU", "LUV", "LVS", "LYB", "LYV", "MA", "MAA", "MAR", "MAS", "MCD", "MCHP", "MCK", "MCO", "MDLZ", "MDT", "MET",
    "META", "MGM", "MKC", "MLM", "MMM", "MNST", "MO", "MOS", "MPC", "MPWR", "MRK", "MRNA", "MRSH", "MRVL", "MS", "MSCI",
    "MSFT", "MSI", "MTB", "MTD", "MU", "NCLH", "NDAQ", "NDSN", "NEE", "NEM", "NFLX", "NI", "NKE", "NOC", "NOW", "NRG", "NSC",
    "NTAP", "NTRS", "NUE", "NVDA", "NVR", "NWS", "NWSA", "NXPI", "O", "ODFL", "OKE", "OKTA", "OMC", "ON", "ORCL", "ORLY",
    "OTIS", "OXY", "P", "PANW", "PAYX", "PCAR", "PCG", "PEG", "PEP", "PFE", "PFG", "PG", "PGR", "PH", "PHM", "PKG", "PLD",
    "PLTR", "PM", "PNC", "PNR", "PNW", "PODD", "PPG", "PPL", "PRU", "PSA", "PSX", "PTC", "PWR", "PYPL", "Q", "QCOM", "RCL",
    "RDDT", "REG", "REGN", "RF", "RJF", "RL", "RMD", "ROK", "ROL", "ROP", "ROST", "RSG", "RTX", "RVTY", "SBAC", "SBUX", "SCHW",
    "SHW", "SJM", "SKYD", "SLB", "SMCI", "SNA", "SNDK", "SNPS", "SO", "SOLV", "SPG", "SPGI", "SRE", "STE", "STLD", "STT",
    "STX", "STZ", "SW", "SWK", "SWKS", "SYF", "SYK", "SYY", "T", "TDG", "TDY", "TECH", "TEL", "TER", "TFC", "TGT", "TJX",
    "TKO", "TMO", "TMUS", "TPL", "TPR", "TRGP", "TRMB", "TROW", "TRV", "TSCO", "TSLA", "TSN", "TT", "TTWO", "TWLO", "TXN",
    "TXT", "TYL", "UAL", "UBER", "UDR", "UHS", "ULTA", "UNH", "UNP", "UPS", "URI", "USB", "V", "VEEV", "VICI", "VLO", "VLTO",
    "VMC", "VMRK", "VRSK", "VRSN", "VRT", "VRTX", "VST", "VTR", "VTRS", "VYLR", "VZ", "WAB", "WAT", "WDAY", "WDC", "WEC",
    "WELL", "WFC", "WM", "WMB", "WMT", "WRB", "WSM", "WST", "WTW", "WY", "WYNN", "XEL", "XOM", "XYL", "XYZ", "YUM", "ZBH",
    "ZBRA", "ZTS",
]

NASDAQ100 = [
    "AAPL", "ABNB", "ADBE", "ADI", "ADP", "ADSK", "AEP", "ALAB", "ALNY", "AMAT", "AMD", "AMGN", "AMZN", "APP", "ARM", "ASML",
    "AVGO", "AXON", "BKNG", "BKR", "CCEP", "CDNS", "CEG", "CMCSA", "COST", "CPRT", "CRWD", "CRWV", "CSCO", "CSX", "CTAS",
    "DASH", "DDOG", "DXCM", "EXC", "FANG", "FAST", "FER", "FTNT", "GEHC", "GILD", "GOOG", "GOOGL", "HON", "HONA", "IDXX",
    "INTC", "INTU", "ISRG", "KDP", "KLAC", "LIN", "LITE", "LRCX", "MAR", "MCHP", "MDLZ", "MELI", "META", "MNST", "MPWR",
    "MRNA", "MRVL", "MSFT", "MSTR", "MU", "NBIS", "NFLX", "NVDA", "NXPI", "ODFL", "ORLY", "PANW", "PAYX", "PCAR", "PDD", "PEP",
    "PLTR", "PYPL", "QCOM", "REGN", "RKLB", "ROP", "ROST", "SBUX", "SHOP", "SNDK", "SNPS", "SPCX", "STX", "TER", "TMUS", "TRI",
    "TSLA", "TTWO", "TXN", "VRTX", "WDAY", "WDC", "WMT", "XEL",
]

# Alphabet replaced Verizon on 29 June 2026.
DOW30 = [
    "AAPL", "AMGN", "AMZN", "AXP", "BA", "CAT", "CRM", "CSCO", "CVX", "DIS", "GOOGL", "GS", "HD", "HON", "IBM", "JNJ", "JPM", "KO",
    "MCD", "MMM", "MRK", "MSFT", "NKE", "NVDA", "PG", "SHW", "TRV", "UNH", "V", "WMT",
]

# Second share classes: the site tracks one class per company, so these are shown as the class it has.
SAME_COMPANY = {"GOOG": "GOOGL", "FOX": "FOXA", "NWS": "NWSA"}

SOURCES = {
    "sp500": ("https://raw.githubusercontent.com/datasets/s-and-p-500-companies/main/data/constituents.csv", "Symbol", (480, 520)),
    "nasdaq": ("https://raw.githubusercontent.com/chinobing/historical_nasdaq100_constituents/main/nasdaq100_constituents.csv", "ticker", (95, 110)),
}
REFRESH_EVERY = 24 * 3600

_members = {"sp500": list(SP500), "nasdaq": list(NASDAQ100), "dow": list(DOW30), "russell": None}
_checked = [0.0]
_refreshing = threading.Lock()


def parse_list(text, column, size):
    """The tickers in a downloaded CSV list ("BRK.B" written as the site writes it, "BRK-B"), or None when it doesn't look right."""
    try:
        rows = csv.DictReader(io.StringIO(text))
        tickers = sorted({(r.get(column) or "").strip().upper().replace(".", "-") for r in rows} - {""})
    except Exception:
        return None
    if not (size[0] <= len(tickers) <= size[1]) or not all(t.replace("-", "").isalnum() and len(t) <= 6 for t in tickers):
        return None
    return tickers


def _refresh():
    for key, (url, column, size) in SOURCES.items():
        try:
            r = requests.get(url, timeout=20)
            r.raise_for_status()
            tickers = parse_list(r.text, column, size)
            if tickers:
                _members[key] = tickers
            else:
                log.warning("The %s list downloaded from %s didn't look right; keeping the last good one", key, url)
        except Exception as e:
            log.warning("Couldn't refresh the %s list: %s", key, e)


def _maybe_refresh(now=None):
    """Start a background refresh when the lists are more than a day old (never waits for it)."""
    now = now or time.time()
    if now - _checked[0] < REFRESH_EVERY or not _refreshing.acquire(blocking=False):
        return
    _checked[0] = now

    def run():
        try:
            _refresh()
        finally:
            _refreshing.release()
    threading.Thread(target=run, daemon=True, name="index-lists").start()


def members(key):
    """The tickers in an index, as the site writes them (one share class per company), or None when there is no list."""
    _maybe_refresh()
    tickers = _members.get(key)
    if tickers is None:
        return None
    return sorted({SAME_COMPANY.get(t, t) for t in tickers})


# ── levels ──
_LEVELS_TTL = 60
_levels = {"at": 0.0, "data": None}
_levels_lock = threading.Lock()


def _download_levels(yf):
    """{symbol: (last, previous close)} for the four indices, from one request to Yahoo's price charts."""
    symbols = [INDEXES[k][1] for k in ORDER]
    data = yf.download(symbols, period="5d", interval="1d", progress=False, threads=False, auto_adjust=False, group_by="column")
    out = {}
    closes = data["Close"] if data is not None and not data.empty else None
    for s in symbols:
        try:
            col = closes[s].dropna()
            if len(col) >= 2:
                out[s] = (float(col.iloc[-1]), float(col.iloc[-2]))
        except Exception:
            pass
    return out


def levels(yf, etf_loader):
    """The four indices in order: key, name, symbol, level, change, change_pct, and "fund" (the fund's ticker) when the level is the
    fund's price because the index itself couldn't be read. `etf_loader()` gives the funds' prices, {ticker: (price, change, change_pct)};
    it is only called when an index is missing."""
    with _levels_lock:
        if _levels["data"] is not None and time.time() - _levels["at"] < _LEVELS_TTL:
            return _levels["data"]
        try:
            got = _download_levels(yf)
        except Exception as e:
            log.warning("Couldn't read the index levels: %s", e)
            got = {}
        etf_rows = etf_loader() if len(got) < len(ORDER) else {}
        out = []
        for key in ORDER:
            name, symbol, fund = INDEXES[key]
            row = {"key": key, "name": name, "symbol": symbol, "level": None, "change": None, "change_pct": None, "fund": None,
                   "has_list": _members.get(key) is not None}
            if symbol in got:
                last, prev = got[symbol]
                row.update(level=round(last, 2), change=round(last - prev, 2), change_pct=round((last - prev) / prev * 100, 2) if prev else None)
            elif fund in etf_rows:
                price, change, pct = etf_rows[fund]
                row.update(level=price, change=change, change_pct=pct, fund=fund)
            out.append(row)
        _levels.update(at=time.time(), data=out)   # kept for a minute either way: a slow or failing Yahoo isn't asked again at once
        return out


def summary(rows):
    """Up, down and unchanged counts and the average change of an index's stocks, from their rows."""
    pcts = [r["price_change_pct"] for r in rows if r.get("price_change_pct") is not None]
    return {"up": sum(1 for p in pcts if p > 0), "down": sum(1 for p in pcts if p < 0), "flat": sum(1 for p in pcts if p == 0),
            "avg_change_pct": round(sum(pcts) / len(pcts), 2) if pcts else None}
