"""
The AI Stock Finder's short answer cards: one card per stock, simple enough for someone new to the market and quick to
read for someone who isn't.

    In short      one or two plain sentences: what kind of stock it is and who it suits          (written by the AI)
    Does          what the company does, in a few words                                          (written by the AI)
    4 boxes       Growth, Profit, Price, Risk: the number, and one plain line saying what it means
    Big investors large funds' share and whether more of them bought or sold last quarter (Nasdaq); analysts' view
    Before you trade   the next results date, and two plain tips
    Our model     the buy/hold/sell signal and the 1-month forecast

Every number, and every line about a number, is worked out here from our own data. The AI only writes the two short
sentences, from those same facts, and is told never to add a number of its own. Anything we don't have is left out.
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
           f.revenue_growth, f.profit_margin, f.pe_ratio, f.beta,
           p.buy_signal, p.target_1m, p.risk_level,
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

TIPS = {
    "growth": "How much more the company sold than a year before. Fast growth often means a higher share price later, but it can slow down.",
    "profit": "How much of every $1 of sales the company keeps as profit after all its costs.",
    "price": "P/E is what you pay for each $1 of the company's yearly profit. A P/E of 25 means you pay $25. Higher means buyers expect more growth.",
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

def growth_box(s):
    g = _num(s.get("revenue_growth"))
    if g is None:
        return {"key": "growth", "label": "Growth", "value": "Not available", "line": "Sales growth isn't available for this company.", "tip": TIPS["growth"]}
    pct = g * 100
    line = ("Sales are growing very fast." if pct >= 25 else "Sales are growing fast." if pct >= 10 else
            "Sales are growing steadily." if pct >= 3 else "Sales are growing slowly." if pct >= 0 else "Sales are shrinking.")
    return {"key": "growth", "label": "Growth", "value": f"{pct:+.0f}% sales", "line": line, "tip": TIPS["growth"]}


def profit_box(s):
    m = _num(s.get("profit_margin"))
    if m is None:
        return {"key": "profit", "label": "Profit", "value": "Not available", "line": "Profit figures aren't available for this company.", "tip": TIPS["profit"]}
    pct = m * 100
    if pct < 0:
        return {"key": "profit", "label": "Profit", "value": "Losing money", "line": "It spends more than it earns right now.", "tip": TIPS["profit"]}
    line = ("Keeps a big share of what it sells. Excellent." if pct >= 20 else "A healthy profit." if pct >= 10 else
            "A thin profit." if pct >= 3 else "Only just profitable.")
    return {"key": "profit", "label": "Profit", "value": f"{pct:.0f}¢ per $1", "line": line, "tip": TIPS["profit"]}


def price_box(s):
    pe = _num(s.get("pe_ratio"))
    if pe is None or pe <= 0:
        margin = _num(s.get("profit_margin"))
        if (pe is not None and pe <= 0) or (margin is not None and margin < 0):      # losing money: a P/E means nothing
            return {"key": "price", "label": "Price", "value": "No P/E", "line": "It isn't making a profit, so there's no P/E to compare.", "tip": TIPS["price"]}
        return {"key": "price", "label": "Price", "value": "Not available", "line": "We don't have its P/E right now.", "tip": TIPS["price"]}
    line = ("Cheap compared with its profit." if pe < 15 else "About average for its profit." if pe < 25 else
            "Pricier than most. Buyers expect growth." if pe < 40 else "Expensive. Buyers expect very fast growth.")
    return {"key": "price", "label": "Price", "value": f"P/E {pe:.0f}", "line": line, "tip": TIPS["price"]}


def risk_box(s):
    beta = _num(s.get("beta"))
    level = str(s.get("risk_level") or "").strip().title()
    if level not in ("Low", "Medium", "High"):
        level = None if beta is None else "High" if beta > 1.3 else "Low" if beta < 0.8 else "Medium"
    if level is None:
        return {"key": "risk", "label": "Risk", "value": "Not available", "line": "We can't tell how much it swings yet.", "tip": TIPS["risk"]}
    line = ("" if beta is None else "Moves more than the market." if beta > 1.3 else "Moves less than the market." if beta < 0.8
            else "Moves about as much as the market.")
    return {"key": "risk", "label": "Risk", "value": level, "line": line or f"{level} risk.", "tip": TIPS["risk"]}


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
    rating = RATINGS.get(str(s.get("analyst_rating") or "").strip().lower())
    target, up = _num(s.get("target_price")), _num(s.get("upside_pct"))
    if rating:
        line = f"Wall Street analysts: {rating} on average"
        if target and up is not None:
            line += f", target ${target:,.0f} (about {abs(up):.0f}% {'above' if up >= 0 else 'below'} today)"
        out.append(line + ".")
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


def model_line(s):
    sig = str(s.get("buy_signal") or "").strip().upper()
    price, t1m = _num(s.get("current_price")), _num(s.get("target_1m"))
    if sig in ("", "N/A") or not price:
        return {"signal": None, "text": "No forecast yet."}
    text = f"1-month forecast {((t1m - price) / price * 100):+.0f}%" if t1m else ""
    return {"signal": sig.replace("_", " "), "text": text}


# ── the two short sentences, written by the AI from the same facts ──

def _fact_line(s, boxes, investors):
    parts = [f"{s['ticker']} ({s.get('company_name') or ''}, {s.get('industry') or s.get('sector') or 'industry unknown'})"]
    parts += [f"{b['label']}: {b['value']} ({b['line']})" for b in boxes]
    parts += investors
    m = model_line(s)
    if m["signal"]:
        parts.append(f"Our model: {m['signal']}{', ' + m['text'] if m['text'] else ''}")
    return " | ".join(parts)


def write_sentences(query, cards, descriptions, llm):
    """{ticker: {"does": ..., "in_short": ...}} and an intro, in one AI call. Empty when the AI is unavailable."""
    facts = "\n".join(f"- {c['fact_line']}" + (f" | What it does (from its filing): {descriptions.get(c['ticker'])[:300]}"
                                               if descriptions.get(c["ticker"]) else "") for c in cards)
    prompt = f"""Someone asked our stock finder: "{query}"

These are the stocks it found, with every fact you may use:
{facts}

Write in very plain English, for someone who may know nothing about the stock market, and keep it short.
Return JSON only, like this:
{{"intro": "one sentence that answers the question in general",
  "stocks": {{"TICKER": {{"does": "what the company does, at most 8 words, no company name", "in_short": "one or two short sentences: what kind of stock it is and who it might suit"}}}}}}

Rules:
- Use only the facts above. Never write a number, date or price that isn't in them, and never invent a fact.
- Do not tell the reader to buy or sell, and do not promise any result. Saying who it might suit is fine.
- No jargon: no P/E, beta, margin, EPS. At most 35 words for each "in_short"."""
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
    rows = query_db(FACTS_SQL.format(", ".join(["%s"] * len(tickers))), list(tickers))
    by = {r["ticker"]: r for r in rows}
    return [by[t] for t in tickers if t in by]


def build(query, tickers, query_db, llm, nasdaq=None, today=None):
    """{"intro": str, "cards": [...]} for up to MAX_CARDS of `tickers`, in their order."""
    tickers = [str(t).upper() for t in tickers if t][:MAX_CARDS]
    if not tickers:
        return {"intro": "", "cards": []}
    rows = load_facts(tickers, query_db)
    extra = {}
    if nasdaq:                                               # big funds' buying and selling, and what the company does
        with ThreadPoolExecutor(max_workers=4) as pool:
            jobs = {t: (pool.submit(nasdaq.holders, t), pool.submit(nasdaq.profile, t)) for t in tickers}
            for t, (h, p) in jobs.items():
                try:
                    held = h.result(timeout=8) or {}
                except Exception:                            # noqa: BLE001 - that line is simply shorter
                    held = {}
                try:
                    prof = p.result(timeout=8) or {}
                except Exception:                            # noqa: BLE001
                    prof = {}
                extra[t] = (held.get("positions") or {}, prof.get("description") or "")
    cards = []
    for s in rows:
        positions, _ = extra.get(s["ticker"], ({}, ""))
        boxes = [growth_box(s), profit_box(s), price_box(s), risk_box(s)]
        investors = big_investors(s, positions)
        cards.append({"ticker": s["ticker"], "company_name": s.get("company_name") or s["ticker"],
                      "price": _num(s.get("current_price")), "change_pct": _num(s.get("price_change_pct")),
                      "does": s.get("industry") or s.get("sector") or "", "in_short": "", "boxes": boxes,
                      "big_investors": investors, "before_you_trade": before_you_trade(s, today), "model": model_line(s),
                      "fact_line": _fact_line(s, boxes, investors)})
    intro, words = write_sentences(query, cards, {t: d for t, (_, d) in extra.items()}, llm) if cards else ("", {})
    for c in cards:
        w = words.get(c["ticker"], {})
        if w.get("does"):
            c["does"] = _clean(w["does"], 70)
        c["in_short"] = _clean(w.get("in_short"), 260)
        del c["fact_line"]
    return {"intro": _clean(intro, 300), "cards": cards}
