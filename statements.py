"""
Financial statements for the stock page's Financials tab: the income statement (P&L), the balance sheet and the cash flow,
yearly or quarterly, with the same numbers Yahoo Finance shows on its own Financials page (the same Yahoo source,
"fundamentals time series").

Every number is Yahoo's own: nothing is made up or worked out here, except the one debt-to-equity row below.

Like Yahoo, the yearly view has the last 4 financial years (a 5th, older year that Yahoo sends almost empty is left out,
and so is any column with hardly any numbers in it). The yearly income statement and cash flow start with Yahoo's own
current column (TTM: the last 12 months up to the latest reported quarter), shown as that year ("2026", with
"12 months to 30 Sep 2026" under it); it is left out when Yahoo has none or it is the same date as the latest year.
The balance sheet has no such column, as on Yahoo; its latest quarter is under Quarterly.

When Yahoo's answer leaves out one of the main totals, Yahoo is asked again for just those lines. If it still doesn't
send them, they show as "--". Total revenue is the exception: since December 2026 Yahoo's statements feed doesn't send
it at all (asked alone it answers with nothing), so it comes from Yahoo's company details feed instead (quoteSummary:
incomeStatementHistory for each year, incomeStatementHistoryQuarterly for each quarter, financialData for the last
12 months), matched to the same period-end dates. When those lists come back without revenue, Yahoo's revenue chart data
in the same feed is used (earnings.financialsChart: revenue and net income for each year and quarter, named like
"3Q2027" rather than dated). Each of those is put on a column only if its net income is the same as the net income
already in that column, so a figure can never land on the wrong period; otherwise it stays "--". These are all Yahoo's
own revenue figures, the ones its pages show.

The rows are Yahoo's main rows, in Yahoo's order, with some detail rows under them (level 1) that the page can open.
On the balance sheet the reserves are shown at the top level: retained earnings, and the other reserves
(gains and losses not affecting retained earnings). A debt-to-equity row (total debt / stockholders' equity, as a ratio,
like everywhere else on Aymetrix) is worked out for each column.

If Yahoo sends nothing for a stock, Nasdaq's statements (fewer rows) are used and the answer says so.
Answers are kept in memory for CACHE_SECONDS.
"""
import math
import threading
import time
from datetime import date, datetime, timezone

CACHE_SECONDS = 6 * 3600
YEARS = 4                                    # yearly columns, as on Yahoo
QUARTERS = 5                                 # quarterly columns, as on Yahoo
SPARSE = 0.3                                 # a column with fewer numbers than this share of the fullest one is left out

# the main totals: if Yahoo's full answer leaves one out, Yahoo is asked again for just these lines
TOTALS = {
    "income": ("TotalRevenue", "GrossProfit", "OperatingIncome", "NetIncomeCommonStockholders", "EBITDA"),
    "balance": ("TotalAssets", "TotalLiabilitiesNetMinorityInterest", "TotalEquityGrossMinorityInterest", "TotalDebt"),
    "cashflow": ("OperatingCashFlow", "InvestingCashFlow", "FinancingCashFlow", "FreeCashFlow"),
}
CACHE_MOST = 400

STATEMENTS = ("income", "balance", "cashflow")
PERIODS = ("annual", "quarterly")

# (Yahoo key, label, level): level 0 is a main row, level 1 a detail row under the main row before it
ROWS = {
    "income": [
        ("TotalRevenue", "Total revenue", 0), ("OperatingRevenue", "Operating revenue", 1),
        ("CostOfRevenue", "Cost of revenue", 0),
        ("GrossProfit", "Gross profit", 0),
        ("OperatingExpense", "Operating expense", 0), ("SellingGeneralAndAdministration", "Selling, general and admin", 1),
        ("ResearchAndDevelopment", "Research and development", 1), ("OtherOperatingExpenses", "Other operating expenses", 1),
        ("OperatingIncome", "Operating income", 0),
        ("NetNonOperatingInterestIncomeExpense", "Net non-operating interest income", 0),
        ("InterestIncomeNonOperating", "Interest income (non-operating)", 1), ("InterestExpenseNonOperating", "Interest expense (non-operating)", 1),
        ("OtherIncomeExpense", "Other income / expense", 0), ("SpecialIncomeCharges", "Special income / charges", 1),
        ("OtherNonOperatingIncomeExpenses", "Other non-operating income / expenses", 1),
        ("PretaxIncome", "Pretax income", 0),
        ("TaxProvision", "Tax provision", 0),
        ("NetIncomeCommonStockholders", "Net income to common stockholders", 0), ("NetIncome", "Net income", 1),
        ("MinorityInterests", "Minority interests", 1),
        ("DilutedNIAvailtoComStockholders", "Diluted net income to common stockholders", 0),
        ("BasicEPS", "Basic EPS", 0), ("DilutedEPS", "Diluted EPS", 0),
        ("BasicAverageShares", "Basic average shares", 0), ("DilutedAverageShares", "Diluted average shares", 0),
        ("TotalOperatingIncomeAsReported", "Total operating income as reported", 0),
        ("TotalExpenses", "Total expenses", 0),
        ("NetIncomeFromContinuingAndDiscontinuedOperation", "Net income from continuing and discontinued operations", 0),
        ("NormalizedIncome", "Normalized income", 0),
        ("InterestIncome", "Interest income", 0), ("InterestExpense", "Interest expense", 0), ("NetInterestIncome", "Net interest income", 0),
        ("EBIT", "EBIT", 0), ("EBITDA", "EBITDA", 0),
        ("ReconciledCostOfRevenue", "Reconciled cost of revenue", 0), ("ReconciledDepreciation", "Reconciled depreciation", 0),
        ("NetIncomeFromContinuingOperationNetMinorityInterest", "Net income from continuing operations", 0),
        ("NormalizedEBITDA", "Normalized EBITDA", 0),
        ("TaxRateForCalcs", "Tax rate for calcs", 0),
    ],
    "balance": [
        ("TotalAssets", "Total assets", 0), ("CurrentAssets", "Current assets", 1),
        ("CashCashEquivalentsAndShortTermInvestments", "Cash, equivalents and short-term investments", 1),
        ("Receivables", "Receivables", 1), ("Inventory", "Inventory", 1),
        ("TotalNonCurrentAssets", "Non-current assets", 1), ("NetPPE", "Property, plant and equipment (net)", 1),
        ("GoodwillAndOtherIntangibleAssets", "Goodwill and intangibles", 1),
        ("TotalLiabilitiesNetMinorityInterest", "Total liabilities", 0), ("CurrentLiabilities", "Current liabilities", 1),
        ("TotalNonCurrentLiabilitiesNetMinorityInterest", "Non-current liabilities", 1), ("LongTermDebt", "Long-term debt", 1),
        ("TotalEquityGrossMinorityInterest", "Total equity", 0), ("StockholdersEquity", "Stockholders' equity", 1),
        ("MinorityInterest", "Minority interest", 1),
        ("CapitalStock", "Share capital", 0), ("CommonStock", "Common stock", 1), ("AdditionalPaidInCapital", "Additional paid-in capital", 1),
        ("RetainedEarnings", "Retained earnings (reserves)", 0),
        ("GainsLossesNotAffectingRetainedEarnings", "Other reserves (gains and losses not in retained earnings)", 0),
        ("TreasuryStock", "Treasury stock", 0),
        ("TotalCapitalization", "Total capitalization", 0),
        ("CommonStockEquity", "Common stock equity", 0),
        ("CapitalLeaseObligations", "Capital lease obligations", 0),
        ("NetTangibleAssets", "Net tangible assets", 0),
        ("WorkingCapital", "Working capital", 0),
        ("InvestedCapital", "Invested capital", 0),
        ("TangibleBookValue", "Tangible book value", 0),
        ("TotalDebt", "Total debt", 0),
        ("NetDebt", "Net debt", 0),
        ("DebtToEquity", "Debt to equity", 0),
        ("ShareIssued", "Shares issued", 0),
        ("OrdinarySharesNumber", "Ordinary shares number", 0),
        ("TreasurySharesNumber", "Treasury shares number", 0),
    ],
    "cashflow": [
        ("OperatingCashFlow", "Operating cash flow", 0),
        ("NetIncomeFromContinuingOperations", "Net income from continuing operations", 1),
        ("DepreciationAndAmortization", "Depreciation and amortization", 1), ("StockBasedCompensation", "Stock-based compensation", 1),
        ("ChangeInWorkingCapital", "Change in working capital", 1),
        ("InvestingCashFlow", "Investing cash flow", 0), ("NetPPEPurchaseAndSale", "Property and equipment bought and sold", 1),
        ("NetInvestmentPurchaseAndSale", "Investments bought and sold", 1),
        ("FinancingCashFlow", "Financing cash flow", 0), ("NetIssuancePaymentsOfDebt", "Debt issued minus repaid", 1),
        ("NetCommonStockIssuance", "Shares issued minus bought back", 1), ("CashDividendsPaid", "Dividends paid", 1),
        ("EndCashPosition", "End cash position", 0), ("BeginningCashPosition", "Beginning cash position", 1),
        ("ChangesInCash", "Change in cash", 1),
        ("IncomeTaxPaidSupplementalData", "Income tax paid", 0),
        ("InterestPaidSupplementalData", "Interest paid", 0),
        ("CapitalExpenditure", "Capital expenditure", 0),
        ("IssuanceOfDebt", "Issuance of debt", 0),
        ("RepaymentOfDebt", "Repayment of debt", 0),
        ("RepurchaseOfCapitalStock", "Repurchase of shares", 0),
        ("FreeCashFlow", "Free cash flow", 0),
    ],
}
PER_SHARE = {"BasicEPS", "DilutedEPS"}
SHARES = {"BasicAverageShares", "DilutedAverageShares", "ShareIssued", "OrdinarySharesNumber", "TreasurySharesNumber"}
RATIOS = {"TaxRateForCalcs", "DebtToEquity"}

# Nasdaq's statements (company_profile.financials) when Yahoo has none: its names -> Yahoo's keys
NASDAQ_KEYS = {"revenue": "TotalRevenue", "cost_of_revenue": "CostOfRevenue", "gross_profit": "GrossProfit",
               "operating_expenses": "OperatingExpense", "operating_income": "OperatingIncome", "net_income": "NetIncomeCommonStockholders",
               "cash": "CashCashEquivalentsAndShortTermInvestments", "current_assets": "CurrentAssets", "total_assets": "TotalAssets",
               "current_liabilities": "CurrentLiabilities", "total_liabilities": "TotalLiabilitiesNetMinorityInterest",
               "total_equity": "TotalEquityGrossMinorityInterest", "total_debt": "TotalDebt"}

_cache = {}
_lock = threading.Lock()


class StatementError(Exception):
    pass


def _num(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _day(c):
    if isinstance(c, datetime):
        return c.date()
    if isinstance(c, date):
        return c
    try:
        return datetime.fromisoformat(str(c)[:10]).date()
    except ValueError:
        return None


def _table(df):
    """A Yahoo DataFrame (rows: keys, columns: period-end dates) -> {date: {key: value}}."""
    out = {}
    if df is None or getattr(df, "empty", True):
        return out
    for col in df.columns:
        d = _day(col)
        if not d:
            continue
        vals = {}
        for key, v in df[col].items():
            n = _num(v)
            if n is not None:
                vals[str(key)] = n
        if vals:
            out[d] = vals
    return out


def _ask_again(t, freq, keys):
    """Only these lines from Yahoo (a short request), for totals its full answer left out. {date: {key: value}}"""
    try:
        return _table(t._fundamentals.financials._get_financials_time_series(freq, list(keys)))
    except Exception:                                        # noqa: BLE001 - then they show as "--"
        return {}


def _complete(t, statement, freq, table):
    """Asks again for main totals missing from every column of Yahoo's answer."""
    if not table:
        return table
    missing = [k for k in TOTALS[statement] if all(k not in v for v in table.values())]
    if missing:
        for d, vals in _ask_again(t, freq, missing).items():
            if d in table:
                for k, v in vals.items():
                    table[d].setdefault(k, v)
    return table


SUMMARY_URL = "https://query2.finance.yahoo.com/v10/finance/quoteSummary/"
NEAR_DAYS = 7                       # a details-feed date this close to a statement column's date is the same period
SAME_INCOME = 0.005                 # net incomes this close (0.5%) mean the chart's period is the column's period


def _raw(v):
    return _num(v.get("raw") if isinstance(v, dict) else v)


def summary_revenue(ticker, period):
    """Yahoo's total revenue from its company details feed: ({date: revenue}, last-12-months revenue or None)."""
    from yfinance.data import YfData
    module = "incomeStatementHistory" if period == "annual" else "incomeStatementHistoryQuarterly"
    res = YfData().get_raw_json(SUMMARY_URL + ticker, params={"modules": module + ",financialData,earnings", "formatted": "false",
                                                             "symbol": ticker, "corsDomain": "finance.yahoo.com"})
    r = (((res or {}).get("quoteSummary") or {}).get("result") or [{}])[0] or {}
    by_date = {}
    for x in ((r.get(module) or {}).get(module) or []):
        end, rev = _raw(x.get("endDate")), _raw(x.get("totalRevenue"))
        if end and rev is not None:
            by_date[datetime.fromtimestamp(end, timezone.utc).date()] = rev
    chart = []                                               # [(revenue, net income)] from Yahoo's revenue chart data
    for x in (((r.get("earnings") or {}).get("financialsChart") or {}).get("yearly" if period == "annual" else "quarterly") or []):
        rev, inc = _raw(x.get("revenue")), _raw(x.get("earnings"))
        if rev is not None and inc is not None:
            chart.append((rev, inc))
    return by_date, _raw((r.get("financialData") or {}).get("totalRevenue")), chart


def _same(a, b):
    return a is not None and b is not None and abs(a - b) <= max(abs(a), abs(b)) * SAME_INCOME


def _near(day, dates):
    best = min(dates, key=lambda d: abs((d - day).days), default=None)
    return best if best is not None and abs((best - day).days) <= NEAR_DAYS else None


def add_revenue(ticker, period, periods, current):
    """Fills Yahoo's total revenue into the columns that came without it (see the top of this file)."""
    if not periods or all("TotalRevenue" in v for v in list(periods.values()) + list(current.values())):
        return
    try:
        by_date, ttm, chart = summary_revenue(ticker, period)
    except Exception:                                        # noqa: BLE001 - then it stays "--"
        return
    for day, vals in periods.items():
        hit = _near(day, by_date)
        if "TotalRevenue" not in vals and hit is not None:
            vals["TotalRevenue"] = by_date[hit]
    for day, vals in periods.items():                        # the chart data: only where the net income is the same
        if "TotalRevenue" in vals:
            continue
        inc = vals.get("NetIncome", vals.get("NetIncomeCommonStockholders"))
        hits = [rev for rev, ni in chart if _same(ni, inc)]
        if len(hits) == 1:                                   # exactly one period matches, never a guess between two
            vals["TotalRevenue"] = hits[0]
    if ttm is not None:
        for vals in current.values():
            vals.setdefault("TotalRevenue", ttm)


def yahoo(ticker, statement, period):
    """Yahoo's tables: (periods {date: {key: value}}, current {date: {key: value}} or {})."""
    import yfinance as yf
    t = yf.Ticker(ticker)
    freq = "yearly" if period == "annual" else "quarterly"
    get = {"income": t.get_income_stmt, "balance": t.get_balance_sheet, "cashflow": t.get_cash_flow}[statement]
    periods = _complete(t, statement, freq, _table(get(freq=freq)))
    current = {}
    if period == "annual" and statement != "balance":       # Yahoo's TTM column; its balance sheet has none
        try:
            current = _complete(t, statement, "trailing", _table(get(freq="trailing")))
        except Exception:                                    # noqa: BLE001 - the yearly columns are still worth showing
            current = {}
    if statement == "income":
        add_revenue(ticker, period, periods, current)
    return periods, current


def nasdaq(ticker, statement, period):
    if statement == "cashflow":
        return {}, {}
    import company_profile
    out = {}
    for rec in company_profile.financials(ticker, quarterly=(period == "quarterly")) or []:
        d = _day(rec.get("period_ending"))
        if not d:
            continue
        vals = {NASDAQ_KEYS[k]: _num(v) for k, v in rec.items() if k in NASDAQ_KEYS and _num(v) is not None}
        if vals:
            out[d] = vals
    return out, {}


def _label(d, period):
    return f"{d.month}/{d.day}/{d.year}"


def _full(table):
    """Leaves out columns with hardly any numbers (Yahoo's 5th, older year comes almost empty)."""
    if not table:
        return table
    most = max(len(v) for v in table.values())
    return {d: v for d, v in table.items() if len(v) >= max(2, most * SPARSE)}


def build(ticker, statement, period, periods, current, source):
    """The answer the page draws: columns newest first, then the rows that have at least one number."""
    periods = {d: dict(v) for d, v in _full(periods).items()}
    current = {d: dict(v) for d, v in _full(current).items()} if statement != "balance" else {}
    dates = sorted(periods, reverse=True)[:YEARS if period == "annual" else QUARTERS]
    cols = []
    if current:
        cur_day = max(current)
        if not dates or cur_day > dates[0]:                  # newer than the latest yearly report
            cols.append({"label": str(cur_day.year), "sub": f"12 months to {cur_day:%d %b %Y}", "date": cur_day.isoformat(), "current": True,
                         "values": current[cur_day]})
    for d in dates:
        cols.append({"label": _label(d, period), "sub": "", "date": d.isoformat(), "current": False, "values": periods[d],
                     "year": d.year})
    if statement == "balance":                               # debt to equity, as a ratio, like the rest of Aymetrix
        for c in cols:
            debt, eq = c["values"].get("TotalDebt"), c["values"].get("StockholdersEquity") or c["values"].get("TotalEquityGrossMinorityInterest")
            if debt is not None and eq:
                c["values"]["DebtToEquity"] = round(debt / eq, 4)
    rows = []
    for key, label, level in ROWS[statement]:
        vals = [c["values"].get(key) for c in cols]
        if all(v is None for v in vals):
            continue
        kind = "per_share" if key in PER_SHARE else "shares" if key in SHARES else "ratio" if key in RATIOS else "money"
        rows.append({"key": key, "label": label, "level": level, "kind": kind, "values": vals})
    # a detail row whose own main row is missing becomes a main row, so nothing hangs under the wrong parent
    parent, main = {}, None
    for key, _name, level in ROWS[statement]:
        if level == 0:
            main = key
        else:
            parent[key] = main
    shown = {r["key"] for r in rows}
    for r in rows:
        if r["level"] == 1 and parent.get(r["key"]) not in shown:
            r["level"] = 0
    return {"ticker": ticker, "statement": statement, "period": period, "source": source,
            "columns": [{k: c[k] for k in ("label", "sub", "date", "current")} for c in cols], "rows": rows}


def get(ticker, statement, period, now=None):
    if statement not in STATEMENTS or period not in PERIODS:
        raise StatementError("Choose income, balance or cashflow, and annual or quarterly.")
    now = time.time() if now is None else now
    key = (ticker, statement, period)
    with _lock:
        hit = _cache.get(key)
        if hit and now - hit[0] < CACHE_SECONDS:
            return hit[1]
    source = "Yahoo Finance"
    try:
        periods, current = yahoo(ticker, statement, period)
    except Exception:                                        # noqa: BLE001 - Nasdaq next
        periods, current = {}, {}
    if not periods:
        try:
            periods, current = nasdaq(ticker, statement, period)
            source = "Nasdaq"
        except Exception:                                    # noqa: BLE001
            periods, current = {}, {}
    out = build(ticker, statement, period, periods, current, source)
    if out["rows"]:
        with _lock:
            if len(_cache) >= CACHE_MOST:
                for k in sorted(_cache, key=lambda k: _cache[k][0])[:CACHE_MOST // 4]:
                    del _cache[k]
            _cache[key] = (now, out)
    return out
