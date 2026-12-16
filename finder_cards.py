"""
The AI Stock Finder's short answer cards: one card per stock, simple enough for someone new to the market and quick to
read for someone who isn't.

    Does           what the company does, in a few words                                              (written by the AI)
    4 boxes        Growth (sales against a year before), Profit (the latest 3 months, and the past year),
                   Analysts (their view and average target) and Risk: the number, and one plain line
    Past year      how the price did over the past year: up or down how much, its lowest and highest
    Why it moves   why the price goes up and down so much, in one plain sentence                      (written by the AI)
    In short       what kind of stock it is and who it might suit                                     (written by the AI)
    Big investors  large funds' share and whether more of them bought or sold last quarter (Nasdaq)
    Before you trade   the next results date, and two plain tips

Every number, and every line about a number, is worked out here from our own data and Yahoo's reports. The AI only writes
the short sentences, from those same facts, and is told never to write a number. Anything we don't have is left out.
"""
import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime

log = logging.getLogger(__name__)

MAX_CARDS = 3                     # a search shows at most this many cards; the rest are listed as other matches

FACTS_SQL = """
    SELECT l.ticker, l.company_name, l.sector, l.industry, l.current_price, l.price_change_pct,
           f.revenue_growth, f.profit_margin, f.net_income, f.beta,
           p.risk_level, p.price_history,
           a.analyst_rating, a.target_price, a.upside_pct, a.num_analysts,
           sm.institutional_ownership, e.next_earnings_date
    FROM stocks_live l
    LEFT JOIN stocks_fundamentals f ON f.ticker = l.ticker
    LEFT JOIN stocks_predictions p ON p.ticker = l.ticker
    LEFT JOIN stocks_analyst a ON a.ticker = l.ticker
    LEFT JOIN stocks_smartmoney sm ON sm.ticker = l.ticker
    LEFT JOIN stocks_earnings e ON e.ticker = l.ticker
    WHERE l.ticker IN ({})
"""
NEWS_SQL = "SELECT ticker, headlines, updated_at AS headlines_at FROM stocks_sentiment WHERE ticker IN ({})"

TIPS = {
    "growth": "How much more the company sold than a year before. Fast growth often means a higher share price later, but it can slow down.",
    "profit": "What the company kept after paying all its costs and taxes: in its latest 3 months, and over the past year. These are the company's own reported figures.",
    "analysts": "Analysts at banks and research firms study the company and say whether they'd buy, hold or sell, and where they think the price will be in about a year. They are often wrong, so treat it as one opinion.",
    "risk": "How much the price usually swings compared with the whole stock market. Higher risk means bigger ups and downs.",
}
RATINGS = {"strong_buy": "Strong buy", "buy": "Buy", "hold": "Hold", "underperform": "Sell", "sell": "Sell", "strong_sell": "Strong sell"}


def _num(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f and abs(f) != float("inf") else None


# ── the four boxes ──

def money(v):
    """$31.9B, $850M, $12.3M, −$1.2B: a company-sized amount in a few characters."""
    sign, v = ("−" if v < 0 else ""), abs(v)
    for size, unit in ((1e12, "T"), (1e9, "B"), (1e6, "M")):
        if v >= size:
            n = v / size
            return f"{sign}${n:.1f}{unit}" if n < 100 else f"{sign}${n:.0f}{unit}"
    return f"{sign}${v:,.0f}"


def growth_box(s):
    g = _num(s.get("revenue_growth"))
    if g is None:
        return {"key": "growth", "label": "Growth", "value": "Not available", "line": "Sales growth isn't available for this company.", "tip": TIPS["growth"]}
    pct = g * 100
    how = ("Growing very fast." if pct >= 25 else "Growing fast." if pct >= 10 else "Growing steadily." if pct >= 3 else
           "Growing slowly." if pct >= 0 else "Sales are shrinking.")
    line = (f"Sold {pct:.0f}% more than a year ago. {how}" if pct >= 0.5 else
            f"Sold {abs(pct):.0f}% less than a year ago. {how}" if pct <= -0.5 else "Sold about the same as a year ago.")
    return {"key": "growth", "label": "Growth", "value": f"{pct:+.0f}%", "line": line, "tip": TIPS["growth"]}


def profit_box(s, quarter=None):
    """The profit of the latest 3 months (Yahoo's quarterly report) as the number, and the past year's (Yahoo's last 12 months)
    in the line. `quarter`: {"amount", "date"} or None."""
    year = _num(s.get("net_income"))
    q = _num((quarter or {}).get("amount"))
    year_line = "" if year is None else (f"{money(year)} over the past year." if year >= 0 else f"Lost {money(abs(year))} over the past year.")
    if q is not None:
        when = _short_date((quarter or {}).get("date"))
        latest = f"in the latest 3 months{f' (to {when})' if when else ''}"
        line = (f"Profit {latest}." if q >= 0 else f"A loss {latest}.") + (f" {year_line}" if year_line else "")
        return {"key": "profit", "label": "Profit", "value": money(q), "line": line, "tip": TIPS["profit"]}
    if year is not None:
        return {"key": "profit", "label": "Profit", "value": money(year),
                "line": ("Over the past year." if year >= 0 else "A loss over the past year.") + " The latest 3 months aren't available.",
                "tip": TIPS["profit"]}
    return {"key": "profit", "label": "Profit", "value": "Not available", "line": "Profit figures aren't available for this company.", "tip": TIPS["profit"]}


def analysts_box(s):
    rating = RATINGS.get(str(s.get("analyst_rating") or "").strip().lower())
    n, target, up = _num(s.get("num_analysts")), _num(s.get("target_price")), _num(s.get("upside_pct"))
    if not rating:
        return {"key": "analysts", "label": "Analysts", "value": "No view yet", "line": "No analysts cover this company yet.", "tip": TIPS["analysts"]}
    who = f"{n:.0f} analysts" if n and n >= 2 else "One analyst" if n == 1 else "Analysts"
    if target and up is not None:
        where = (f"{abs(up):.0f}% above today's price" if up >= 0.5 else f"{abs(up):.0f}% below today's price" if up <= -0.5
                 else "about today's price")
        line = f"{who}. They expect about ${target:,.0f} in a year, {where}."
    else:
        line = f"{who} on average."
    return {"key": "analysts", "label": "Analysts", "value": rating, "line": line, "tip": TIPS["analysts"]}


def risk_box(s):
    beta = _num(s.get("beta"))
    level = str(s.get("risk_level") or "").strip().title()
    if level not in ("Low", "Medium", "High"):
        level = None if beta is None else "High" if beta > 1.3 else "Low" if beta < 0.8 else "Medium"
    if level is None:
        return {"key": "risk", "label": "Risk", "value": "Not available", "line": "We can't tell how much it swings yet.", "tip": TIPS["risk"]}
    line = ("Its price swings more than most stocks. Bigger ups and downs." if (beta is not None and beta > 1.3) or (beta is None and level == "High")
            else "Its price swings less than most stocks. Usually calmer." if (beta is not None and beta < 0.8) or (beta is None and level == "Low")
            else "Its price swings about as much as most stocks.")
    return {"key": "risk", "label": "Risk", "value": level, "line": line, "tip": TIPS["risk"]}


def _short_date(d):
    if isinstance(d, str):
        try:
            d = datetime.strptime(d[:10], "%Y-%m-%d").date()
        except ValueError:
            return ""
    if isinstance(d, datetime):
        d = d.date()
    return f"{d.day} {d:%b %Y}" if isinstance(d, date) else ""


def past_year(s, today=None):
    """How the price did over the past year, from the daily prices the nightly forecast saves: one plain line, or ""."""
    today = today or date.today()
    hist = s.get("price_history")
    if isinstance(hist, (str, bytes)):
        try:
            hist = json.loads(hist)
        except ValueError:
            hist = None
    points = []
    for p in hist if isinstance(hist, list) else []:
        try:
            points.append((datetime.strptime(str(p["date"])[:10], "%Y-%m-%d").date(), float(p["price"])))
        except (KeyError, TypeError, ValueError):
            continue
    points = sorted(x for x in points if x[1] > 0 and (today - x[0]).days <= 370)
    now = _num(s.get("current_price")) or (points[-1][1] if points else None)
    if len(points) < 20 or not now:
        return ""
    start_day, start = points[0]
    low, high = min(min(p for _, p in points), now), max(max(p for _, p in points), now)
    pct = (now - start) / start * 100
    since = "over the past year" if (today - start_day).days >= 330 else f"since {start_day:%B %Y}"
    move = (f"Up {pct:.0f}% {since}" if pct >= 0.5 else f"Down {abs(pct):.0f}% {since}" if pct <= -0.5 else f"About the same as {since.replace('over the past year', 'a year ago')}")
    return f"{move}, from ${start:,.2f} to ${now:,.2f}. Lowest ${low:,.2f}, highest ${high:,.2f}."


def headlines(s, today=None, most=6):
    """Recent news titles about the company (the news panel's, if checked in the last 30 days), for the "why it moves" line."""
    today = today or date.today()
    at = s.get("headlines_at")
    if isinstance(at, datetime):
        at = at.date()
    if not isinstance(at, date) or (today - at).days > 30:
        return []
    items = s.get("headlines")
    if isinstance(items, (str, bytes)):
        try:
            items = json.loads(items)
        except ValueError:
            items = []
    out = []
    for h in items if isinstance(items, list) else []:
        title = (h.get("title") if isinstance(h, dict) else h) or ""
        title = re.sub(r"\s+", " ", str(title)).strip()
        if title and title not in out:
            out.append(title[:160])
    return out[:most]


# ── the other parts ──

def big_investors(s, positions):
    out = []
    inst = _num(s.get("institutional_ownership"))
    if inst is not None and 0 < inst <= 1.5:
        line = f"Large funds own {min(inst, 1) * 100:.0f}% of the shares"
        bought = sum((positions.get(k) or {}).get("holders") or 0 for k in ("Increased Positions", "New Positions"))
        sold = sum((positions.get(k) or {}).get("holders") or 0 for k in ("Decreased Positions", "Sold Out Positions"))
        if bought or sold:
            line += (", and more of them bought than sold last quarter." if bought > sold else
                     ", and more of them sold than bought last quarter." if sold > bought else ", with as many buying as selling last quarter.")
        else:
            line += "."
        out.append(line)
    return out


def before_you_trade(s, today=None):
    today = today or date.today()
    out = []
    d = s.get("next_earnings_date")
    if isinstance(d, datetime):
        d = d.date()
    if isinstance(d, date) and d >= today:
        out.append(f"Next results on {d.day} {d:%b}: the price often jumps or drops on that day.")
    out.append("Only use money you can leave for a few years, and don't put it all in one stock.")
    out.append("Decide in advance at what price you'd sell if it goes wrong.")
    return out


# ── the short sentences, written by the AI from the same facts ──

def _fact_line(s, boxes, investors, year, news):
    parts = [f"{s['ticker']} ({s.get('company_name') or ''}, {s.get('industry') or s.get('sector') or 'industry unknown'})"]
    parts += [f"{b['label']}: {b['value']} ({b['line']})" for b in boxes]
    if year:
        parts.append(f"Past year: {year}")
    parts += investors
    if news:
        parts.append("Recent headlines: " + " / ".join(f'"{h}"' for h in news))
    return " | ".join(parts)


def write_sentences(query, cards, descriptions, llm):
    """{ticker: {"does", "why_moves", "in_short"}} and an intro, in one AI call. Empty when the AI is unavailable."""
    facts = "\n".join(f"- {c['fact_line']}" + (f" | What it does (from its filing): {descriptions.get(c['ticker'])[:300]}"
                                               if descriptions.get(c["ticker"]) else "") for c in cards)
    prompt = f"""Someone asked our stock finder: "{query}"

These are the stocks it found, with every fact you may use:
{facts}

Write in very plain, simple English, for someone who knows nothing about the stock market. Short sentences, everyday words.
Return JSON only, like this:
{{"intro": "one sentence that answers the question in general",
  "stocks": {{"TICKER": {{"does": "what the company does, in everyday words, at most 10 words, no company name",
                         "why_moves": "one sentence: why its price goes up and down so much",
                         "in_short": "one sentence: what kind of stock it is and who it might suit"}}}}}}

Rules:
- Use only the facts above. Do not write any numbers, prices, percentages or dates at all: the card already shows them.
- "why_moves": say what makes this price rise and fall, in plain words. If there are recent headlines, base it on what they are
  about; otherwise on what usually moves companies like this one (for example news about its products, its results, demand in
  its industry, or the wider economy). Never invent a specific event that isn't in the headlines.
- Do not tell the reader to buy or sell, and do not promise any result. Saying who it might suit is fine.
- No jargon: no P/E, beta, margin, EPS, volatility, valuation, analysts' ratings words like "outperform". At most 30 words for
  "why_moves" and 30 for "in_short"."""
    try:
        raw = llm(prompt)
        m = re.search(r"\{.*\}", raw, re.S)
        data = json.loads(m.group(0)) if m else {}
    except Exception:                                        # noqa: BLE001 - the cards still show without the sentences
        log.warning("Finder sentences failed", exc_info=True)
        data = {}
    stocks = data.get("stocks") if isinstance(data.get("stocks"), dict) else {}
    intro = data.get("intro") if isinstance(data.get("intro"), str) else ""
    return intro.strip(), {str(k).upper(): v for k, v in stocks.items() if isinstance(v, dict)}


def _clean(text, most):
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    return text if len(text) <= most else text[:most].rsplit(" ", 1)[0] + "…"


# ── putting it together ──

def load_facts(tickers, query_db):
    marks = ", ".join(["%s"] * len(tickers))
    rows = query_db(FACTS_SQL.format(marks), list(tickers))
    by = {r["ticker"]: dict(r) for r in rows}
    try:                                                     # recent headlines (the news panel's), for "why it moves"; optional
        for n in query_db(NEWS_SQL.format(marks), list(tickers)):
            if n["ticker"] in by:
                by[n["ticker"]].update(headlines=n["headlines"], headlines_at=n["headlines_at"])
    except Exception:                                        # noqa: BLE001 - the line is then written without them
        log.warning("Finder headlines unavailable", exc_info=True)
    return [by[t] for t in tickers if t in by]


def latest_quarter_profit(ticker):
    """The latest 3 months' profit from Yahoo's quarterly income statement (the Financials window's own figures):
    {"amount", "date"} or None."""
    import statements
    out = statements.get(ticker, "income", "quarterly")
    cols = out.get("columns") or []
    rows = {r["key"]: r["values"] for r in out.get("rows") or []}
    values = rows.get("NetIncomeCommonStockholders") or rows.get("NetIncome")
    for i, c in enumerate(cols):
        if c.get("current"):
            continue
        if values and i < len(values) and values[i] is not None:
            return {"amount": values[i], "date": c.get("date")}
        return None
    return None


def build(query, tickers, query_db, llm, nasdaq=None, today=None, quarter=None):
    """{"intro": str, "cards": [...]} for up to MAX_CARDS of `tickers`, in their order. `quarter(ticker)` gives the latest 3
    months' profit (latest_quarter_profit); without it the Profit box shows the past year."""
    tickers = [str(t).upper() for t in tickers if t][:MAX_CARDS]
    if not tickers:
        return {"intro": "", "cards": []}
    rows = load_facts(tickers, query_db)
    extra, quarters = {}, {}

    def ask(job, *a):
        try:
            return job.result(timeout=10) or {}
        except Exception:                                    # noqa: BLE001 - that part is simply left out
            return {}
    with ThreadPoolExecutor(max_workers=6) as pool:          # all at once: Nasdaq's funds and profile, Yahoo's latest quarter
        jobs = {t: (pool.submit(nasdaq.holders, t) if nasdaq else None, pool.submit(nasdaq.profile, t) if nasdaq else None,
                    pool.submit(quarter, t) if quarter else None) for t in tickers}
        for t, (h, p, q) in jobs.items():
            held, prof = (ask(h) if h else {}), (ask(p) if p else {})
            extra[t] = (held.get("positions") or {}, prof.get("description") or "")
            quarters[t] = ask(q) if q else {}
    cards = []
    for s in rows:
        positions, _ = extra.get(s["ticker"], ({}, ""))
        boxes = [growth_box(s), profit_box(s, quarters.get(s["ticker"])), analysts_box(s), risk_box(s)]
        investors = big_investors(s, positions)
        year = past_year(s, today)
        cards.append({"ticker": s["ticker"], "company_name": s.get("company_name") or s["ticker"],
                      "price": _num(s.get("current_price")), "change_pct": _num(s.get("price_change_pct")),
                      "does": s.get("industry") or s.get("sector") or "", "boxes": boxes, "past_year": year,
                      "why_moves": "", "in_short": "", "big_investors": investors, "before_you_trade": before_you_trade(s, today),
                      "fact_line": _fact_line(s, boxes, investors, year, headlines(s, today))})
    intro, words = write_sentences(query, cards, {t: d for t, (_, d) in extra.items()}, llm) if cards else ("", {})
    for c in cards:
        w = words.get(c["ticker"], {})
        if w.get("does"):
            c["does"] = _clean(w["does"], 80)
        c["why_moves"] = _clean(w.get("why_moves"), 240)
        c["in_short"] = _clean(w.get("in_short"), 240)
        del c["fact_line"]
    return {"intro": _clean(intro, 300), "cards": cards}
