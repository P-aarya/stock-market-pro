import os
from dotenv import load_dotenv
load_dotenv()
import mysql.connector

def get_db_connection():
    config = {
        "host": os.getenv("DB_HOST", "localhost"),
        "user": os.getenv("DB_USER", "root"),
        "password": os.getenv("DB_PASSWORD", ""),
        "database": os.getenv("DB_NAME", "stock_market_pro_db"),
        "port": int(os.getenv("DB_PORT", 3306))
    }
    if os.getenv("DB_SSL", "false").lower() == "true":
        config["ssl_disabled"] = False
    # The web server opens many connections at once (one per request, on separate threads). The connector's C
    # extension is not safe for that: concurrent first connections fail with "2059 Authentication plugin ... is
    # already loaded" and can crash the whole process. The pure-Python connector has no such problem.
    config["use_pure"] = True
    return mysql.connector.connect(**config)

# The prediction model stores Strong Buy / Buy / Hold / Sell / Strong Sell.
# A filter of BUY or SELL should match both strengths of that direction.
SIGNAL_GROUPS = {
    "BUY": ["Buy", "Strong Buy"],
    "SELL": ["Sell", "Strong Sell"],
    "HOLD": ["Hold"],
}

RANGE_FILTERS = {
    "current_price", "market_cap", "pe_ratio", "forward_pe", "peg_ratio", "revenue_growth",
    "earnings_growth", "profit_margin", "operating_margin", "roe", "debt_to_equity",
    "dividend_yield", "beta", "price_change_pct",
    "sentiment",   # AI-scored news sentiment, -1 to 1. Only stocks whose news was scored in the last 3 days can match.
}
TEXT_FILTERS = {"sector", "market_cap_category", "buy_signal", "trend"}
FLAG_FILTERS = {"positive_fcf", "pays_dividend"}


def clean_filters(filters) -> dict:
    """Keep only well-formed filters. The filters usually come from an LLM, so never trust their shape."""
    if not isinstance(filters, dict):
        return {}
    cleaned = {}
    for key, value in filters.items():
        if key in RANGE_FILTERS and isinstance(value, dict):
            bounds = {}
            for bound in ("min", "max"):
                try:
                    if value.get(bound) is not None:
                        bounds[bound] = float(value[bound])
                except (TypeError, ValueError):
                    pass
            if bounds:
                cleaned[key] = bounds
        elif key in TEXT_FILTERS and isinstance(value, str) and value.strip():
            cleaned[key] = value.strip()
        elif key in FLAG_FILTERS and value:
            cleaned[key] = True
    return cleaned


# Yahoo saves debt-to-equity as a percentage (198.6 means total debt is 1.986 times equity; 1.99 means 2% of equity). Everything
# Aymetrix shows or hands to the AI uses the plain ratio, so it is divided by 100 when it leaves the database (and a filter
# on it is multiplied by 100 before it reaches the database).
DE_SCALE = 100


def as_ratio(row):
    """A result row with debt_to_equity as the plain ratio (0.02 = debt is 2% of equity)."""
    if isinstance(row, dict) and isinstance(row.get("debt_to_equity"), (int, float)) and not isinstance(row.get("debt_to_equity"), bool):
        row["debt_to_equity"] = round(row["debt_to_equity"] / DE_SCALE, 4)
    return row


def screen_stocks(filters: dict, limit: int = 30):
    filters = clean_filters(filters)
    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)

    query = """
        SELECT 
            f.ticker,
            l.company_name,
            l.sector,
            l.current_price,
            l.price_change_pct,
            f.market_cap,
            f.market_cap_category,
            f.pe_ratio,
            f.forward_pe,
            f.peg_ratio,
            f.pb_ratio,
            f.revenue_growth,
            f.earnings_growth,
            f.profit_margin,
            f.operating_margin,
            f.gross_margin,
            f.roe,
            f.roa,
            f.debt_to_equity,
            f.current_ratio,
            f.free_cash_flow,
            f.dividend_yield,
            f.beta,
            f.fifty_two_week_high,
            f.fifty_two_week_low,
            f.recommendation_mean,
            f.target_mean_price,
            f.short_ratio,
            COALESCE(p.target_1w, l.current_price) as target_1w,
            COALESCE(p.target_1m, l.current_price) as target_1m,
            COALESCE(p.buy_signal, 'N/A') as buy_signal,
            COALESCE(p.trend, 'NEUTRAL') as trend,
            COALESCE(p.momentum_score, 0) as momentum_score,
            COALESCE(p.confidence_pct, 0) as confidence_pct,
            COALESCE(p.prob_up_1w, 0.5) as prob_up_1w,
            COALESCE(p.risk_level, 'Medium') as risk_level,
            l.last_updated as price_updated,
            p.run_date as prediction_date
        FROM stocks_fundamentals f
        JOIN stocks_live l ON f.ticker = l.ticker
        LEFT JOIN stocks_predictions p ON f.ticker = p.ticker
        WHERE l.current_price IS NOT NULL AND l.last_updated >= DATE_SUB((SELECT MAX(last_updated) FROM stocks_live), INTERVAL 14 DAY)
        AND l.current_price > 0
    """

    params = []

    if "sentiment" in filters:
        query = query.replace("            l.last_updated as price_updated,",
                              "            s.score as news_sentiment,\n            l.last_updated as price_updated,", 1)
        query = query.replace("        LEFT JOIN stocks_predictions p ON f.ticker = p.ticker\n",
                              "        LEFT JOIN stocks_predictions p ON f.ticker = p.ticker\n"
                              "        JOIN stocks_sentiment s ON s.ticker = f.ticker AND s.score IS NOT NULL"
                              " AND s.updated_at >= DATE_SUB(NOW(), INTERVAL 3 DAY)\n", 1)

    # Current price filter
    if "current_price" in filters:
        if "min" in filters["current_price"]:
            query += " AND l.current_price >= %s"
            params.append(filters["current_price"]["min"])
        if "max" in filters["current_price"]:
            query += " AND l.current_price <= %s"
            params.append(filters["current_price"]["max"])

    # Market cap category
    if "market_cap_category" in filters:
        query += " AND f.market_cap_category = %s"
        params.append(filters["market_cap_category"])

    # Sector
    if "sector" in filters:
        query += " AND l.sector LIKE %s"
        params.append(f"%{filters['sector']}%")

    # PE Ratio
    if "pe_ratio" in filters:
        if "min" in filters["pe_ratio"]:
            query += " AND f.pe_ratio >= %s"
            params.append(filters["pe_ratio"]["min"])
        if "max" in filters["pe_ratio"]:
            query += " AND f.pe_ratio <= %s AND f.pe_ratio > 0"
            params.append(filters["pe_ratio"]["max"])

    # Forward PE
    if "forward_pe" in filters:
        if "min" in filters["forward_pe"]:
            query += " AND f.forward_pe >= %s"
            params.append(filters["forward_pe"]["min"])
        if "max" in filters["forward_pe"]:
            query += " AND f.forward_pe <= %s AND f.forward_pe > 0"
            params.append(filters["forward_pe"]["max"])

    # PEG Ratio
    if "peg_ratio" in filters:
        if "min" in filters["peg_ratio"]:
            query += " AND f.peg_ratio >= %s"
            params.append(filters["peg_ratio"]["min"])
        if "max" in filters["peg_ratio"]:
            query += " AND f.peg_ratio <= %s AND f.peg_ratio > 0"
            params.append(filters["peg_ratio"]["max"])

    # Revenue Growth
    if "revenue_growth" in filters:
        if "min" in filters["revenue_growth"]:
            query += " AND f.revenue_growth >= %s"
            params.append(filters["revenue_growth"]["min"])
        if "max" in filters["revenue_growth"]:
            query += " AND f.revenue_growth <= %s"
            params.append(filters["revenue_growth"]["max"])

    # Earnings Growth
    if "earnings_growth" in filters:
        if "min" in filters["earnings_growth"]:
            query += " AND f.earnings_growth >= %s"
            params.append(filters["earnings_growth"]["min"])
        if "max" in filters["earnings_growth"]:
            query += " AND f.earnings_growth <= %s"
            params.append(filters["earnings_growth"]["max"])

    # Profit Margin
    if "profit_margin" in filters:
        if "min" in filters["profit_margin"]:
            query += " AND f.profit_margin >= %s"
            params.append(filters["profit_margin"]["min"])
        if "max" in filters["profit_margin"]:
            query += " AND f.profit_margin <= %s"
            params.append(filters["profit_margin"]["max"])

    # Operating Margin
    if "operating_margin" in filters:
        if "min" in filters["operating_margin"]:
            query += " AND f.operating_margin >= %s"
            params.append(filters["operating_margin"]["min"])
        if "max" in filters["operating_margin"]:
            query += " AND f.operating_margin <= %s"
            params.append(filters["operating_margin"]["max"])

    # ROE
    if "roe" in filters:
        if "min" in filters["roe"]:
            query += " AND f.roe >= %s"
            params.append(filters["roe"]["min"])
        if "max" in filters["roe"]:
            query += " AND f.roe <= %s"
            params.append(filters["roe"]["max"])

    # Debt to Equity
    if "debt_to_equity" in filters:
        if "min" in filters["debt_to_equity"]:
            query += " AND f.debt_to_equity >= %s"
            params.append(float(filters["debt_to_equity"]["min"]) * DE_SCALE)
        if "max" in filters["debt_to_equity"]:
            query += " AND f.debt_to_equity <= %s"
            params.append(float(filters["debt_to_equity"]["max"]) * DE_SCALE)

    # Dividend Yield
    if "dividend_yield" in filters:
        if "min" in filters["dividend_yield"]:
            query += " AND f.dividend_yield >= %s"
            params.append(filters["dividend_yield"]["min"])
        if "max" in filters["dividend_yield"]:
            query += " AND f.dividend_yield <= %s"
            params.append(filters["dividend_yield"]["max"])

    # Beta
    if "beta" in filters:
        if "min" in filters["beta"]:
            query += " AND f.beta >= %s"
            params.append(filters["beta"]["min"])
        if "max" in filters["beta"]:
            query += " AND f.beta <= %s"
            params.append(filters["beta"]["max"])

    # Market cap USD range
    if "market_cap" in filters:
        if "min" in filters["market_cap"]:
            query += " AND f.market_cap >= %s"
            params.append(filters["market_cap"]["min"])
        if "max" in filters["market_cap"]:
            query += " AND f.market_cap <= %s"
            params.append(filters["market_cap"]["max"])

    # Price change today (trending up/down)
    if "price_change_pct" in filters:
        if "min" in filters["price_change_pct"]:
            query += " AND l.price_change_pct >= %s"
            params.append(filters["price_change_pct"]["min"])
        if "max" in filters["price_change_pct"]:
            query += " AND l.price_change_pct <= %s"
            params.append(filters["price_change_pct"]["max"])

    # Buy signal
    if "buy_signal" in filters:
        signals = SIGNAL_GROUPS.get(str(filters["buy_signal"]).strip().upper(), [filters["buy_signal"]])
        query += " AND p.buy_signal IN (" + ",".join(["%s"] * len(signals)) + ")"
        params.extend(signals)

    # Trend
    if "trend" in filters:
        query += " AND p.trend = %s"
        params.append(filters["trend"])

    # News sentiment (AI-scored headlines, -1 to 1)
    if "sentiment" in filters:
        if "min" in filters["sentiment"]:
            query += " AND s.score >= %s"
            params.append(filters["sentiment"]["min"])
        if "max" in filters["sentiment"]:
            query += " AND s.score <= %s"
            params.append(filters["sentiment"]["max"])

    # Free cash flow positive
    if filters.get("positive_fcf"):
        query += " AND f.free_cash_flow > 0"

    # Pays dividends (a dividend_yield minimum of 0 also means "must pay one")
    dy_min = (filters.get("dividend_yield") or {}).get("min")
    if filters.get("pays_dividend") or (dy_min is not None and dy_min <= 0):
        query += " AND f.dividend_yield > 0"

    # Order: prioritise stocks with prediction data, then by momentum, then price change
    # When asked for BUY or SELL, put the strongest conviction first
    # (Strong Buy before Buy, Strong Sell before Sell), then rank by momentum.
    signal_rank = ""
    direction = str(filters.get("buy_signal", "")).strip().upper()
    if direction in ("BUY", "SELL"):
        strong = "Strong Buy" if direction == "BUY" else "Strong Sell"
        signal_rank = f"CASE WHEN p.buy_signal = '{strong}' THEN 0 ELSE 1 END,"

    query += f"""
        ORDER BY 
            {signal_rank}
            CASE WHEN p.momentum_score IS NOT NULL THEN 0 ELSE 1 END,
            COALESCE(p.momentum_score, 0) DESC,
            l.price_change_pct DESC
    """

    query += " LIMIT %s"
    params.append(int(limit))

    try:
        cursor.execute(query, params)
        results = cursor.fetchall()
    except Exception as e:
        if "sentiment" in filters and "stocks_sentiment" in str(e):
            results = []  # sentiment has never been scored, so nothing can match
        else:
            raise
    # No silent "broadening": if few stocks match, the caller gets exactly those and can say so.

    conn.close()
    return [as_ratio(r) for r in results]


def get_trending_stocks(direction: str = "up", limit: int = 20):
    """Get stocks trending up or down today."""
    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    order = "DESC" if direction == "up" else "ASC"
    cursor.execute(f"""
        SELECT l.ticker, l.company_name, l.sector, l.current_price, l.price_change_pct,
               f.market_cap_category, f.pe_ratio, f.profit_margin, f.beta,
               COALESCE(p.buy_signal,'N/A') as buy_signal,
               COALESCE(p.trend,'NEUTRAL') as trend,
               COALESCE(p.momentum_score,0) as momentum_score,
               COALESCE(p.confidence_pct,0) as confidence_pct,
               COALESCE(p.target_1w, l.current_price) as target_1w,
               COALESCE(p.risk_level,'Medium') as risk_level
        FROM stocks_live l
        JOIN stocks_fundamentals f ON l.ticker = f.ticker
        LEFT JOIN stocks_predictions p ON l.ticker = p.ticker
        WHERE l.price_change_pct IS NOT NULL AND l.current_price > 0
        ORDER BY l.price_change_pct {order}
        LIMIT %s
    """, (limit,))
    results = cursor.fetchall()
    conn.close()
    return results


def find_similar_stocks(ticker: str, limit: int = 10):
    """Find stocks similar to a given ticker."""
    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)

    # Get reference stock data
    cursor.execute("""
        SELECT l.sector, f.market_cap_category, f.pe_ratio, f.profit_margin, l.current_price
        FROM stocks_live l
        JOIN stocks_fundamentals f ON l.ticker = f.ticker
        WHERE l.ticker = %s
    """, (ticker.upper(),))
    ref = cursor.fetchone()

    if not ref:
        conn.close()
        return []

    cursor.execute("""
        SELECT l.ticker, l.company_name, l.sector, l.current_price, l.price_change_pct,
               f.market_cap_category, f.pe_ratio, f.profit_margin, f.beta, f.dividend_yield,
               COALESCE(p.buy_signal,'N/A') as buy_signal,
               COALESCE(p.trend,'NEUTRAL') as trend,
               COALESCE(p.momentum_score,0) as momentum_score,
               COALESCE(p.confidence_pct,0) as confidence_pct,
               COALESCE(p.target_1w, l.current_price) as target_1w,
               COALESCE(p.risk_level,'Medium') as risk_level,
               f.revenue_growth, f.earnings_growth, f.debt_to_equity,
               f.roe, f.free_cash_flow
        FROM stocks_live l
        JOIN stocks_fundamentals f ON l.ticker = f.ticker
        LEFT JOIN stocks_predictions p ON l.ticker = p.ticker
        WHERE l.sector = %s
        AND l.ticker != %s
        AND l.current_price > 0
        ORDER BY COALESCE(p.momentum_score,0) DESC, l.price_change_pct DESC
        LIMIT %s
    """, (ref['sector'], ticker.upper(), limit))

    results = cursor.fetchall()
    conn.close()
    return [as_ratio(r) for r in results]


def get_stock_snapshot(ticker: str):
    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    cursor.execute("""
        SELECT f.*, l.company_name, l.sector, l.current_price, l.price_change_pct,
               COALESCE(p.target_1w, l.current_price) as target_1w,
               COALESCE(p.target_1m, l.current_price) as target_1m,
               COALESCE(p.buy_signal,'N/A') as buy_signal,
               COALESCE(p.trend,'NEUTRAL') as trend,
               COALESCE(p.momentum_score,0) as momentum_score,
               COALESCE(p.confidence_pct,0) as confidence_pct,
               COALESCE(p.prob_up_1w,0.5) as prob_up_1w,
               COALESCE(p.risk_level,'Medium') as risk_level,
               p.key_factors,
               l.last_updated as price_updated,
               p.run_date as prediction_date
        FROM stocks_fundamentals f
        JOIN stocks_live l ON f.ticker = l.ticker
        LEFT JOIN stocks_predictions p ON f.ticker = p.ticker
        WHERE f.ticker = %s
    """, (ticker,))
    result = cursor.fetchone()
    conn.close()
    return as_ratio(result) if result else result


def get_top_movers(limit: int = 10):
    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    cursor.execute("""
        SELECT ticker, company_name, sector, current_price, price_change_pct
        FROM stocks_live WHERE price_change_pct IS NOT NULL
        ORDER BY price_change_pct DESC LIMIT %s
    """, (limit,))
    gainers = cursor.fetchall()
    cursor.execute("""
        SELECT ticker, company_name, sector, current_price, price_change_pct
        FROM stocks_live WHERE price_change_pct IS NOT NULL
        ORDER BY price_change_pct ASC LIMIT %s
    """, (limit,))
    losers = cursor.fetchall()
    conn.close()
    return {"gainers": gainers, "losers": losers}


def get_sector_summary():
    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    cursor.execute("""
        SELECT sector, COUNT(*) as stock_count,
               ROUND(AVG(price_change_pct),2) as avg_change,
               ROUND(AVG(f.pe_ratio),2) as avg_pe,
               ROUND(AVG(f.profit_margin),2) as avg_margin
        FROM stocks_live l
        JOIN stocks_fundamentals f ON l.ticker = f.ticker
        WHERE l.price_change_pct IS NOT NULL
        GROUP BY sector ORDER BY avg_change DESC
    """)
    results = cursor.fetchall()
    conn.close()
    return results
