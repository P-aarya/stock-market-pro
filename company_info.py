"""
Three parts of the stock popup, all from the SEC's free EDGAR site (Yahoo refuses these requests from cloud servers):

  * Insider deals: every share transaction by the company's own people (executives, directors, owners of more than
    10%): buys, sells, share awards, option exercises, gifts and others, read from their Form 4 filings (insiders must
    file within 2 business days of a trade).
  * Earnings per share: the company's reported EPS for each quarter, from its 10-Q and 10-K filings (XBRL data).
  * Filings: annual reports, shareholder meeting notices and company announcements.

The SEC asks every program that reads EDGAR to say who it is in the User-Agent header and to make no more than 10
requests a second (https://www.sec.gov/os/accessing-edgar-data). Everything here is cached, so a popup normally makes
no SEC request at all. Set SEC_USER_AGENT in the environment to change how the app introduces itself.
"""
import datetime as dt
import logging
import math
import os
import re
import threading
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor

import requests

log = logging.getLogger("company_info")

INSIDER_TTL = 3600            # insider deals: kept for an hour per stock
FILINGS_TTL = 6 * 3600        # a company's filing list: kept for 6 hours
MAP_TTL = 24 * 3600           # the SEC's ticker → company number list: kept for a day
INSIDER_DAYS = 365            # insider deals from the last 12 months (the page can narrow it to 3 or 6)
FORM4_MAX = 60                # at most this many of a company's latest Form 4 filings are read per stock
FORM4_WORKERS = 4
EPS_TTL = 12 * 3600           # a company's EPS history: kept for 12 hours (it changes four times a year)
SEC_GAP = 0.125               # at least this many seconds between two SEC requests from this server (8 a second; the SEC allows 10)
ANNUAL_COUNT, MEETING_COUNT = 5, 5
ANNOUNCE_DAYS, ANNOUNCE_COUNT = 365, 15
TIMEOUT = 20

_lock = threading.Lock()
_insiders = {}                # ticker -> (time, result)
_filings = {}                 # cik -> (time, submissions json)
_map = {"at": 0.0, "data": {}}
_form4 = {}                   # accession number -> the transactions in that Form 4 (a filing never changes)
_eps = {}                     # cik -> (time, result)
_sec_pace = {"next": 0.0}


def _cache_get(cache, key, ttl, now):
    with _lock:
        hit = cache.get(key)
        if hit and now - hit[0] < ttl:
            return hit[1]
    return None


def _cache_put(cache, key, value, now, most=500):
    with _lock:
        if len(cache) > most:
            cache.clear()
        cache[key] = (now, value)


# ══ Insider deals ══

def _num(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(f) or math.isinf(f) else f


def _nice_name(name):
    """The SEC gives 'COOK TIMOTHY D'; show 'Cook Timothy D'."""
    name = " ".join(str(name or "").split())
    if name.isupper():
        name = " ".join(w.capitalize() if len(w) > 1 else w for w in name.split())
    return name


# The Form 4 transaction codes (SEC): what kind of transaction each is, and the label the page shows.
CODE_KINDS = {
    "P": ("buy", "Bought"), "S": ("sell", "Sold"),
    "A": ("award", "Award / grant"),
    "M": ("option", "Option exercise"), "X": ("option", "Option exercise"), "O": ("option", "Option exercise"),
    "C": ("option", "Conversion"),
    "G": ("gift", "Gift"),
    "F": ("other", "Shares kept for tax"), "D": ("other", "Returned to the company"), "I": ("other", "Plan trade"),
    "J": ("other", "Other"), "K": ("other", "Swap"), "L": ("other", "Small purchase"), "W": ("other", "Inheritance"),
    "Z": ("other", "Trust deposit or withdrawal"), "U": ("other", "Tender of shares"), "E": ("other", "Expired"),
    "H": ("other", "Expired"), "V": ("other", "Reported early"),
}


def _local(tag):
    return tag.rsplit("}", 1)[-1]


def _find(el, *path):
    """The element at this path below `el`, ignoring any XML namespace, or None."""
    for name in path:
        if el is None:
            return None
        el = next((c for c in el if _local(c.tag) == name), None)
    return el


def _text_at(el, *path):
    """Text at the path; for SEC 'value' wrappers, the text of the <value> child."""
    el = _find(el, *path)
    if el is None:
        return ""
    inner = _find(el, "value")
    return " ".join(((inner if inner is not None else el).text or "").split())


def _yes(v):
    return str(v or "").strip().lower() in ("1", "true")


def _role(rel):
    """'Chief Executive Officer', 'Director', '10% owner', or several of them."""
    if rel is None:
        return "Insider"
    parts = []
    if _yes(_text_at(rel, "isOfficer")):
        parts.append(_text_at(rel, "officerTitle") or "Officer")
    if _yes(_text_at(rel, "isDirector")):
        parts.append("Director")
    if _yes(_text_at(rel, "isTenPercentOwner")):
        parts.append("10% owner")
    if _yes(_text_at(rel, "isOther")):
        parts.append(_text_at(rel, "otherText") or "Other")
    return ", ".join(parts) or "Insider"


def parse_form4(xml_bytes):
    """One Form 4 (the SEC's XML) -> its share transactions: [{date, name, role, type, label, shares, price, value}].
    Only the 'non-derivative' table is read: actual shares bought, sold, received or given. Options and rights held are
    left out, so an option exercise appears once (as the shares it produced), not twice."""
    root = ET.fromstring(xml_bytes)
    owners = [o for o in root if _local(o.tag) == "reportingOwner"]
    names = [_nice_name(_text_at(o, "reportingOwnerId", "rptOwnerName")) for o in owners]
    names = [n for n in names if n]
    name = names[0] + (f" and {len(names) - 1} other{'s' if len(names) > 2 else ''}" if len(names) > 1 else "") if names else "Insider"
    role = _role(_find(owners[0], "reportingOwnerRelationship")) if owners else "Insider"
    table = _find(root, "nonDerivativeTable")
    out = []
    for tx in (table if table is not None else []):
        if _local(tx.tag) != "nonDerivativeTransaction":
            continue
        date = _text_at(tx, "transactionDate")[:10]
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
            continue
        code = _text_at(tx, "transactionCoding", "transactionCode").upper()[:1]
        shares = _num(_text_at(tx, "transactionAmounts", "transactionShares"))
        if not shares or shares <= 0:
            continue
        kind, label = CODE_KINDS.get(code, ("other", "Other"))
        price = _num(_text_at(tx, "transactionAmounts", "transactionPricePerShare"))
        price = price if price and price > 0 else None        # awards and gifts have no price (or a footnote instead)
        out.append({"date": date, "name": name, "role": role, "type": kind, "label": label, "code": code,
                    "shares": int(round(shares)), "price": round(price, 4) if price else None,
                    "value": round(price * shares, 2) if price else None})
    return out


def _form4_document(cik, accession, primary):
    """The Form 4's raw XML address. EDGAR lists it as 'xslF345X05/name.xml' (a formatted page); the XML itself is
    'name.xml' in the same filing folder."""
    doc = primary.split("/", 1)[1] if primary.lower().startswith("xsl") and "/" in primary else primary
    return _doc_url(cik, accession, doc) if doc.lower().endswith(".xml") else None


def recent_form4s(sub, days=INSIDER_DAYS, now=None):
    """[(accession, primary document, filing date)] for the Form 4s filed in the last `days` days, newest first."""
    today = (dt.datetime.now(dt.timezone.utc) if now is None else now).date()
    rec = ((sub or {}).get("filings") or {}).get("recent") or {}
    out = []
    for i, form in enumerate(rec.get("form") or []):
        if form != "4":                                            # amendments (4/A) repeat earlier filings: left out
            continue
        try:
            acc, doc, filed = rec["accessionNumber"][i], rec["primaryDocument"][i], rec["filingDate"][i]
            age = (today - dt.date.fromisoformat(filed)).days
        except (KeyError, IndexError, ValueError, TypeError):
            continue
        if acc and doc and 0 <= age <= days + 3:
            out.append((acc, doc, filed))
    out.sort(key=lambda x: x[2], reverse=True)
    return out


def _read_form4(cik, acc, doc):
    with _lock:
        if acc in _form4:
            return _form4[acc]
    url = _form4_document(cik, acc, doc)
    if not url:
        return []
    r = _sec_get(url)
    r.raise_for_status()
    deals = parse_form4(r.content)
    with _lock:
        if len(_form4) > 20000:
            _form4.clear()
        _form4[acc] = deals
    return deals


def insider_deals(ticker, now=None):
    """{"ticker", "deals": [...], "days": 365, maybe "note" or "error"} for the stock popup, from the SEC. Kept for an hour."""
    key = str(ticker or "").upper().strip()[:20]
    stamp = time.time() if now is None else now
    hit = _cache_get(_insiders, key, INSIDER_TTL, stamp)
    if hit is not None:
        return hit
    base = {"ticker": key, "deals": [], "days": INSIDER_DAYS}
    try:
        found = _lookup(key, stamp)
        if not found:
            result = {**base, "note": "No insider filings for this stock: only companies that report to the US SEC have them."}
            _cache_put(_insiders, key, result, stamp)
            return result
        cik = found[0]
        filings = recent_form4s(_submissions(cik, stamp, ttl=INSIDER_TTL))
    except Exception as e:                                         # noqa: BLE001
        log.warning("Insider filings for %s failed: %s", key, e)
        return {**base, "error": "Insider deals couldn't be loaded from the SEC just now. Please try again in a few minutes."}
    shown, failed, deals = filings[:FORM4_MAX], 0, []
    if shown:
        with ThreadPoolExecutor(max_workers=FORM4_WORKERS) as pool:
            jobs = [pool.submit(_read_form4, cik, acc, doc) for acc, doc, _filed in shown]
            for job in jobs:
                try:
                    deals.extend(job.result())
                except Exception as e:                             # noqa: BLE001 - one unreadable filing doesn't stop the rest
                    failed += 1
                    log.warning("A Form 4 for %s couldn't be read: %s", key, e)
    if shown and failed == len(shown):
        return {**base, "error": "Insider deals couldn't be loaded from the SEC just now. Please try again in a few minutes."}
    today = dt.datetime.fromtimestamp(stamp, dt.timezone.utc).date()
    cutoff, latest = (today - dt.timedelta(days=INSIDER_DAYS)).isoformat(), (today + dt.timedelta(days=2)).isoformat()
    deals = [d for d in deals if cutoff <= d["date"] <= latest]
    deals.sort(key=lambda d: d["date"], reverse=True)
    result = {**base, "deals": deals}
    notes = []
    if len(filings) > FORM4_MAX:
        notes.append(f"Showing the latest {FORM4_MAX} of {len(filings)} insider filings from the last 12 months.")
    if failed:
        notes.append(f"{failed} filing{'s' if failed > 1 else ''} couldn't be read just now.")
    if notes:
        result["note"] = " ".join(notes)
    if not failed:
        _cache_put(_insiders, key, result, stamp)
    return result


# ══ Earnings per share (the company's own reported figures) ══

EPS_TAGS = ("EarningsPerShareDiluted", "EarningsPerShareBasic")


def _day(v):
    try:
        return dt.date.fromisoformat(str(v)[:10])
    except (TypeError, ValueError):
        return None


def parse_eps(facts):
    """The SEC's EPS facts (one company, US dollars) -> quarters, newest first:
    [{"start", "end", "eps", "derived", "yoy_pct"}].

    A quarter is a fact covering about 3 months. Companies report the same quarter again in later filings, so the most
    recently filed figure is used. Most companies don't report their fourth quarter on its own (it is inside the
    yearly figure), so when the year and its first three quarters are known, the fourth is worked out as the year minus
    those three ("derived": True; it can differ from the company's own announcement by a cent)."""
    quarters, years = {}, {}
    for f in facts or []:
        start, end, val = _day(f.get("start")), _day(f.get("end")), _num(f.get("val"))
        if not start or not end or val is None:
            continue
        days, filed = (end - start).days, str(f.get("filed") or "")
        target = quarters if 80 <= days <= 100 else years if 350 <= days <= 380 else None
        if target is None:
            continue                                               # half-years and nine-month totals
        if end not in target or filed > target[end][0]:
            target[end] = (filed, val, start)
    out = {end: {"start": start, "end": end, "eps": round(val, 2), "derived": False} for end, (_f, val, start) in quarters.items()}
    for end, (_f, total, start) in years.items():
        if any(abs((e - end).days) <= 7 for e in out):             # the fourth quarter was reported on its own
            continue
        inside = sorted((q for q in out.values() if not q["derived"] and q["start"] >= start - dt.timedelta(days=7)
                         and q["end"] < end - dt.timedelta(days=45)), key=lambda q: q["end"])
        if len(inside) != 3:
            continue
        out[end] = {"start": inside[-1]["end"] + dt.timedelta(days=1), "end": end,
                    "eps": round(total - sum(q["eps"] for q in inside), 2), "derived": True}
    rows = sorted(out.values(), key=lambda q: q["end"], reverse=True)
    for q in rows:
        before = next((p for p in rows if 345 <= (q["end"] - p["end"]).days <= 385), None)
        q["yoy_pct"] = (round((q["eps"] - before["eps"]) / abs(before["eps"]) * 100, 1)
                        if before and before["eps"] not in (0, None) else None)
    return [{**q, "start": q["start"].isoformat(), "end": q["end"].isoformat()} for q in rows]


def eps_history(ticker, now=None, count=8):
    """{"ticker", "found", "quarters": [...newest first, at most `count`], maybe "error"}. Kept for 12 hours per company.
    found is False for stocks the SEC doesn't have (or that don't report EPS in US dollars)."""
    key = str(ticker or "").upper().strip()[:20]
    stamp = time.time() if now is None else now
    try:
        found = _lookup(key, stamp)
        if not found:
            return {"ticker": key, "found": False, "quarters": []}
        cik = found[0]
        hit = _cache_get(_eps, cik, EPS_TTL, stamp)
        if hit is None:
            facts = None
            for tag in EPS_TAGS:
                r = _sec_get(f"https://data.sec.gov/api/xbrl/companyconcept/CIK{cik:010d}/us-gaap/{tag}.json")
                if r.status_code == 404:
                    continue
                r.raise_for_status()
                facts = ((r.json() or {}).get("units") or {}).get("USD/shares")
                if facts:
                    break
            hit = parse_eps(facts) if facts else None
            _cache_put(_eps, cik, hit, stamp, most=1000)
    except Exception as e:                                         # noqa: BLE001
        log.warning("EPS history for %s failed: %s", key, e)
        return {"ticker": key, "found": None, "quarters": [], "error": "Earnings per share couldn't be loaded from the SEC just now."}
    if hit is None:
        return {"ticker": key, "found": False, "quarters": []}
    return {"ticker": key, "found": True, "quarters": hit[:count]}


# ══ SEC filings ══

def sec_user_agent():
    custom = os.getenv("SEC_USER_AGENT", "").strip()
    if custom:
        return custom
    contact = os.getenv("SUPPORT_EMAIL", "").strip() or "ayeim.noreply@gmail.com"
    return f"Aymetrix {contact}"


def _sec_get(url, stream=False):
    with _lock:                                                    # keep every caller together under the SEC's limit
        wait = _sec_pace["next"] - time.monotonic()
        _sec_pace["next"] = max(_sec_pace["next"], time.monotonic()) + SEC_GAP
    if wait > 0:
        time.sleep(wait)
    return requests.get(url, headers={"User-Agent": sec_user_agent(), "Accept-Encoding": "gzip, deflate"},
                        timeout=TIMEOUT, stream=stream)


def _ticker_map(now):
    """{"AAPL": (320193, "Apple Inc."), ...} from the SEC's own list."""
    with _lock:
        if _map["data"] and now - _map["at"] < MAP_TTL:
            return _map["data"]
    r = _sec_get("https://www.sec.gov/files/company_tickers.json")
    r.raise_for_status()
    data = {}
    for row in (r.json() or {}).values():
        t = str(row.get("ticker") or "").upper()
        if t and t not in data:
            data[t] = (int(row["cik_str"]), str(row.get("title") or ""))
    with _lock:
        _map.update(at=now, data=data)
    return data


def _lookup(ticker, now):
    data = _ticker_map(now)
    t = ticker.upper()
    return data.get(t) or data.get(t.replace(".", "-")) or data.get(t.replace("-", "."))


def _submissions(cik, now, ttl=FILINGS_TTL):
    hit = _cache_get(_filings, cik, ttl, now)
    if hit is not None:
        return hit
    r = _sec_get(f"https://data.sec.gov/submissions/CIK{cik:010d}.json")
    r.raise_for_status()
    data = slim_submissions(r.json())
    _cache_put(_filings, cik, data, now, most=300)
    return data


ITEM_LABELS = {
    "1.01": "Major new agreement or contract",
    "1.02": "Major agreement ended",
    "1.03": "Bankruptcy or receivership",
    "1.04": "Mine safety notice",
    "1.05": "Cybersecurity incident",
    "2.01": "Acquisition or sale completed",
    "2.02": "Results announced",
    "2.03": "New debt or borrowing",
    "2.04": "Debt payment brought forward",
    "2.05": "Restructuring or cost cuts",
    "2.06": "Write-down of assets",
    "3.01": "Stock exchange listing notice",
    "3.02": "New shares sold privately",
    "3.03": "Change to shareholders' rights",
    "4.01": "Change of auditor",
    "4.02": "Earlier results corrected",
    "5.01": "Change of control",
    "5.02": "Leadership change (directors or executives)",
    "5.03": "Company rules or year-end changed",
    "5.04": "Pension plan trading suspended",
    "5.05": "Code of ethics changed",
    "5.07": "Shareholder vote results",
    "5.08": "Shareholder nomination dates",
    "7.01": "Announcement or presentation",
    "8.01": "Other news or announcement",
    "9.01": "Financial statements and attachments",
}
ANNUAL_FORMS = {"10-K": "Annual report (10-K)", "20-F": "Annual report (20-F)", "40-F": "Annual report (40-F)"}
MEETING_FORMS = {"DEF 14A": "Shareholder meeting notice (proxy statement)"}
ANNOUNCE_FORMS = {"8-K", "6-K"}

# The only parts of a company's filing list this module reads. The full list of a big bank holds tens of thousands of filings
# (about 18 MB of memory for JPMorgan) and up to 300 companies are kept, so everything else is dropped before keeping it.
KEPT_FORMS = {"4", *ANNUAL_FORMS, *MEETING_FORMS, *ANNOUNCE_FORMS}
KEPT_COLUMNS = ("form", "accessionNumber", "primaryDocument", "filingDate", "reportDate", "items")


def slim_submissions(data):
    """The SEC's submissions answer cut down to the rows and columns used here, in the same shape and order."""
    rec = ((data or {}).get("filings") or {}).get("recent") or {}
    rows = [i for i, form in enumerate(rec.get("form") or []) if form in KEPT_FORMS]
    return {"filings": {"recent": {c: [rec[c][i] if i < len(rec[c]) else "" for i in rows] for c in KEPT_COLUMNS if c in rec}}}


def item_labels(items, form="8-K"):
    """'2.02,9.01' → ['Results announced'] (the attachments item is left out when there's something else)."""
    if form == "6-K":
        return ["Report from a foreign company"]
    codes = [c.strip() for c in str(items or "").split(",") if c.strip()]
    main = [c for c in codes if c != "9.01"] or codes
    labels = []
    for c in main:
        label = ITEM_LABELS.get(c)
        if label and label not in labels:
            labels.append(label)
    return labels or ["Announcement"]


def _doc_url(cik, accession, document):
    return f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{accession.replace('-', '')}/{document}"


def parse_filings(sub, cik, now=None):
    """The three lists the popup shows, from the SEC's 'recent filings' arrays."""
    today = (dt.datetime.now(dt.timezone.utc) if now is None else now).date()
    rec = ((sub or {}).get("filings") or {}).get("recent") or {}
    forms = rec.get("form") or []
    out = {"annual": [], "meetings": [], "announcements": []}
    for i, form in enumerate(forms):
        try:
            acc = rec["accessionNumber"][i]
            doc = rec["primaryDocument"][i]
            date = rec["filingDate"][i]
        except (KeyError, IndexError):
            continue
        if not (acc and doc and date):
            continue
        entry = {"form": form, "date": date, "report_date": (rec.get("reportDate") or [""] * len(forms))[i] or "",
                 "accession": acc, "url": _doc_url(cik, acc, doc)}
        if form in ANNUAL_FORMS and len(out["annual"]) < ANNUAL_COUNT:
            year = (entry["report_date"] or date)[:4]
            out["annual"].append({**entry, "title": f"{ANNUAL_FORMS[form]} · year {year}"})
        elif form in MEETING_FORMS and len(out["meetings"]) < MEETING_COUNT:
            out["meetings"].append({**entry, "title": MEETING_FORMS[form]})
        elif form in ANNOUNCE_FORMS and len(out["announcements"]) < ANNOUNCE_COUNT:
            try:
                age = (today - dt.date.fromisoformat(date)).days
            except ValueError:
                continue
            if age > ANNOUNCE_DAYS:
                continue
            items = (rec.get("items") or [""] * len(forms))[i]
            out["announcements"].append({**entry, "labels": item_labels(items, form)})
    for k in out:
        out[k].sort(key=lambda e: e["date"], reverse=True)
    return out


def filings(ticker, now=None):
    """{"found", "company", "cik", "annual", "meetings", "announcements", "sec_url"} for the popup."""
    key = str(ticker or "").upper().strip()[:20]
    stamp = time.time() if now is None else now
    try:
        found = _lookup(key, stamp)
        if not found:
            return {"ticker": key, "found": False}
        cik, company = found
        lists = parse_filings(_submissions(cik, stamp), cik)
    except Exception as e:                                         # noqa: BLE001
        log.warning("SEC filings for %s failed: %s", key, e)
        return {"ticker": key, "found": None, "error": "Filings couldn't be loaded from the SEC just now. Please try again later."}
    return {"ticker": key, "found": True, "company": company, "cik": cik, **lists,
            "sec_url": f"https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK={cik:010d}&type=&dateb=&owner=include&count=40"}


def find_document(ticker, accession, now=None):
    """The filing with this accession number among the ones we show for this stock, or None. Downloads only go through
    for these, so the server can't be used to fetch anything else."""
    data = filings(ticker, now)
    if not data.get("found"):
        return None
    for group in ("annual", "meetings", "announcements"):
        for e in data[group]:
            if e["accession"] == accession:
                return e
    return None


def open_document(url):
    """A streaming response for a filing document from the SEC (raises on failure)."""
    r = _sec_get(url, stream=True)
    r.raise_for_status()
    return r
