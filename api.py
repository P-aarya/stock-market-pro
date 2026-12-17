# ============================================================
# STOCK MARKET PRO - api.py (Final Clean Version)
# ============================================================
from fastapi import Depends, FastAPI, Body, HTTPException, Request, Response
from starlette.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.encoders import jsonable_encoder
import mysql.connector
import yfinance as yf
import commodity_groups
import market_history
import my_finance
import my_money
import news_store
import pandas as pd
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from typing import Optional
import hashlib
import hmac
import os
import json
import secrets
import threading
import time
import re
from pydantic import BaseModel, Field
import urllib.parse
from collections import defaultdict, deque
from dotenv import load_dotenv
from html import escape as _escape_html
load_dotenv()

import auth
import auth_pages
import mailer
import billing
import index_members
import company_profile
from concurrent.futures import ThreadPoolExecutor
import support
import tiers
import ai_quota
import referrals
import asyncio

app = FastAPI(title="Aymetrix API")
CORS_ORIGINS = [o.strip() for o in os.getenv("CORS_ORIGINS", "http://localhost:8000,http://127.0.0.1:8000").split(",") if o.strip()]
app.add_middleware(CORSMiddleware, allow_origins=CORS_ORIGINS, allow_methods=["*"], allow_headers=["*"])

# ── Accounts ──
# Every page and endpoint needs a signed-in user (see auth.py). The session cookie carries the user's id; the middleware
# below puts it on request.state.user_id, and the endpoints that read or change personal data take it from there.
#   REQUIRE_APPROVAL=false  lets new accounts in at once (the default is that an administrator approves each one)
#   ALLOW_SIGNUP=false  closes registration (accounts can still be made with manage_users.py)
#   SIGNUP_CODE=...     keeps registration open only for people who know the code
#   APP_SECRET=...      the key sessions are signed with (otherwise a random one is kept in .app_secret)
#   UPGRADE_CONTACT_EMAIL=...  the address the profile page's "Request this plan" buttons write to (used while paying online isn't set up)
#   STRIPE_SECRET_KEY=...      turns on paying for plans online (see billing.py); STRIPE_WEBHOOK_SECRET=... lets Stripe's messages in
ALLOW_SIGNUP = os.getenv("ALLOW_SIGNUP", "true").strip().lower() not in ("false", "0", "no")
REQUIRE_APPROVAL = os.getenv("REQUIRE_APPROVAL", "true").strip().lower() not in ("false", "0", "no")
SIGNUP_CODE = os.getenv("SIGNUP_CODE", "")


def _plain_email(value: str) -> str:
    """`value` if it is a plain email address, else "" (so nothing can be smuggled into a mailto link)."""
    import re
    return value if re.fullmatch(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}", value) else ""


# Where the profile page sends someone who asks for a higher plan (there is no online payment yet). Optional.
UPGRADE_CONTACT = _plain_email(os.getenv("UPGRADE_CONTACT_EMAIL", "").strip())
SESSION_COOKIE = "smp_session"
PREVIEW_COOKIE = "smp_preview"                  # an administrator's "view the app as this plan" choice (auth.make_preview_token)
_login_by_client = auth.RateLimiter(5, 300)     # wrong passwords per client in 5 minutes ...
_login_by_email = auth.RateLimiter(10, 900)     # ... and per account in 15 minutes
_signups = auth.RateLimiter(5, 3600)            # sign-up attempts per client in an hour
_resets_by_email = auth.RateLimiter(3, 3600)    # password reset emails per address in an hour ...
_resets_by_client = auth.RateLimiter(10, 3600)  # ... and per client
_reset_tries = auth.RateLimiter(20, 3600)       # new-password submissions per client in an hour
_password_changes = auth.RateLimiter(10, 900)   # wrong current passwords per account in 15 minutes (Settings and admin rights)
_tickets_by_user = auth.RateLimiter(5, 3600)    # new tickets per account in an hour
_ticket_replies = auth.RateLimiter(30, 3600)    # replies per account in an hour
_BASE_DIR = os.path.dirname(os.path.abspath(__file__))
# Files a phone fetches for "Add to Home Screen" (app icon + manifest). The browser asks for them without the login
# cookie, and they hold nothing private, so they stay reachable before sign-in.
_STATIC_DIR = os.path.join(_BASE_DIR, "static")
_APP_ASSETS = {
    "/manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json"),
    "/apple-touch-icon.png": ("apple-touch-icon.png", "image/png"),
    "/icon-192.png": ("icon-192.png", "image/png"),
    "/icon-512.png": ("icon-512.png", "image/png"),
    "/favicon.png": ("favicon.png", "image/png"),
    "/favicon.ico": ("favicon.png", "image/png"),
    "/logo.svg": ("logo.svg", "image/svg+xml"),
    # The pictures behind the sign-in and sign-up pages (drawn artwork, nothing private), fetched before anyone is signed in
    "/bg-login.svg": ("bg-login.svg", "image/svg+xml"),
    "/bg-register.svg": ("bg-register.svg", "image/svg+xml"),
    "/bg-settings.svg": ("bg-settings.svg", "image/svg+xml"),             # the picture behind the Settings page (artwork, nothing private)
    "/bg-public.svg": ("bg-public.svg", "image/svg+xml"),                 # the picture behind the old public price list (the start page no longer uses it)
    "/fonts/montserrat-800.woff2": ("montserrat-800.woff2", "font/woff2"),  # the start page's "Aymetrix" name (Montserrat, SIL Open Font License)
    "/intro-dashboard.webp": ("intro-dashboard.webp", "image/webp"),
    "/lightweight-charts.js": ("lightweight-charts.js", "application/javascript"),  # TradingView Lightweight Charts 4.2.3 (Apache 2.0): the price, index and commodity charts     # the start page's laptop: a screenshot of the dashboard with sample data
}
_OPEN_PATHS = {"/login", "/register", "/restore", "/logout", "/forgot-password", "/reset-password", "/confirm-email", "/health", "/api/auth/status", "/favicon.ico",
               "/api/billing/webhook"} | set(_APP_ASSETS)         # the webhook is Stripe calling, not a person: it proves itself with a signature
# The Free tier is a visitor with no account (tiers.py). They may load "/", which shows them only the public page (the price
# list), and that list's own feed. Everything else still needs a sign-in.
_ANONYMOUS_PATHS = {"/", "/api/public/stocks"}
_JOIN_PATH = re.compile(r"/join/[A-Za-z0-9]{1,12}")    # a member's invite link (referrals.py): anyone may open it
_public_hits = auth.RateLimiter(120, 60)            # price-list requests per visitor per minute


_SETUP_HINT = "The accounts tables need a database update. Run: python manage_users.py migrate"


def _usable(token, user) -> bool:
    """An approved account, and a cookie made after the account's last password change."""
    return bool(user) and user["status"] == "approved" and auth.session_current(token, user)


async def _approved_user(request: Request):
    """The account behind the session cookie if it still exists and is approved, else None. Uses the short-lived cache."""
    token = request.cookies.get(SESSION_COOKIE, "")
    user_id = auth.read_token(token)
    if user_id is None:
        return None
    user = await run_in_threadpool(auth.access_for, user_id)
    return user if _usable(token, user) else None


def _preview_level(request: Request, user):
    """The plan an administrator has chosen to look at the app as, or None. Only an administrator can have one, and only for a plan
    that exists; the cookie is signed for that one account and lapses on its own (auth.make_preview_token)."""
    if not user or not user["is_admin"]:
        return None
    level = auth.read_preview_token(request.cookies.get(PREVIEW_COOKIE, ""), user["id"])
    return level if level in tiers.TIERS else None


def _unavailable(request: Request, status: int, message: str):
    if request.url.path.startswith(("/api/", "/agent/")):
        return JSONResponse({"status": "error", "message": message}, status_code=status)
    return HTMLResponse(auth_pages.notice_page("Temporarily unavailable", message), status_code=status)


def _plan_denied(request: Request, feature: str, plan: dict):
    """The answer to a signed-in person asking for something their plan doesn't include."""
    info = tiers.upgrade_info(feature)
    if feature == tiers.UNCLASSIFIED:
        log.warning("%s %s has no tier rule (tiers.py); refusing it for non-administrators", request.method, request.url.path)
    message = f"{info['label']} isn't included in the {plan['name']} plan. " + (
        f"It comes with the {info['required_name']} plan." if info["required_name"] else "Higher plans will include it.")
    if request.url.path.startswith(("/api/", "/agent/")):
        return JSONResponse({"status": "error", "code": "upgrade_required", "message": message, **info}, status_code=403)
    return HTMLResponse(auth_pages.notice_page("Not in your plan", message, "/", "Back to the dashboard"), status_code=403)


async def _free_try(request: Request, call_next, user_id, level, feature, limit):
    """Answers a request a plan allows a few times a day. A failed answer gives its try back. The response says how
    many are left (X-Free-Tries-Left), so the page can show it."""
    try:
        ok, remaining = await asyncio.to_thread(ai_quota.take, user_id, feature, limit)
    except Exception:
        log.exception("Couldn't count a free try")
        return agent_error(503, "We couldn't check your free questions just now. Please try again in a moment.")
    if not ok:
        info = tiers.upgrade_info(feature)
        message = (f"You've used your {limit} free {info['label']} questions for today. They come back at {ai_quota.RESETS}"
                   + (f", or the {info['required_name']} plan gives you unlimited questions." if info["required_name"] else "."))
        return JSONResponse({"status": "error", "code": "daily_limit", "message": message, "tries_left": 0, "tries_a_day": limit, **info},
                            status_code=403)
    response = await call_next(request)
    if response.status_code >= 400:
        try:
            await asyncio.to_thread(ai_quota.give_back, user_id, feature)
            remaining += 1
        except Exception:
            log.exception("Couldn't give a free try back")
    response.headers["X-Free-Tries-Left"] = str(remaining)
    response.headers["X-Free-Tries-A-Day"] = str(limit)
    return response


@app.middleware("http")
async def require_login(request: Request, call_next):
    request.state.user_id, request.state.is_admin, request.state.preview = None, False, None
    request.state.tier, request.state.features = tiers.visitor_plan().level, tiers.visitor_features()
    if request.method == "OPTIONS" or request.url.path in _OPEN_PATHS or _JOIN_PATH.fullmatch(request.url.path):
        return await call_next(request)
    try:
        user = await _approved_user(request)
    except auth.AccountsNotSetUp:
        return _unavailable(request, 503, _SETUP_HINT)
    except Exception:
        log.exception("Could not check access")
        return _unavailable(request, 503, "We couldn't check your access just now. Please try again in a moment.")
    if user:
        is_admin = bool(user["is_admin"])
        preview = _preview_level(request, user)              # an administrator looking at the app as some plan sees it: that plan's rules apply to them
        plan = tiers.resolve(user.get("tier") if preview is None else preview)
        request.state.user_id, request.state.is_admin, request.state.tier, request.state.preview = user["id"], is_admin, plan.level, preview
        request.state.features = tiers.ADMIN_FEATURES if is_admin and preview is None else tiers.features_for(plan.level)
        needed = tiers.feature_for(request.method, request.url.path)
        if (not is_admin or preview is not None) and needed != tiers.NO_FEATURE and needed not in request.state.features:
            free = tiers.try_for(plan.level, request.method, request.url.path)
            if free:                                         # one of the plan's free tries a day (Basic: 3 AI finder questions)
                return await _free_try(request, call_next, user["id"], plan.level, *free)
            return _plan_denied(request, needed, tiers.describe(plan.level))
        return await call_next(request)
    if request.url.path in _ANONYMOUS_PATHS:
        return await call_next(request)
    if request.url.path.startswith(("/api/", "/agent/")):
        return JSONResponse({"status": "error", "message": "Please sign in."}, status_code=401)
    return RedirectResponse("/login", status_code=302)


def current_user_id(request: Request) -> int:
    """The signed-in user's id, for endpoints that read or change personal data (the middleware has already checked it)."""
    user_id = getattr(request.state, "user_id", None)
    if user_id is None:
        raise HTTPException(status_code=401, detail="Please sign in.")
    return user_id


def require_admin(request: Request) -> int:
    """The signed-in administrator's id. Checked against the database each time, so a block or demotion applies at once."""
    user_id = current_user_id(request)
    user = auth.get_user(user_id)
    if not user or user["status"] != "approved" or not user["is_admin"]:
        raise HTTPException(status_code=403, detail="Administrator access required.")
    return user_id


def require_admin_action(request: Request, admin_id: int = Depends(require_admin)) -> int:
    """Changes made by an administrator must come from the admin page's own script, which sends this header. A page on
    another site can't add it without the browser asking this server's permission first."""
    if request.headers.get("x-requested-with") != "fetch":
        raise HTTPException(status_code=403, detail="This action must be made from the admin page.")
    return admin_id


def _is_https(request: Request) -> bool:
    return request.headers.get("x-forwarded-proto", request.url.scheme) == "https"


def _set_session_cookie(request: Request, response, user_id: int):
    response.set_cookie(SESSION_COOKIE, auth.make_token(user_id), max_age=auth.SESSION_DAYS * 86400, httponly=True,
                        samesite="lax", secure=_is_https(request))
    return response


def _start_session(request: Request, user_id: int) -> RedirectResponse:
    response = _set_session_cookie(request, RedirectResponse("/", status_code=303), user_id)
    response.delete_cookie(PREVIEW_COOKIE)                    # a new sign-in starts as yourself, not as a plan left over from before
    return response


async def _read_form_lists(request: Request) -> dict:
    """Every field of a submitted form with all its values (a group of checkboxes sends the same name several times)."""
    body = (await request.body())[:10000]
    return urllib.parse.parse_qs(body.decode("utf-8", "ignore"), keep_blank_values=True)


async def _read_form(request: Request) -> dict:
    return {k: v[0] for k, v in (await _read_form_lists(request)).items()}


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    cookie = request.cookies.get(SESSION_COOKIE, "")
    user_id = auth.read_token(cookie)
    if user_id is not None:
        try:
            user = auth.access_for(user_id)
            if _usable(cookie, user):
                return RedirectResponse("/", status_code=303)
        except Exception:
            return RedirectResponse("/", status_code=303)      # the database hiccuped: don't sign anyone out for that
    response = HTMLResponse(auth_pages.login_page(signup_open=ALLOW_SIGNUP, notice=request.query_params.get("notice", "")))
    if cookie:
        response.delete_cookie(SESSION_COOKIE)                # expired, forged, blocked, or for an account that no longer exists
    return response


@app.post("/login")
async def login(request: Request):
    form = await _read_form(request)
    email, password = auth.normalize_email(form.get("email")), form.get("password", "")
    client = _client_id(request)
    if _login_by_client.blocked(client) or _login_by_email.blocked(email):
        return HTMLResponse(auth_pages.login_page("Too many failed attempts. Please wait a few minutes and try again.", email, ALLOW_SIGNUP), status_code=429)
    try:
        user = await run_in_threadpool(auth.authenticate, email, password)
    except auth.AccountsNotSetUp:
        return HTMLResponse(auth_pages.notice_page("Accounts aren't set up yet", "The site owner needs to run: python manage_users.py migrate"), status_code=503)
    if user:
        _login_by_client.clear(client)
        _login_by_email.clear(email)
        if user["status"] == "pending":
            return HTMLResponse(auth_pages.pending_page(user["email"]), status_code=403)
        if user["status"] == "deleted":                       # the owner deleted it less than 30 days ago: offer to bring it back
            deleted_at = user["deleted_at"]
            page = auth_pages.restore_page(user["email"], auth.make_restore_token(user["id"]), _fmt_date(deleted_at),
                                           _fmt_date(deleted_at + auth.grace_seconds()), auth.days_left(deleted_at))
            return HTMLResponse(page, headers={"Cache-Control": "no-store"})
        if user["status"] != "approved":
            return HTMLResponse(auth_pages.blocked_page(), status_code=403)
        return _start_session(request, user["id"])
    _login_by_client.record(client)
    _login_by_email.record(email)
    return HTMLResponse(auth_pages.login_page("That email or password isn't right.", email, ALLOW_SIGNUP), status_code=401)


def _fmt_date(seconds) -> str:
    """'Dec 10, 2026' (UTC)."""
    d = datetime.fromtimestamp(seconds, timezone.utc)
    return f"{d:%b} {d.day}, {d.year}"


@app.post("/restore")
async def restore(request: Request):
    """The "Restore my account" button. It carries a token that only a correct password for that deleted account can produce."""
    form = await _read_form(request)
    user_id = auth.read_restore_token(form.get("token", ""))
    if user_id is None:
        return HTMLResponse(auth_pages.login_page("That restore link has expired. Please sign in again.", "", ALLOW_SIGNUP), status_code=400)
    try:
        user = await run_in_threadpool(auth.restore_account, user_id)
    except auth.AuthError as e:
        return HTMLResponse(auth_pages.login_page(e.message, "", ALLOW_SIGNUP), status_code=e.status)
    except auth.AccountsNotSetUp:
        return HTMLResponse(auth_pages.notice_page("Accounts aren't set up yet", "The site owner needs to run: python manage_users.py migrate"), status_code=503)
    return _start_session(request, user["id"])


def _signup_details(form: dict, lists: dict) -> dict:
    """The optional questions on the sign-up form (the same details as the Profile card in Settings), checked. What was typed in an
    "Other" box only counts when "Other" was chosen, and, as in Settings, the list that doesn't fit what the person follows is left out."""
    follows = form.get("follows", "")
    picked, others = {}, {}
    for key, left_out_for in (("purposes", None), ("sectors", "commodities"), ("commodities", "stocks")):
        chosen = [] if follows == left_out_for else lists.get(key, [])
        picked[key] = [c for c in chosen if c not in ("", "__other")]
        others[key + "_other"] = form.get(key + "_other", "") if "__other" in chosen else ""
    profession = form.get("profession", "")
    if profession == "__other":
        profession = form.get("profession_other", "")
    return auth.clean_profile(form.get("name"), form.get("city"), form.get("birth_date"), form.get("gender"), profession,
                              form.get("invest_range"), picked["purposes"], follows, picked["sectors"], picked["commodities"], others)


# ── Invite links (referrals.py): /join/CODE remembers who invited the visitor and opens the sign-up page ──
REF_COOKIE = "aym_ref"
REF_COOKIE_DAYS = 30


def _invited_by(request: Request, form=None):
    """The inviter of this sign-up ({"id", "first_name", "code"}), from the form, the link's ?ref= or the cookie /join set."""
    for raw in ((form or {}).get("ref"), request.query_params.get("ref"), request.cookies.get(REF_COOKIE)):
        if raw:
            try:
                who = referrals.inviter(raw)
            except Exception:                                              # noqa: BLE001 - an invite never stands in the way of signing up
                log.exception("Could not look up an invite code")
                return None
            if who:
                return who
    return None


def _friend_pct():
    """The share of their first plan an invited person gets back as points (rewards.py), for the sign-up page."""
    try:
        import rewards
        rule = rewards.rule_now()
        return rule["friend_pct"] if rule else None
    except Exception:                                                      # noqa: BLE001 - the line then says "points"
        log.exception("Could not read the reward rule")
        return None


@app.get("/join/{code}")
def join_link(code: str, request: Request):
    code = referrals.clean_code(code)
    response = RedirectResponse(f"/register?ref={code}" if code else "/register", status_code=302)
    if code:
        response.set_cookie(REF_COOKIE, code, max_age=REF_COOKIE_DAYS * 86400, httponly=True, samesite="lax", secure=_is_https(request))
    return response


@app.get("/register", response_class=HTMLResponse)
def register_page(request: Request):
    if not ALLOW_SIGNUP:
        return HTMLResponse(auth_pages.register_page(closed=True), status_code=403)
    return HTMLResponse(auth_pages.register_page(needs_code=bool(SIGNUP_CODE), invite=_invited_by(request), pct=_friend_pct()))


@app.post("/register")
async def register(request: Request):
    if not ALLOW_SIGNUP:
        return HTMLResponse(auth_pages.register_page(closed=True), status_code=403)
    lists = await _read_form_lists(request)
    form = {k: v[0] for k, v in lists.items()}
    email, password = auth.normalize_email(form.get("email")), form.get("password", "")
    client = _client_id(request)
    answers = {**form, **{k: lists.get(k, []) for k in ("markets", "purposes", "sectors", "commodities")}}     # shown again if the page has to be redone

    invite = await run_in_threadpool(_invited_by, request, form)

    def again(message, status):
        return HTMLResponse(auth_pages.register_page(message, email, bool(SIGNUP_CODE), answers=answers, invite=invite, pct=_friend_pct()),
                            status_code=status)

    if _signups.blocked(client):
        return again("Too many sign-up attempts from your network. Please try again later.", 429)
    _signups.record(client)
    if SIGNUP_CODE and not hmac.compare_digest(form.get("code", "").strip().encode(), SIGNUP_CODE.encode()):
        return again("That invite code isn't right.", 403)
    if password != form.get("confirm", ""):
        return again("The two passwords don't match.", 400)
    if form.get("accept") != "yes":
        return again("Please accept the terms and conditions to create your account.", 400)
    try:                                                                   # every answer is checked before any account is made
        details = _signup_details(form, lists)
        investor = auth.clean_investor_profile(form.get("expected_return"), form.get("risk"), lists.get("markets", []), form.get("salary"),
                                               {k: form.get("plan_" + k) for k in auth.PLAN_BUCKETS}, required=True)
    except auth.AuthError as e:
        return again(e.message, 400)
    try:
        user = await run_in_threadpool(auth.register, email, password, "pending" if REQUIRE_APPROVAL else "approved")
    except auth.AuthError as e:
        return again(e.message, e.status)
    except auth.AccountsNotSetUp:
        return HTMLResponse(auth_pages.notice_page("Accounts aren't set up yet", "The site owner needs to run: python manage_users.py migrate"), status_code=503)
    auth.record_signup(user)
    auth.record_terms_accepted(user, auth_pages.TERMS_VERSION)
    if invite:
        try:                                                               # the account exists; a failed link to the inviter must not undo it
            await run_in_threadpool(referrals.joined, user, invite["code"])
        except Exception:
            log.exception("Could not record the invite of account %s", user["id"])
    try:
        await run_in_threadpool(auth.save_signup_profile, user["id"], details, investor)
    except Exception:                                                      # the account exists; a failed save must not undo or block the sign-up (Settings can take the answers later)
        log.exception("Could not save the answers given at sign-up for account %s", user["id"])
    if user["status"] == "pending":
        response = HTMLResponse(auth_pages.pending_page(user["email"]), status_code=200)      # no session until an administrator approves
    else:
        response = _start_session(request, user["id"])
    if request.cookies.get(REF_COOKIE):                                    # the invite was used: forget it
        response.delete_cookie(REF_COOKIE)
    return response


@app.get("/logout")
def logout():
    response = RedirectResponse("/login", status_code=303)
    response.delete_cookie(SESSION_COOKIE)
    response.delete_cookie(PREVIEW_COOKIE)
    return response


# ── Forgot password: an emailed link, valid for auth.RESET_MINUTES and usable once ──
# The page answers the same way whether or not the email has an account, so it can't be used to find out who is
# registered. The link carries a random token; only its hash is stored.
_NO_REFERRER = {"Referrer-Policy": "no-referrer", "Cache-Control": "no-store"}


def _email_base(request: Request) -> str:
    return mailer.app_url(str(request.base_url))


def send_reset_email(email: str, request: Request, actor_id=None) -> bool:
    """Make a reset link for `email` and email it. False when there is no such account (nothing is sent)."""
    made = auth.start_password_reset(email, actor_id)
    if not made:
        return False
    account, token = made
    base = _email_base(request)
    if not base:
        log.error("Can't email a password reset link: set APP_URL to the dashboard's address (e.g. https://your-app.onrender.com)")
        return False
    mailer.password_reset(account["email"], f"{base}/reset-password?token={urllib.parse.quote(token)}", auth.RESET_MINUTES, base,
                          by_admin=actor_id is not None)
    return True


@app.get("/forgot-password", response_class=HTMLResponse)
def forgot_password_page():
    return HTMLResponse(auth_pages.forgot_page(), headers=_NO_REFERRER)


@app.post("/forgot-password")
async def forgot_password(request: Request):
    form = await _read_form(request)
    email = auth.normalize_email(form.get("email"))
    client = _client_id(request)
    if _resets_by_client.blocked(client):
        return HTMLResponse(auth_pages.forgot_page("Too many requests from your network. Please wait a while and try again.", email),
                            status_code=429, headers=_NO_REFERRER)
    try:
        auth.check_email(email)
    except auth.AuthError as e:
        return HTMLResponse(auth_pages.forgot_page(e.message, email), status_code=400, headers=_NO_REFERRER)
    _resets_by_client.record(client)
    if not _resets_by_email.blocked(email):                 # over the limit: say the same thing, just don't send again
        _resets_by_email.record(email)
        try:
            await run_in_threadpool(send_reset_email, email, request)
        except Exception:
            log.exception("Password reset request failed")
            return HTMLResponse(auth_pages.notice_page("Something went wrong", "We couldn't send the email just now. Please try again in a few minutes.",
                                                       "/forgot-password", "Try again"), status_code=503, headers=_NO_REFERRER)
    return HTMLResponse(auth_pages.reset_sent_page(email, auth.RESET_MINUTES), headers=_NO_REFERRER)


@app.get("/reset-password", response_class=HTMLResponse)
def reset_password_page(token: str = ""):
    try:
        valid = auth.check_reset_token(token) is not None
    except Exception:
        log.exception("Checking a reset link failed")
        return HTMLResponse(auth_pages.notice_page("Something went wrong", "We couldn't check this link just now. Please try again in a few minutes."),
                            status_code=503, headers=_NO_REFERRER)
    if not valid:
        return HTMLResponse(auth_pages.reset_expired_page(), status_code=410, headers=_NO_REFERRER)
    return HTMLResponse(auth_pages.reset_page(token), headers=_NO_REFERRER)


@app.post("/reset-password")
async def reset_password(request: Request):
    form = await _read_form(request)
    token = form.get("token", "")
    client = _client_id(request)
    if _reset_tries.blocked(client):
        return HTMLResponse(auth_pages.reset_page(token, "Too many attempts. Please wait a while and try again."), status_code=429, headers=_NO_REFERRER)
    _reset_tries.record(client)
    try:
        await run_in_threadpool(auth.finish_password_reset, token, form.get("password", ""), form.get("confirm", ""))
    except auth.AuthError as e:
        if e.status == 410:
            return HTMLResponse(auth_pages.reset_expired_page(), status_code=410, headers=_NO_REFERRER)
        return HTMLResponse(auth_pages.reset_page(token, e.message), status_code=e.status, headers=_NO_REFERRER)
    except Exception:
        log.exception("Password reset failed")
        return HTMLResponse(auth_pages.notice_page("Something went wrong", "Your password wasn't changed. Please try again in a few minutes."),
                            status_code=503, headers=_NO_REFERRER)
    response = HTMLResponse(auth_pages.reset_done_page(), headers=_NO_REFERRER)
    response.delete_cookie(SESSION_COOKIE)
    return response


@app.get("/api/auth/status")
def auth_status(request: Request):
    token = request.cookies.get(SESSION_COOKIE, "")
    user_id = auth.read_token(token)
    if user_id is None:
        return {"enabled": True, "signed_in": False, "user": None, "admin": False, "plan": tiers.describe_visitor()}
    try:
        user = auth.access_for(user_id)
    except Exception:
        return {"enabled": True, "signed_in": True, "user": None, "admin": False}   # a database hiccup shouldn't sign anyone out
    if not _usable(token, user):
        return {"enabled": True, "signed_in": False, "user": None, "admin": False, "plan": tiers.describe_visitor()}
    admin = bool(user["is_admin"])
    preview = _preview_level(request, user)
    plan = tiers.describe(user.get("tier") if preview is None else preview)
    status = {"enabled": True, "signed_in": True, "user": {"id": user["id"], "email": user["email"]}, "admin": admin, "plan": plan,
              "features": sorted(tiers.ADMIN_FEATURES if admin and preview is None else tiers.features_for(plan["level"]))}
    if preview is not None:
        status["preview"] = plan                                   # an administrator looking at the app as this plan sees it
    return status


@app.get("/api/profile")
def get_profile(request: Request, response: Response, user_id: int = Depends(current_user_id)):
    """The signed-in person's own profile: who they are, when they joined, their plan and what it includes, and every plan with
    its perks for the comparison. Nothing about anyone else, and never the password hash."""
    response.headers["Cache-Control"] = "private, no-store"
    try:
        user = auth.get_user(user_id)                       # the account as it is now, not the remembered copy
    except Exception:
        log.exception("Could not load the profile")
        return agent_error(503, "We couldn't load your profile just now. Please try again in a moment.")
    if not user:
        return agent_error(401, "Please sign in.")
    preview = getattr(request.state, "preview", None)
    admin = bool(request.state.is_admin) and preview is None      # an administrator previewing a plan gets that plan's page, not the administrator's
    plan = {"level": None, "name": "Administrator", "price": None} if admin else tiers.describe(user.get("tier") if preview is None else preview)
    features = tiers.ADMIN_FEATURES if admin else tiers.features_for(plan["level"])
    return {"status": "success", "email": user["email"], "full_name": user.get("full_name") or None, "joined_at": user.get("created_at"), "admin": admin, "plan": plan,
            "included": tiers.feature_list(features), "plans": tiers.catalog(), "upgrade_contact": UPGRADE_CONTACT or None,
            "billing": _billing_for_profile(user_id, admin or preview is not None),
            "grace_days": auth.DELETION_GRACE_DAYS, "preview": plan if preview is not None else None}


def _billing_for_profile(user_id, nobody_pays):
    """Whether the page should offer to pay, and where this person's subscription stands. Never stops the profile from loading."""
    if nobody_pays or not billing.enabled():                  # administrators and plan previews have nothing to buy
        return {"enabled": False}
    try:
        return billing.profile_info(user_id)
    except Exception:
        log.exception("Could not read the subscription for the profile")
        return {"enabled": True, "can_manage": False, "subscription": None}


# ── Serve dashboard.html directly from port 8000 ──
def _plan_label(request: Request) -> str:
    """The plan's name ('Basic') for an account on that plan, 'Administrator' for an administrator (or the plan they are previewing)."""
    if getattr(request.state, "is_admin", False) and getattr(request.state, "preview", None) is None:
        return "Administrator"
    return tiers.describe(getattr(request.state, "tier", None))["name"]


def _locked_features(request: Request) -> dict:
    """What the page says on a padlock: for each feature this person's plan lacks, its name and the plan that includes it."""
    have = getattr(request.state, "features", frozenset())
    out = {}
    for feature in tiers.FEATURES:
        if feature not in have:
            info = tiers.upgrade_info(feature)
            out[feature] = {"label": info["label"], "plan": info["required_name"]}
    return out


def _plan_cards_html():
    """The start page's plan cards, one <li> per plan, from tiers.py: name, price a month, the plan it builds on and short points."""
    out = []
    for p in tiers.plan_cards():
        price = "$0" if not p["price"] else f"${p['price']:.2f}"
        builds = f'<div class="pi">Everything in {_escape_html(p["includes"])}, plus</div>' if p["includes"] else ""
        points = "".join(f"<li>{_escape_html(pt)}</li>" for pt in p["points"])
        out.append(f'    <li><div class="pn">{_escape_html(p["name"])}</div><div class="pp">{price}<small>/mo</small></div>{builds}<ul>{points}</ul></li>')
    return "\n".join(out)


def _public_response():
    """What someone who isn't signed in sees at "/": the start page (public.html), with the name, what Aymetrix does, its
    features and every plan. The plan cards are filled in here from tiers.py, so they always match the real plans."""
    path = os.path.join(_BASE_DIR, "public.html")
    if not os.path.exists(path):
        return RedirectResponse("/login", status_code=302)
    with open(path, encoding="utf-8") as f:
        page = f.read()
    page = page.replace("<!--PLAN_CARDS-->", _plan_cards_html())
    return HTMLResponse(page, headers={"Cache-Control": "private, no-cache"})


def _dashboard_response(request: Request):
    path = os.path.join(_BASE_DIR, "dashboard.html")
    if not os.path.exists(path):
        return {"status": "running", "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
    with open(path, encoding="utf-8") as f:
        page = f.read()
    user_id = getattr(request.state, "user_id", None)
    preview = getattr(request.state, "preview", None)
    meta = ""
    if user_id is not None:
        try:
            user = auth.get_user(user_id)
        except Exception:
            user = None
        meta = (f'<meta name="smp-user-id" content="{int(user_id)}">'
                f'<meta name="smp-user-email" content="{_escape_html((user or {}).get("email", ""), quote=True)}">'
                f'<meta name="smp-user-name" content="{_escape_html((user or {}).get("full_name") or "", quote=True)}">'
                # while previewing a plan the page is the plan's own, so it shows no Admin link either (the preview bar has the way back)
                f'<meta name="smp-user-admin" content="{1 if getattr(request.state, "is_admin", False) and preview is None else 0}">'
                f'<meta name="smp-plan" content="{_escape_html(_plan_label(request), quote=True)}">'
                f'<meta name="smp-features" content="{",".join(sorted(getattr(request.state, "features", ())))}">'
                f'<meta name="smp-locks" content="{_escape_html(json.dumps(_locked_features(request)), quote=True)}">'
                f'<meta name="smp-tries" content="{_escape_html(json.dumps(_free_tries(request)), quote=True)}">')
        if preview is not None and getattr(request.state, "is_admin", False):
            meta += (f'<meta name="smp-preview" content="{_escape_html(tiers.describe(preview)["name"], quote=True)}">'
                     f'<meta name="smp-preview-level" content="{int(preview)}">'
                     f'<meta name="smp-plans" content="{_escape_html(json.dumps([tiers.describe(n) for n in sorted(tiers.TIERS)]), quote=True)}">')
    # The page is different for every person, so it must never be stored by a browser cache or a shared proxy.
    return HTMLResponse(page.replace("<!--SMP_USER-->", meta, 1), headers={"Cache-Control": "private, no-store"})


@app.get("/")
def serve_root(request: Request):
    if getattr(request.state, "user_id", None) is None:
        return _public_response()
    return _dashboard_response(request)


@app.get("/dashboard.html")
def serve_dashboard(request: Request):
    return _dashboard_response(request)


def _app_asset_route(filename: str, media_type: str):
    def serve():
        path = os.path.join(_STATIC_DIR, filename)
        if not os.path.exists(path):
            return JSONResponse({"detail": "Not found"}, status_code=404)
        return FileResponse(path, media_type=media_type, headers={"Cache-Control": "public, max-age=86400"})
    return serve

for _route, (_file, _type) in _APP_ASSETS.items():
    app.add_api_route(_route, _app_asset_route(_file, _type), methods=["GET"], include_in_schema=False)

@app.get("/api/public/stocks")
def public_stocks(request: Request, response: Response):
    """The Free tier's price list for visitors without an account: ticker, name, sector, price and today's change for
    the biggest tiers.PUBLIC_STOCK_LIMIT stocks (ten), and nothing more. Answered from the same in-memory list as the search box, so a crowd of visitors never
    reaches the database; each visitor is limited to a modest number of requests a minute."""
    client = _client_id(request)
    if _public_hits.blocked(client):
        return JSONResponse({"status": "error", "message": "Too many requests. Please wait a minute and try again."},
                            status_code=429, headers={"Retry-After": "60"})
    _public_hits.record(client)
    rows = _stock_directory()
    response.headers["Cache-Control"] = "public, max-age=30"
    return {"fields": ["ticker", "company_name", "sector", "current_price", "price_change_pct"],
            "stocks": tiers.public_stock_rows(rows), "updated": _directory_cache["at"] or None}


# ── removing deleted accounts for good ──
# An account its owner deleted is locked at once and kept for auth.DELETION_GRACE_DAYS days (so signing in can restore it). Past
# that it can't be restored whether or not it has been cleaned up yet; this sweep does the cleaning: when the server starts and
# every few hours after. Signing in or signing up with the address also removes it, and so does `manage_users.py purge-deleted`.
ACCOUNT_CLEANUP = os.getenv("ACCOUNT_CLEANUP", "true").strip().lower() not in ("false", "0", "no")
ACCOUNT_CLEANUP_EVERY = 6 * 3600


def run_account_cleanup() -> int:
    """One sweep. Returns how many accounts were removed; never raises."""
    try:
        removed = auth.purge_expired()
        if removed:
            log.info("Permanently removed %d deleted account(s) past their %d days", removed, auth.DELETION_GRACE_DAYS)
        return removed
    except auth.AccountsNotSetUp:
        log.warning("Account clean-up skipped: the accounts tables need a database update (python manage_users.py migrate)")
    except Exception:
        log.exception("Account clean-up failed")
    return 0


def _account_cleanup_loop():
    while True:
        run_account_cleanup()
        time.sleep(ACCOUNT_CLEANUP_EVERY)


@app.on_event("startup")
def start_account_cleanup():
    if ACCOUNT_CLEANUP:
        threading.Thread(target=_account_cleanup_loop, name="account-cleanup", daemon=True).start()


@app.get("/health")
def health():
    return {"status": "running", "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}

# -- DB --
def get_db():
    config = {
        "host": os.getenv("DB_HOST", "localhost"),
        "port": int(os.getenv("DB_PORT", 3306)),
        "user": os.getenv("DB_USER", "root"),
        "password": os.getenv("DB_PASSWORD") or os.getenv("DB_PASS", ""),
        "database": os.getenv("DB_NAME", "stock_market_pro_db")
    }
    if os.getenv("DB_SSL", "false").lower() == "true":
        config["ssl_disabled"] = False
    # The web server opens many connections at once (one per request, on separate threads). The connector's C
    # extension is not safe for that: concurrent first connections fail with "2059 Authentication plugin ... is
    # already loaded" and can crash the whole process. The pure-Python connector has no such problem.
    config["use_pure"] = True
    return mysql.connector.connect(**config)

def query(sql, params=None):
    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    cursor.execute(sql, params or [])
    result = cursor.fetchall()
    cursor.close()
    conn.close()
    clean = []
    for row in result:
        r = {}
        for k, v in row.items():
            if hasattr(v, 'isoformat'):
                r[k] = str(v)
            elif hasattr(v, '__float__'):
                try: r[k] = float(v)
                except: r[k] = v
            else:
                r[k] = v
        clean.append(r)
    return clean

# ── answers that are the same for everyone and big to build ──
# Every open dashboard asks for the full stock list, the search directory and the earnings calendar every couple of minutes. Building
# the stock list takes about 10 MB of memory, and several built at once push the server's memory up, where it stays. So each is built at
# most once a minute (prices are only updated that often) and the ready-made text is shared.
_SHARED_TTL = 60
_shared = {}                          # key -> (time, JSON bytes)
_shared_lock = threading.Lock()       # one build at a time, which is the point


def _shared_json(key, build):
    with _shared_lock:
        hit = _shared.get(key)
        if hit and time.time() - hit[0] < _SHARED_TTL:
            body = hit[1]
        else:
            data = build()
            body = JSONResponse(jsonable_encoder(data)).body
            if data:                  # an empty answer (a database hiccup) is not kept
                if len(_shared) >= 12:
                    _shared.clear()
                _shared[key] = (time.time(), body)
    return Response(content=body, media_type="application/json")


# -- Parse yfinance news (1.4.x format) --
def parse_news(raw):
    articles = []
    for item in (raw or []):
        try:
            content = item.get('content', {})
            if content:
                title  = content.get('title', '')
                source = (content.get('provider', {}) or {}).get('displayName', '') or 'Yahoo Finance'
                url    = (content.get('canonicalUrl', {}) or {}).get('url', '') or (content.get('clickThroughUrl', {}) or {}).get('url', '')
                pub    = content.get('pubDate', '')
                pub_ts = None
                if pub:
                    try: pub_ts = int(datetime.fromisoformat(pub.replace('Z','+00:00')).timestamp())
                    except: pass
            else:
                title  = item.get('title', '')
                src    = item.get('source', {})
                source = src.get('displayName','') if isinstance(src,dict) else str(src or 'Yahoo Finance')
                url    = item.get('link','') or item.get('url','')
                pub_ts = item.get('providerPublishTime')
            if title and title.strip():
                articles.append({'title':title.strip(),'source':source,'url':url,'published':pub_ts})
        except: continue
    return articles

# ======================================================
# STOCKS
# ======================================================
@app.get("/api/stocks")
def get_stocks(sector: Optional[str]=None, search: Optional[str]=None, limit: int=1000, offset: int=0):
    sql = """
        SELECT l.ticker, l.sector, l.industry, l.company_name,
               l.current_price, l.price_change, l.price_change_pct,
               l.open_price, l.high, l.low, l.prev_close,
               l.week_52_high, l.week_52_low,
               l.volume, l.avg_volume, l.relative_volume,
               l.market_cap, l.last_updated,{year_cols}
               f.pe_ratio, f.forward_pe, f.pb_ratio, f.ps_ratio,
               f.ev_ebitda, f.eps, f.revenue, f.net_income,
               f.profit_margin, f.roe, f.roa, f.debt_to_equity / 100 AS debt_to_equity,   -- Yahoo saves it as a percentage
               f.current_ratio, f.quick_ratio,
               d.dividend_yield, d.dividend_rate, d.payout_ratio,
               a.target_price, a.analyst_rating, a.num_analysts, a.upside_pct,
               t.ma_50, t.ma_200, t.rsi_14, t.macd, t.beta,
               t.golden_cross, t.death_cross, t.volatility,
               sm.institutional_ownership, sm.short_interest, sm.short_ratio, sm.insider_ownership
        FROM stocks_live l
        LEFT JOIN stocks_fundamentals f ON l.ticker=f.ticker
        LEFT JOIN stocks_dividends d ON l.ticker=d.ticker
        LEFT JOIN stocks_analyst a ON l.ticker=a.ticker
        LEFT JOIN stocks_technicals t ON l.ticker=t.ticker
        LEFT JOIN stocks_smartmoney sm ON l.ticker=sm.ticker
        WHERE (l.sector != 'Indices' OR l.sector IS NULL)
        AND l.current_price IS NOT NULL AND l.last_updated >= DATE_SUB((SELECT MAX(last_updated) FROM stocks_live), INTERVAL 14 DAY)
    """
    params = []
    if sector: sql += " AND l.sector=%s"; params.append(sector)
    if search:
        sql += " AND (l.ticker LIKE %s OR l.company_name LIKE %s)"
        params.extend([f"%{search}%", f"%{search}%"])
    sql += " ORDER BY l.market_cap DESC LIMIT %s OFFSET %s"
    params.extend([limit, offset])
    sql = sql.replace("{year_cols}", " l.change_52w, l.price_52w_ago," if _has_year_change() else "")
    if sector or search or offset:
        return query(sql, params)
    return _shared_json(("stocks", limit), lambda: query(sql, params))      # the dashboard's own request

_year_cols = {"have": False, "checked": 0.0}


def _has_year_change():
    """Whether stocks_live has the 52-week change columns yet: the price worker adds them when it starts (live_numbers.py),
    which can be a few minutes after the website restarts. Until then the list is sent without them."""
    if _year_cols["have"] or time.time() - _year_cols["checked"] < 60:
        return _year_cols["have"]
    _year_cols["checked"] = time.time()
    try:
        _year_cols["have"] = bool(query("SELECT 1 FROM INFORMATION_SCHEMA.COLUMNS WHERE TABLE_SCHEMA = DATABASE() "
                                        "AND TABLE_NAME = 'stocks_live' AND COLUMN_NAME = 'price_52w_ago'"))
    except Exception:
        _year_cols["have"] = False
    return _year_cols["have"]


# Must be declared before /api/stocks/{ticker}, otherwise that route captures 'search'.
# Well-known brand names that differ from the company's official name or ticker
_SEARCH_ALIASES = {
    "google": "GOOGL", "youtube": "GOOGL", "alphabet": "GOOGL", "facebook": "META", "instagram": "META",
    "whatsapp": "META", "chase": "JPM", "jp morgan": "JPM", "jpmorgan": "JPM", "coke": "KO", "coca cola": "KO",
    "cocacola": "KO", "mcdonalds": "MCD", "berkshire": "BRK-B", "warren buffett": "BRK-B", "att": "T", "at&t": "T",
    "general motors": "GM", "johnson and johnson": "JNJ", "j&j": "JNJ", "procter": "PG", "p&g": "PG",
    "home depot": "HD", "exxon": "XOM", "mobil": "XOM", "tsmc": "TSM", "taiwan semi": "TSM", "aws": "AMZN",
    "hewlett": "HPQ", "pepsi": "PEP", "starbucks": "SBUX", "snapchat": "SNAP",
}
_DIRECTORY_TTL = 60            # seconds the stock list is reused before it is read again
_directory_cache = {"at": 0.0, "rows": []}
_directory_lock = __import__("threading").Lock()


def _plain_name(text):
    """'McDonald's Corp.' -> 'mcdonaldscorp' (lower case, letters and digits only)."""
    return __import__("re").sub(r"[^a-z0-9]", "", (text or "").lower())


def _free_tries(request) -> dict:
    """{feature: {"a_day": n, "left": n, "resets": "..."}}: the free tries a day this person's plan gives (tiers.DAILY_TRIES)."""
    if getattr(request.state, "is_admin", False) and getattr(request.state, "preview", None) is None:
        return {}
    out = {}
    for feature, n in tiers.tries_of(getattr(request.state, "tier", None)).items():
        try:
            left = ai_quota.left(request.state.user_id, feature, n)
        except Exception:
            left = n
        out[feature] = {"a_day": n, "left": left, "resets": ai_quota.RESETS}
    return out


def _plan_features(request) -> frozenset:
    """The features of the plan behind this request. Missing (a call outside a request) counts as nothing: fail closed."""
    return getattr(getattr(request, "state", None), "features", frozenset())


def _stock_directory():
    """
    Every live stock (ticker, name, sector, price, change, market cap), biggest first. Read from the database at
    most once a minute and kept in memory, so searching never waits for a new database connection.
    """
    now = time.time()
    with _directory_lock:
        if _directory_cache["rows"] and now - _directory_cache["at"] < _DIRECTORY_TTL:
            return _directory_cache["rows"]
    try:
        rows = query("""
            SELECT ticker, company_name, sector, current_price, price_change_pct, market_cap FROM stocks_live
            WHERE current_price IS NOT NULL
              AND last_updated >= DATE_SUB((SELECT MAX(last_updated) FROM stocks_live), INTERVAL 14 DAY)
            ORDER BY market_cap DESC
        """) or []
    except Exception:
        log.exception("Could not load the stock list for search")
        with _directory_lock:
            return _directory_cache["rows"]                 # keep the last good list
    clean = []
    for r in rows:
        t = (r.get("ticker") or "").upper()
        if not t:
            continue
        name = r.get("company_name") or ""
        clean.append({"ticker": t, "company_name": name, "sector": r.get("sector"),
                      "current_price": r.get("current_price"), "price_change_pct": r.get("price_change_pct"),
                      "market_cap": r.get("market_cap") or 0, "_low": name.lower(), "_plain": _plain_name(name)})
    with _directory_lock:
        _directory_cache.update(at=now, rows=clean)
    return clean


def rank_stock_matches(q, rows, limit=10):
    """
    The same matching the dashboard does in the browser, so both always agree. Order: exact ticker, tickers
    starting with the text, names starting with it, names containing it, names containing it with punctuation and
    spaces ignored ("mcdonalds" finds McDonald's); biggest companies first within each. Brand names ("google")
    are put first. If nothing matches, a ticker typed one letter too long ("GOOGLE") finds the real one (GOOGL).
    """
    q = (q or "").strip()
    if not q:
        return []
    up, low, key = q.upper(), q.lower(), _plain_name(q)
    short = len(low) <= 2
    word_start = __import__("re").compile(r"(^|[^a-z0-9])" + __import__("re").escape(low))
    scored = []
    for r in rows:
        t = r["ticker"]
        if t == up:
            s = 0
        elif t.startswith(up):
            s = 1
        elif r["_low"].startswith(low):
            s = 2
        elif short and word_start.search(r["_low"]):
            s = 3                                        # one or two letters: only at the start of a word
        elif not short and low in r["_low"]:
            s = 3
        elif not short and key and key in r["_plain"]:
            s = 4
        else:
            continue
        scored.append((s, -(r["market_cap"] or 0), r))
    scored.sort(key=lambda x: (x[0], x[1]))
    found = [x[2] for x in scored]
    if not found and len(up) >= 4:
        found = [dict(r, match="near") for r in rows if r["ticker"].startswith(up[:-1])]
    brands = []
    if len(low) >= 3:
        for name, tk in _SEARCH_ALIASES.items():
            if (name.startswith(low) or low.startswith(name)) and tk not in brands:
                brands.append(tk)
    by_ticker = {r["ticker"]: r for r in rows}
    have = {r["ticker"] for r in found}
    extra = [dict(by_ticker[t], match="brand") for t in brands if t in by_ticker and t not in have]
    out = []
    for r in (extra + found)[:limit]:
        item = {k: v for k, v in r.items() if not k.startswith("_") and k != "market_cap"}
        out.append(item)
    return out


@app.get("/api/stocks/directory")
def stock_directory():
    """The whole stock list in a compact form, so the dashboard can match as you type without asking the server."""
    def build():
        rows = _stock_directory()
        return {"fields": ["ticker", "company_name", "sector", "current_price", "price_change_pct", "market_cap"],
                "stocks": [[r["ticker"], r["company_name"], r["sector"], r["current_price"], r["price_change_pct"],
                            r["market_cap"]] for r in rows],
                "brands": _SEARCH_ALIASES}
    return _shared_json(("directory",), build)


_QUOTE_TICKER = re.compile(r"^\^?[A-Z0-9][A-Z0-9.\-=]{0,14}$")
MAX_QUOTES = 100


@app.get("/api/stocks/quotes")
def stock_quotes(tickers: str = ""):
    """Name, sector, price and today's change for several stocks in ONE quick database read: the Watchlist table
    and Home's Top 5 Saved Stocks. (Asking /api/stocks/{ticker} for each one, one after another, was slow.)
    ?tickers=AAPL,MSFT,... → {"quotes": [...]}, in the order asked; a ticker we have no data for is left out."""
    wanted = []
    for t in str(tickers or "").split(","):
        t = t.strip().upper()
        if t and _QUOTE_TICKER.match(t) and t not in wanted:
            wanted.append(t)
    wanted = wanted[:MAX_QUOTES]
    if not wanted:
        return {"quotes": []}
    try:
        rows = query("SELECT ticker, company_name, sector, current_price, price_change_pct FROM stocks_live WHERE ticker IN ("
                     + ", ".join(["%s"] * len(wanted)) + ")", wanted) or []
    except Exception:
        log.exception("Reading watchlist prices failed")
        return JSONResponse({"error": "Prices couldn't be loaded just now."}, status_code=503)
    found = {str(r.get("ticker") or "").upper(): r for r in rows}
    return {"quotes": [{"ticker": t, "company_name": found[t].get("company_name"), "sector": found[t].get("sector"),
                        "current_price": found[t].get("current_price"), "price_change_pct": found[t].get("price_change_pct")}
                       for t in wanted if t in found]}


_SIGNAL_WORDS = (("SELL", "SELL"), ("BUY", "BUY"))


def simple_signal(raw):
    """The model's signal as one word: BUY, SELL or HOLD ("Strong Buy" -> BUY, "Weak Sell" -> SELL, anything else HOLD)."""
    text = str(raw or "").upper()
    for word, label in _SIGNAL_WORDS:
        if word in text:
            return label
    return "HOLD" if text else None


@app.get("/api/watchlist/extras")
def watchlist_extras(request: Request, tickers: str = ""):
    """The Watchlist's extra columns, loaded after the table so it never waits for them: the price 3 months ago (from
    Yahoo's price history), and, for plans that include stock prediction, the model's signal (BUY / SELL / HOLD) and its
    chance that the price is higher in 3 months. ?tickers=AAPL,MSFT,... -> {"extras": {ticker: {...}}, "predictions": bool}"""
    wanted = []
    for t in str(tickers or "").split(","):
        t = t.strip().upper()
        if t and _QUOTE_TICKER.match(t) and t not in wanted:
            wanted.append(t)
    wanted = wanted[:MAX_QUOTES]
    out = {t: {"price_3m_ago": None} for t in wanted}
    if not wanted:
        return {"extras": out, "predictions": False}
    try:
        hist = market_history.closes(wanted, "3mo")
        for t in wanted:
            if t in hist:
                out[t]["price_3m_ago"] = round(hist[t]["closes"][0], 2)
    except Exception:
        log.exception("Watchlist 3-month prices failed")
    allowed = "stock_prediction" in _plan_features(request)
    if allowed:
        try:
            rows = query("SELECT ticker, buy_signal, prob_up_3m FROM stocks_predictions WHERE ticker IN ("
                         + ", ".join(["%s"] * len(wanted)) + ")", wanted) or []
            for r in rows:
                t = str(r.get("ticker") or "").upper()
                if t in out:
                    p = r.get("prob_up_3m")
                    out[t]["signal"] = simple_signal(r.get("buy_signal"))
                    out[t]["chance_up"] = round(float(p)) if p is not None else None
        except Exception:
            log.exception("Watchlist predictions failed")
    return {"extras": out, "predictions": allowed}


@app.get("/api/stocks/search")
def search_stocks(q: str = "", limit: int = 10):
    """Search stocks by ticker or company name (one letter is enough), answered from the in-memory stock list."""
    try:
        limit = max(1, min(int(limit or 10), 20))
    except (TypeError, ValueError):
        limit = 10
    try:
        return rank_stock_matches(q, _stock_directory(), limit)
    except Exception:
        log.exception("Stock search failed")
        return []


@app.get("/api/stocks/{ticker}")
def get_stock(ticker: str):
    r = query("""
        SELECT l.*,f.*,d.*,a.*,t.*,sm.*
        FROM stocks_live l
        LEFT JOIN stocks_fundamentals f ON l.ticker=f.ticker
        LEFT JOIN stocks_dividends d ON l.ticker=d.ticker
        LEFT JOIN stocks_analyst a ON l.ticker=a.ticker
        LEFT JOIN stocks_technicals t ON l.ticker=t.ticker
        LEFT JOIN stocks_smartmoney sm ON l.ticker=sm.ticker
        WHERE l.ticker=%s
    """, [ticker.upper()])
    if not r:
        return {}
    out = r[0]
    if isinstance(out.get("debt_to_equity"), (int, float)):              # Yahoo saves it as a percentage: the plain ratio here
        out["debt_to_equity"] = round(out["debt_to_equity"] / 100, 4)
    since = stock_requests.listed_since(ticker)                          # a new listing: the stock page says what comes later
    if since:
        out["new_listing_since"] = since
    return out

@app.get("/api/stocks/{ticker}/statements")
def get_statements(ticker: str, statement: str = "income", period: str = "annual"):
    """The Financials tab: income statement, balance sheet or cash flow, yearly or quarterly, as Yahoo Finance shows it
    (statements.py)."""
    import statements
    t = ticker.upper().strip()
    if not re.match(r"^[A-Z][A-Z0-9.\-]{0,11}$", t):
        return agent_error(400, "That isn't a ticker.")
    try:
        return {"status": "success", **statements.get(t, statement, period)}
    except statements.StatementError as e:
        return agent_error(400, str(e))
    except Exception:
        log.exception("Statements for %s failed", t)
        return agent_error(500, "The financial statements couldn't be loaded just now. Please try again.")

@app.get("/api/stocks/{ticker}/historical")
def get_historical(ticker: str):
    return query("SELECT * FROM stocks_historical WHERE ticker=%s ORDER BY year ASC", [ticker.upper()])

@app.get("/api/stocks/{ticker}/price-history")
def get_price_history(ticker: str, period: str="5y"):
    """Daily prices for the period. 1d and 5d are intraday instead: every 5 minutes (the last trading day, so it also
    works at night and at weekends) and every 15 minutes (the last 5 trading days); their "date" has the time too
    ("YYYY-MM-DD HH:MM", the exchange's local time)."""
    try:
        t = yf.Ticker(ticker.upper())
        intraday = period in ("1d", "5d")
        if period == "1d":
            hist = t.history(period="5d", interval="5m")
        elif period == "5d":
            hist = t.history(period="5d", interval="15m")
        else:
            hist = t.history(period=period)
        if hist is None or hist.empty: return []
        hist = hist.dropna(subset=["Close"])
        if period == "1d" and not hist.empty:
            last_day = hist.index[-1].date()
            hist = hist[[ts.date() == last_day for ts in hist.index]]
        hist = hist.reset_index()
        tcol = "Datetime" if "Datetime" in hist.columns else "Date"
        result = []
        for _, row in hist.iterrows():
            close = float(row["Close"])
            dp = 2 if close >= 10 else 4                                   # cheap prices (some commodities, penny stocks) keep 4 decimals
            def px(col):
                v = row[col]
                return round(float(v), dp) if v == v else round(close, dp)   # v == v is False for NaN
            vol = row["Volume"]
            result.append({
                "date":   str(row[tcol])[:16] if intraday else str(row[tcol])[:10],
                "open":   px("Open"),
                "high":   px("High"),
                "low":    px("Low"),
                "close":  round(close, dp),
                "volume": int(vol) if vol == vol else 0,
            })
        return result
    except Exception: return []

@app.get("/api/stocks/{ticker}/intraday")
def get_intraday(ticker: str):
    try:
        hist = yf.Ticker(ticker.upper()).history(period="1d", interval="5m")
        if hist.empty:
            hist = yf.Ticker(ticker.upper()).history(period="2d", interval="5m")
        if hist.empty:
            return {"data":[],"market_status":"closed","message":"No intraday data available"}
        hist = hist.reset_index()
        result = []
        for _, row in hist.iterrows():
            try:
                dt = str(row["Datetime"])[:16]
                result.append({
                    "time":     dt[11:16],
                    "datetime": dt,
                    "open":     round(float(row["Open"]),2),
                    "high":     round(float(row["High"]),2),
                    "low":      round(float(row["Low"]),2),
                    "close":    round(float(row["Close"]),2),
                    "volume":   int(row["Volume"])
                })
            except: continue
        if not result:
            return {"data":[],"market_status":"closed","message":"No data"}
        first = result[0]["close"]
        last  = result[-1]["close"]
        chg   = round((last-first)/first*100,2) if first else 0
        return {
            "data": result,
            "market_status": "open",
            "open_price": first,
            "current_price": last,
            "day_high":  max(r["high"] for r in result),
            "day_low":   min(r["low"]  for r in result),
            "change_pct": chg,
            "data_points": len(result)
        }
    except Exception as e:
        return {"data":[],"market_status":"error","message":str(e)}

# ── Analyst ratings for the Buy vs Sell bar (the card under the price chart) ──
_BUYSELL_TTL = 600
_buysell_cache = {}                     # ticker -> (time, result)
_buysell_lock = threading.Lock()


def _analyst_counts(t):
    """How many analysts rate the stock Strong buy … Strong sell this month (Yahoo), or None."""
    try:
        rec = t.recommendations
        if rec is None or getattr(rec, "empty", True):
            return None
        row = rec.iloc[0]                                  # the newest period ("0m" = this month)
        keys = (("strong_buy", "strongBuy"), ("buy", "buy"), ("hold", "hold"), ("sell", "sell"), ("strong_sell", "strongSell"))
        counts = {k: int(row.get(col, 0) or 0) for k, col in keys}
        total = sum(counts.values())
        return {**counts, "total": total} if total else None
    except Exception:                                      # noqa: BLE001 - shown as "not available"
        return None


@app.get("/api/stocks/{ticker}/buy-sell")
def get_buy_sell(ticker: str):
    """How many analysts rate the stock buy / hold / sell (the page combines this with the 52-week range). Kept for 10
    minutes per stock."""
    key = ticker.upper().strip()[:20]
    now = time.time()
    with _buysell_lock:
        hit = _buysell_cache.get(key)
        if hit and now - hit[0] < _BUYSELL_TTL:
            return hit[1]
    t = yf.Ticker(key)
    result = {"ticker": key, "analysts": _analyst_counts(t)}
    with _buysell_lock:
        if len(_buysell_cache) > 500:
            _buysell_cache.clear()
        _buysell_cache[key] = (now, result)
    return result


# ── Insider deals and SEC filings (stock popup) ──
import company_info  # noqa: E402


@app.get("/api/stocks/{ticker}/insiders")
def get_insider_deals(ticker: str):
    """Shares bought or sold by the company's own people in the last 12 months (Yahoo, from SEC Form 4)."""
    return company_info.insider_deals(ticker)


@app.get("/api/stocks/{ticker}/filings")
def get_filings(ticker: str):
    """Annual reports, shareholder meeting notices and announcements from the SEC (cached for 6 hours)."""
    return company_info.filings(ticker)


_SAFE_NAME = re.compile(r"[^A-Za-z0-9._-]+")


@app.get("/api/stocks/{ticker}/filings/download")
def download_filing(ticker: str, accession: str = ""):
    """Download one of the filings listed for this stock (only those, so this can't fetch anything else)."""
    if not re.fullmatch(r"\d{10}-\d{2}-\d{6}", accession or ""):
        return agent_error(400, "That isn't a filing number.")
    entry = company_info.find_document(ticker, accession)
    if not entry:
        return agent_error(404, "That filing isn't in this company's list.")
    try:
        upstream = company_info.open_document(entry["url"])
    except Exception:
        log.exception("Downloading a filing from the SEC failed")
        return agent_error(502, "The SEC site didn't send the file just now. Please try again, or use View.")
    ext = entry["url"].rsplit(".", 1)[-1].lower() if "." in entry["url"].rsplit("/", 1)[-1] else "htm"
    name = _SAFE_NAME.sub("-", f"{ticker.upper()}-{entry['form']}-{entry['date']}") + "." + _SAFE_NAME.sub("", ext)[:5]
    kind = upstream.headers.get("Content-Type") or "application/octet-stream"

    def chunks():
        try:
            for part in upstream.iter_content(64 * 1024):
                if part:
                    yield part
        finally:
            upstream.close()
    return StreamingResponse(chunks(), media_type=kind, headers={"Content-Disposition": f'attachment; filename="{name}"',
                                                                 "X-Content-Type-Options": "nosniff"})


# ── Learn tab ──
import learn  # noqa: E402


def _learn_call(fn):
    try:
        return fn()
    except learn.LearnError as e:
        return agent_error(e.status, e.message)
    except Exception:
        log.exception("Learn tab action failed")
        return agent_error(500, "Something went wrong. Please try again.")


class LearnItemBody(BaseModel):
    kind: str = Field(default="", max_length=10)
    title: str = Field(default="", max_length=1000)
    url: str = Field(default="", max_length=1000)
    source: str = Field(default="", max_length=500)
    body: str = Field(default="", max_length=2000)


class LearnMoveBody(BaseModel):
    direction: str = Field(max_length=10)


@app.get("/api/learn")
def get_learn():
    return _learn_call(lambda: {"status": "success", **learn.listing()})


@app.post("/api/admin/learn")
def admin_add_learn(body: LearnItemBody, admin_id: int = Depends(require_admin_action)):
    def work():
        item = learn.add_item(body.kind, body.title, body.url, body.source, body=body.body)
        auth.log_event("learn_changed", None, admin_id, f"Added {item['kind']}: {item['title'][:80]}")
        return {"status": "success", "item": item, "message": "Added to the Learn tab."}
    return _learn_call(work)


@app.put("/api/admin/learn/{item_id}")
def admin_edit_learn(item_id: int, body: LearnItemBody, admin_id: int = Depends(require_admin_action)):
    def work():
        item = learn.edit_item(item_id, body.title, body.url, body.source, body=body.body)
        auth.log_event("learn_changed", None, admin_id, f"Edited {item['kind']}: {item['title'][:80]}")
        return {"status": "success", "item": item, "message": "Saved."}
    return _learn_call(work)


@app.delete("/api/admin/learn/{item_id}")
def admin_delete_learn(item_id: int, admin_id: int = Depends(require_admin_action)):
    def work():
        row = learn.remove_item(item_id)
        auth.log_event("learn_changed", None, admin_id, f"Removed {row['kind']}: {str(row['title'])[:80]}")
        return {"status": "success", "message": "Removed from the Learn tab."}
    return _learn_call(work)


@app.post("/api/admin/learn/{item_id}/move")
def admin_move_learn(item_id: int, body: LearnMoveBody, admin_id: int = Depends(require_admin_action)):
    return _learn_call(lambda: {"status": "success", **learn.move_item(item_id, body.direction)})


# ======================================================
# MARKET
# ======================================================
@app.get("/api/market/summary")
def get_summary():
    r = query("""
        SELECT COUNT(*) as total_stocks,
               SUM(CASE WHEN price_change_pct>0 THEN 1 ELSE 0 END) as gainers,
               SUM(CASE WHEN price_change_pct<0 THEN 1 ELSE 0 END) as losers,
               ROUND(AVG(price_change_pct),2) as avg_change_pct,
               MAX(last_updated) as last_updated
        FROM stocks_live
        WHERE (sector!='Indices' OR sector IS NULL) AND current_price IS NOT NULL AND last_updated >= DATE_SUB((SELECT MAX(last_updated) FROM stocks_live), INTERVAL 14 DAY)
    """)
    return r[0] if r else {}

@app.get("/api/market/gainers")
def get_gainers(limit: int=20):
    return query("""SELECT ticker,company_name,sector,current_price,price_change,price_change_pct,volume
        FROM stocks_live WHERE price_change_pct IS NOT NULL AND current_price IS NOT NULL AND last_updated >= DATE_SUB((SELECT MAX(last_updated) FROM stocks_live), INTERVAL 14 DAY)
        AND (sector!='Indices' OR sector IS NULL) ORDER BY price_change_pct DESC LIMIT %s""", [limit])

@app.get("/api/market/losers")
def get_losers(limit: int=20):
    return query("""SELECT ticker,company_name,sector,current_price,price_change,price_change_pct,volume
        FROM stocks_live WHERE price_change_pct IS NOT NULL AND current_price IS NOT NULL AND last_updated >= DATE_SUB((SELECT MAX(last_updated) FROM stocks_live), INTERVAL 14 DAY)
        AND (sector!='Indices' OR sector IS NULL) ORDER BY price_change_pct ASC LIMIT %s""", [limit])

@app.get("/api/market/most-active")
def get_active(limit: int=20):
    return query("""SELECT ticker,company_name,sector,current_price,price_change_pct,volume,market_cap
        FROM stocks_live WHERE volume IS NOT NULL AND current_price IS NOT NULL AND last_updated >= DATE_SUB((SELECT MAX(last_updated) FROM stocks_live), INTERVAL 14 DAY)
        AND (sector!='Indices' OR sector IS NULL) ORDER BY volume DESC LIMIT %s""", [limit])

@app.get("/api/market/sectors")
def get_sectors():
    return query("""
        SELECT sector, COUNT(*) as stock_count,
               ROUND(AVG(price_change_pct),2) as avg_change_pct,
               SUM(CASE WHEN price_change_pct>0 THEN 1 ELSE 0 END) as gainers,
               SUM(CASE WHEN price_change_pct<0 THEN 1 ELSE 0 END) as losers,
               ROUND(SUM(market_cap)/1e9,2) as total_market_cap_bn
        FROM stocks_live WHERE sector IS NOT NULL AND sector!='Indices' AND current_price IS NOT NULL AND last_updated >= DATE_SUB((SELECT MAX(last_updated) FROM stocks_live), INTERVAL 14 DAY)
        GROUP BY sector ORDER BY avg_change_pct DESC
    """)

@app.post("/api/stocks/batch_commodity")
def batch_commodity_companies(request: dict = Body(...)):
    """Fetch all commodity company data in one query."""
    try:
        tickers = request.get("tickers", [])
        if not tickers:
            return []
        placeholders = ','.join(['%s'] * len(tickers))
        results = query(f"""
            SELECT l.ticker, l.company_name, l.sector, l.current_price,
                   l.price_change_pct, l.market_cap, f.market_cap_category,
                   COALESCE(p.buy_signal, 'N/A') as buy_signal,
                   COALESCE(p.trend, 'NEUTRAL') as trend,
                   COALESCE(a.analyst_rating, 'N/A') as analyst_rating
            FROM stocks_live l
            LEFT JOIN stocks_fundamentals f ON l.ticker = f.ticker
            LEFT JOIN stocks_predictions p ON l.ticker = p.ticker
            LEFT JOIN stocks_analyst a ON l.ticker = a.ticker
            WHERE l.ticker IN ({placeholders})
            AND l.current_price IS NOT NULL AND l.last_updated >= DATE_SUB((SELECT MAX(last_updated) FROM stocks_live), INTERVAL 14 DAY)
        """, tickers)
        return results or []
    except Exception as e:
        print(f"Batch commodity error: {e}")
        return []

@app.get("/api/stocks/{ticker}/quarterly")
def get_quarterly(ticker: str):
    """The last 8 quarters' results: Yahoo's statements where the server may still read them, otherwise Nasdaq's
    (company_profile.py); each quarter's EPS from the company's SEC filings."""
    try:
        results = _quarters_from_yahoo(ticker) or _quarters_from_nasdaq(ticker)
        return _finish_quarters(ticker, results)
    except Exception as e:
        print(f"Quarterly error for {ticker}: {e}")
        return []


def _quarter_row(end, revenue=None, net_income=None, gross_profit=None, operating_income=None):
    month = int(end[5:7])
    return {"quarter": f"Q{((month - 1) // 3) + 1} {end[:4]}", "date": end, "revenue": revenue, "net_income": net_income,
            "gross_profit": gross_profit, "operating_income": operating_income, "eps_actual": None, "eps_estimate": None,
            "surprise_pct": None, "revenue_yoy": None}


def _quarters_from_nasdaq(ticker):
    t = ticker.upper()
    if not company_profile.valid(t):
        return []
    return [_quarter_row(q["period_ending"], q.get("revenue"), q.get("net_income"), q.get("gross_profit"), q.get("operating_income"))
            for q in (company_profile.financials(t, quarterly=True) or [])[:8]]


def _quarters_from_yahoo(ticker):
    try:
        t = yf.Ticker(ticker.upper())
        stmt = t.quarterly_income_stmt
        if stmt is None or stmt.empty:
            stmt = t.quarterly_financials
        if stmt is None or stmt.empty:
            return []

        # Find correct row names (yfinance changes these)
        def find_row(keys):
            for k in keys:
                for idx in stmt.index:
                    if k.lower() in str(idx).lower():
                        return str(idx)
            return None

        rev_key = find_row(['total revenue','revenue'])
        ni_key = find_row(['net income from continuing operation net minori','net income'])
        gp_key = find_row(['gross profit'])
        op_key = find_row(['operating income','ebit'])

        results = []
        for col in stmt.columns[:8]:
            try:
                year = str(col)[:4]
                month = int(str(col)[5:7]) if len(str(col)) > 6 else 1
                quarter = f"Q{((month-1)//3)+1} {year}"

                def safe(key):
                    try:
                        if key and key in stmt.index:
                            v = stmt.loc[key, col]
                            return float(v) if v is not None and str(v) != 'nan' else None
                    except: pass
                    return None

                results.append({
                    "quarter": quarter,
                    "date": str(col)[:10],
                    "revenue": safe(rev_key),
                    "net_income": safe(ni_key),
                    "gross_profit": safe(gp_key),
                    "operating_income": safe(op_key),
                    "eps_actual": None,
                    "eps_estimate": None,
                    "surprise_pct": None,
                    "revenue_yoy": None
                })
            except: continue
        return [r for r in results if r['revenue'] or r['net_income']]
    except Exception as e:
        print(f"Quarterly statements from Yahoo for {ticker} failed: {e}")
        return []


def _finish_quarters(ticker, results):
    """EPS from the SEC and the growth on the same quarter a year before, added to each quarter."""
    # EPS for each quarter from the company's SEC filings (Yahoo's earnings history refuses the server). Matched
    # to the quarter by its end date; estimates and surprise stay empty (no free source works from the server).
    try:
        sec = company_info.eps_history(ticker, count=12).get("quarters") or []
        for r in results:
            end = datetime.strptime(r["date"], "%Y-%m-%d") if r.get("date") else None
            match = next((q for q in sec if end and abs((datetime.strptime(q["end"], "%Y-%m-%d") - end).days) <= 10), None)
            if match:
                r["eps_actual"], r["eps_derived"] = match["eps"], match["derived"]
    except Exception as e:
        print(f"Quarterly EPS from the SEC for {ticker} failed: {e}")

    # YoY revenue growth
    for i in range(len(results)):
        if i + 4 < len(results) and results[i]['revenue'] and results[i+4]['revenue']:
            results[i]['revenue_yoy'] = round((results[i]['revenue'] - results[i+4]['revenue']) / abs(results[i+4]['revenue']) * 100, 1)

    return [r for r in results if r['revenue'] or r['net_income']]

@app.get("/api/stocks/{ticker}/company")
def get_company_data(ticker: str):
    """The stock window's Company section: what the company does, who owns it and its latest yearly figures.
    Yahoo's company details refuse the server, so this reads Nasdaq's public data (company_profile.py), with our own
    database for the name, sector, industry and insiders' share. Anything nobody answers is left out."""
    t = ticker.upper().strip()
    if not company_profile.valid(t):
        return agent_error(400, "That isn't a ticker.")
    out = {"ticker": t}
    try:
        rows = query("SELECT l.company_name,l.sector,l.industry,l.market_cap,sm.insider_ownership,sm.institutional_ownership "
                     "FROM stocks_live l LEFT JOIN stocks_smartmoney sm ON l.ticker=sm.ticker WHERE l.ticker=%s", [t])
    except Exception:
        rows = []
    db = rows[0] if rows else {}
    with ThreadPoolExecutor(max_workers=3) as pool:               # the three Nasdaq pages at once
        jobs = {k: pool.submit(f, t) for k, f in (("profile", company_profile.profile), ("holders", company_profile.holders),
                                                  ("financials", company_profile.financials))}
        got = {k: j.result() for k, j in jobs.items()}
    prof, own, years = got["profile"] or {}, got["holders"] or {}, got["financials"] or []

    out.update(company_name=db.get("company_name") or prof.get("company_name"), sector=db.get("sector") or prof.get("sector"),
               industry=db.get("industry") or prof.get("industry"), market_cap=db.get("market_cap"),
               description=prof.get("description"), address=prof.get("address"), phone=prof.get("phone"),
               website=prof.get("website"), ceo=prof.get("ceo"), executives=prof.get("executives") or [])

    inst = own.get("institution_pct")
    if inst is None and db.get("institutional_ownership") is not None:
        inst = float(db["institutional_ownership"])
    insider = float(db["insider_ownership"]) if db.get("insider_ownership") is not None else None
    out.update(institution_pct=inst, insider_pct=insider,
               public_float_pct=max(0.0, 1 - inst - insider) if inst is not None and insider is not None and inst + insider <= 1 else None,
               shares_outstanding=own.get("shares_outstanding"), holdings_value=own.get("holdings_value"),
               holders_count=own.get("holders_count"), positions=own.get("positions") or {},
               top_holders=own.get("top_holders") or [], holders_as_of=own.get("as_of"))

    latest = years[0] if years else {}
    out.update({k: latest.get(k) for k in ("revenue", "cost_of_revenue", "gross_profit", "operating_expenses", "operating_income",
                                          "net_income", "total_assets", "total_liabilities", "total_equity", "total_debt", "cash",
                                          "current_assets", "current_liabilities")})
    bs_years = []                                              # the Financials section's 3-year balance sheet, newest first
    for y in years[:3]:
        if y.get("total_assets") is None and y.get("total_equity") is None:
            continue
        ta, ca = y.get("total_assets"), y.get("current_assets")
        bs_years.append({"year": y["period_ending"][:4], "period_ending": y["period_ending"], "total_assets": ta, "current_assets": ca,
                         "cash": y.get("cash"), "non_current_assets": ta - ca if ta is not None and ca is not None else None,
                         "total_liabilities": y.get("total_liabilities"), "current_liabilities": y.get("current_liabilities"),
                         "total_debt": y.get("total_debt"), "total_equity": y.get("total_equity")})
    out["balance_sheet_years"] = bs_years
    out.update(fiscal_year_end=latest.get("period_ending"), financial_years=years[:4],
               has_data=bool(out["description"] or out["top_holders"] or latest))
    return out

@app.get("/api/stocks/batch")
def get_stocks_batch(tickers: str = ""):
    if not tickers:
        return []
    ticker_list = [t.strip().upper() for t in tickers.split(',') if t.strip()]
    if not ticker_list:
        return []
    try:
        conn = get_db()
        cursor = conn.cursor(dictionary=True)
        placeholders = ','.join(['%s'] * len(ticker_list))
        sql = f"SELECT ticker, company_name, current_price, price_change_pct, market_cap FROM stocks_live WHERE ticker IN ({placeholders})"
        print(f"DEBUG batch SQL: {sql}")
        print(f"DEBUG batch params: {ticker_list}")
        cursor.execute(sql, ticker_list)
        rows = cursor.fetchall()
        print(f"DEBUG batch rows: {len(rows)}")
        cursor.close()
        conn.close()
        result = []
        for row in rows:
            r = {}
            for k, v in row.items():
                if v is None:
                    r[k] = None
                elif isinstance(v, (int, float)):
                    r[k] = float(v)
                elif hasattr(v, 'isoformat'):
                    r[k] = str(v)
                else:
                    r[k] = v
            result.append(r)
        print(f"DEBUG batch result: {result[:2]}")
        return result
    except Exception as e:
        print(f"Batch error: {e}")
        return []

@app.get("/api/market/index-levels")
def get_index_levels():
    """The S&P 500, Nasdaq 100, Dow Jones and Russell 2000 today, for the cards at the top of Home and the Market tab (index_members.py)."""
    def funds():
        rows = query("SELECT ticker,current_price,price_change,price_change_pct FROM stocks_live WHERE ticker IN ('SPY','QQQ','DIA','IWM') "
                     "AND current_price IS NOT NULL")
        return {r["ticker"]: (r["current_price"], r["price_change"], r["price_change_pct"]) for r in rows}
    return {"indices": index_members.levels(yf, funds)}


@app.get("/api/market/index/{key}")
def get_index(key: str):
    """One index's stocks with today's prices, how many are up and down, and its sectors. The Russell 2000 has no list (index_members.py)."""
    key = key.lower()
    if key not in index_members.INDEXES:
        return agent_error(404, "There is no such index.")
    name, symbol, fund = index_members.INDEXES[key]

    def build():
        tickers = index_members.members(key)
        out = {"key": key, "name": name, "symbol": symbol, "as_of": index_members.AS_OF, "has_list": tickers is not None,
               "in_index": len(tickers or []), "stocks": [], "summary": index_members.summary([]), "sectors": []}
        if not tickers:
            return out
        marks = ",".join(["%s"] * len(tickers))
        rows = query(f"SELECT ticker,company_name,sector,current_price,price_change_pct,market_cap FROM stocks_live "
                     f"WHERE ticker IN ({marks}) AND current_price IS NOT NULL ORDER BY market_cap DESC", tickers)
        if not rows:                       # a database hiccup: an empty answer, which is not kept, so the next visit asks again
            return {}
        sectors = {}
        for r in rows:
            if r.get("price_change_pct") is not None:
                sectors.setdefault(r.get("sector") or "Other", []).append(r["price_change_pct"])
        out.update(stocks=rows, summary=index_members.summary(rows),
                   sectors=sorted(({"sector": k, "count": len(v), "avg_change_pct": round(sum(v) / len(v), 2)} for k, v in sectors.items()),
                                  key=lambda x: -x["count"]))
        return out
    return _shared_json(("index", key), build)


@app.get("/api/market/indices")
def get_indices():
    # Try DB first
    db_result = query("""SELECT ticker,company_name,current_price,price_change,price_change_pct,last_updated
        FROM stocks_live WHERE ticker IN ('SPY','QQQ','DIA','IWM') AND current_price IS NOT NULL AND last_updated >= DATE_SUB((SELECT MAX(last_updated) FROM stocks_live), INTERVAL 14 DAY)""")
    
    if db_result and len(db_result) >= 4:
        return db_result
    
    # Fallback: fetch live from yfinance
    indices = {
        'SPY': 'S&P 500 ETF',
        'QQQ': 'NASDAQ 100 ETF', 
        'DIA': 'Dow Jones ETF',
        'IWM': 'Russell 2000 ETF'
    }
    result = []
    for ticker, name in indices.items():
        try:
            t = yf.Ticker(ticker)
            hist = t.history(period="2d")
            if hist is not None and not hist.empty:
                price = float(hist['Close'].iloc[-1])
                prev = float(hist['Close'].iloc[-2]) if len(hist) > 1 else price
                change = price - prev
                change_pct = (change/prev*100) if prev > 0 else 0
                result.append({
                    "ticker": ticker,
                    "company_name": name,
                    "current_price": round(price, 2),
                    "price_change": round(change, 2),
                    "price_change_pct": round(change_pct, 2),
                    "last_updated": datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                })
        except:
            pass
    return result or db_result or []

@app.get("/api/market/currencies")
def get_currencies():
    """Fetch live currency exchange rates."""
    pairs = {
        "USD/GBP": "GBPUSD=X",  # invert rate
        "EUR/USD": "EURUSD=X",
        "USD/INR": "USDINR=X",
        "GBP/INR": "GBPINR=X",
        "USD/JPY": "USDJPY=X",
        "EUR/GBP": "EURGBP=X",
    }
    result = []
    for name, ticker in pairs.items():
        try:
            t = yf.Ticker(ticker)
            hist = t.history(period="2d")
            if hist is not None and not hist.empty:
                latest = float(hist['Close'].iloc[-1])
                prev = float(hist['Close'].iloc[-2]) if len(hist) > 1 else latest
                # Invert rate for USD/GBP (GBPUSD=X gives GBP per USD, we want USD per GBP)
                if name == "USD/GBP":
                    latest = round(1/latest, 4) if latest else latest
                    prev = round(1/prev, 4) if prev else prev
                change_pct = ((latest - prev) / prev * 100) if prev > 0 else 0
                result.append({"pair": name, "ticker": ticker, "rate": round(latest, 4), "change_pct": round(change_pct, 4)})
        except:
            result.append({"pair": name, "ticker": ticker, "rate": None, "change_pct": None})
    return result

# ── Commodity prices (Commodities tab and the Home tab) ──
# About 100 of them. Asking Yahoo one by one took 30 seconds to over a minute per page view, so now:
#   - all of them are fetched in ONE batch request (a few seconds), any it misses are asked for separately, in parallel;
#   - the answer is kept for COMMODITY_TTL seconds, so everyone opening the page meanwhile gets it at once;
#   - once it is older than that, people still get the kept prices at once while new ones load in the background;
#   - the first fetch starts when the server starts, so the first visitor doesn't wait for it either.
COMMODITIES = [
    # -- PRECIOUS METALS --
    {"ticker": "GC=F",  "name": "Gold",              "category": "precious_metals"},
    {"ticker": "SI=F",  "name": "Silver",             "category": "precious_metals"},
    {"ticker": "PL=F",  "name": "Platinum",           "category": "precious_metals"},
    {"ticker": "PA=F",  "name": "Palladium",          "category": "precious_metals"},
    {"ticker": "MGC=F", "name": "Micro Gold",         "category": "precious_metals"},
    {"ticker": "SIL=F", "name": "Micro Silver",       "category": "precious_metals"},
    # -- INDUSTRIAL METALS --
    {"ticker": "HG=F",  "name": "Copper",             "category": "metals"},
    {"ticker": "ALI=F", "name": "Aluminium",          "category": "metals"},
    {"ticker": "ZN=F",  "name": "Zinc",               "category": "metals"},
    {"ticker": "PB=F",  "name": "Lead",               "category": "metals"},
    {"ticker": "NI=F",  "name": "Nickel",             "category": "metals"},
    {"ticker": "TIN=F", "name": "Tin",                "category": "metals"},
    {"ticker": "STEEL", "name": "Steel",              "category": "metals"},
    {"ticker": "IRN=F", "name": "Iron Ore",           "category": "metals"},
    # -- ENERGY --
    {"ticker": "CL=F",  "name": "Crude Oil (WTI)",    "category": "energy"},
    {"ticker": "BZ=F",  "name": "Brent Crude",        "category": "energy"},
    {"ticker": "NG=F",  "name": "Natural Gas",        "category": "energy"},
    {"ticker": "RB=F",  "name": "Gasoline (RBOB)",    "category": "energy"},
    {"ticker": "HO=F",  "name": "Heating Oil",        "category": "energy"},
    {"ticker": "QM=F",  "name": "E-mini Crude Oil",   "category": "energy"},
    {"ticker": "NG=F",  "name": "Henry Hub Gas",      "category": "energy"},
    {"ticker": "TTF=F", "name": "EU Natural Gas",     "category": "energy"},
    {"ticker": "XRB=F", "name": "RBOB Gasoline",      "category": "energy"},
    # -- AGRICULTURE  GRAINS --
    {"ticker": "ZC=F",  "name": "Corn",               "category": "agriculture"},
    {"ticker": "ZW=F",  "name": "Wheat",              "category": "agriculture"},
    {"ticker": "ZS=F",  "name": "Soybeans",           "category": "agriculture"},
    {"ticker": "ZM=F",  "name": "Soybean Meal",       "category": "agriculture"},
    {"ticker": "ZL=F",  "name": "Soybean Oil",        "category": "agriculture"},
    {"ticker": "ZR=F",  "name": "Rough Rice",         "category": "agriculture"},
    {"ticker": "ZO=F",  "name": "Oats",               "category": "agriculture"},
    {"ticker": "KE=F",  "name": "Hard Red Wheat",     "category": "agriculture"},
    {"ticker": "MWE=F", "name": "Spring Wheat",       "category": "agriculture"},
    # -- AGRICULTURE  SOFT COMMODITIES --
    {"ticker": "KC=F",  "name": "Coffee (Arabica)",   "category": "softs"},
    {"ticker": "SB=F",  "name": "Sugar No. 11",       "category": "softs"},
    {"ticker": "CT=F",  "name": "Cotton",             "category": "softs"},
    {"ticker": "CC=F",  "name": "Cocoa",              "category": "softs"},
    {"ticker": "OJ=F",  "name": "Orange Juice",       "category": "softs"},
    {"ticker": "LBS=F", "name": "Lumber",             "category": "softs"},
    {"ticker": "RC=F",  "name": "Coffee (Robusta)",   "category": "softs"},
    {"ticker": "RS=F",  "name": "Canola",             "category": "softs"},
    # -- LIVESTOCK --
    {"ticker": "LE=F",  "name": "Live Cattle",        "category": "livestock"},
    {"ticker": "GF=F",  "name": "Feeder Cattle",      "category": "livestock"},
    {"ticker": "HE=F",  "name": "Lean Hogs",          "category": "livestock"},
    {"ticker": "DA=F",  "name": "Class III Milk",     "category": "livestock"},
    # -- CRYPTO --
    {"ticker": "BTC=F", "name": "Bitcoin Futures",    "category": "crypto"},
    {"ticker": "ETH=F", "name": "Ethereum Futures",   "category": "crypto"},
    {"ticker": "MBT=F", "name": "Micro Bitcoin",      "category": "crypto"},
    {"ticker": "MET=F", "name": "Micro Ether",        "category": "crypto"},
    # -- ENERGY  CLEAN/RENEWABLES (ETF proxies) --
    {"ticker": "UNG",   "name": "Natural Gas ETF",    "category": "clean_energy"},
    {"ticker": "URA",   "name": "Uranium ETF",        "category": "clean_energy"},
    {"ticker": "ICLN",  "name": "Clean Energy ETF",   "category": "clean_energy"},
    {"ticker": "FSLR",  "name": "Solar (First Solar)","category": "clean_energy"},
    {"ticker": "PLUG",  "name": "Hydrogen (Plug Power)","category": "clean_energy"},
    {"ticker": "LIT",   "name": "Lithium ETF",        "category": "clean_energy"},
    {"ticker": "REMX",  "name": "Rare Earth ETF",     "category": "clean_energy"},
    # -- INDICES (commodity related) --
    {"ticker": "DJP",   "name": "Bloomberg Commodity","category": "indices"},
    {"ticker": "GSG",   "name": "S&P GSCI Commodity", "category": "indices"},
    {"ticker": "PDBC",  "name": "Commodity Index ETF","category": "indices"},
    {"ticker": "DBC",   "name": "DB Commodity ETF",   "category": "indices"},
    {"ticker": "COMT",  "name": "iShares Commodity",  "category": "indices"},
    # -- AGRICULTURE  FERTILIZERS --
    {"ticker": "MOS",   "name": "Mosaic (Fertilizer)","category": "agriculture"},
    {"ticker": "NTR",   "name": "Nutrien (Potash)",   "category": "agriculture"},
    {"ticker": "CF",    "name": "CF Industries (N)",  "category": "agriculture"},
    {"ticker": "IPI",   "name": "Intrepid Potash",    "category": "agriculture"},
    # -- WATER --
    {"ticker": "PHO",   "name": "Water ETF",          "category": "water"},
    {"ticker": "AWK",   "name": "American Water Works","category": "water"},
    {"ticker": "XYL",   "name": "Xylem (Water Tech)", "category": "water"},
    {"ticker": "WTRG",  "name": "Essential Utilities","category": "water"},
    {"ticker": "WM",    "name": "Waste Management",   "category": "water"},
    # -- TIMBER & PAPER --
    {"ticker": "LBS=F", "name": "Lumber Futures",     "category": "timber"},
    {"ticker": "WOOD",  "name": "Timber ETF",         "category": "timber"},
    {"ticker": "PCH",   "name": "PotlatchDeltic",     "category": "timber"},
    {"ticker": "RYN",   "name": "Rayonier (Timber)",  "category": "timber"},
    {"ticker": "WY",    "name": "Weyerhaeuser",        "category": "timber"},
    # -- SHIPPING & FREIGHT --
    {"ticker": "BDRY",  "name": "Dry Bulk Shipping",  "category": "shipping"},
    {"ticker": "ZIM",   "name": "ZIM Shipping",        "category": "shipping"},
    {"ticker": "SBLK",  "name": "Star Bulk Carriers", "category": "shipping"},
    {"ticker": "GOGL",  "name": "Golden Ocean Group", "category": "shipping"},
    {"ticker": "DHT",   "name": "DHT Holdings",        "category": "shipping"},
    # -- CARBON & SUSTAINABILITY --
    {"ticker": "KRBN",  "name": "Carbon Credits ETF", "category": "carbon"},
    {"ticker": "KCCA",  "name": "California Carbon",  "category": "carbon"},
    {"ticker": "NETZ",  "name": "Net Zero ETF",        "category": "carbon"},
    {"ticker": "SMOG",  "name": "Clean Cars ETF",      "category": "carbon"},
    # -- PHYSICAL AI & ROBOTICS --
    {"ticker": "BOTZ",  "name": "Robotics & AI ETF",  "category": "physical_ai"},
    {"ticker": "ROBO",  "name": "Robo Global ETF",    "category": "physical_ai"},
    {"ticker": "IRBO",  "name": "iShares Robotics",   "category": "physical_ai"},
    {"ticker": "ARKQ",  "name": "ARK Autonomous ETF", "category": "physical_ai"},
    {"ticker": "ISRG",  "name": "Intuitive Surgical", "category": "physical_ai"},
    {"ticker": "ABB",   "name": "ABB Robotics",        "category": "physical_ai"},
    {"ticker": "TER",   "name": "Teradyne (Robots)",  "category": "physical_ai"},
    {"ticker": "CGNX",  "name": "Cognex (Machine Vision)","category": "physical_ai"},
    # -- FOOD & BEVERAGE --
    {"ticker": "CORN",  "name": "Corn ETF",            "category": "food"},
    {"ticker": "WEAT",  "name": "Wheat ETF",           "category": "food"},
    {"ticker": "SOYB",  "name": "Soybean ETF",         "category": "food"},
    {"ticker": "CANE",  "name": "Sugar ETF",           "category": "food"},
    {"ticker": "JO",    "name": "Coffee ETF",          "category": "food"},
    {"ticker": "NIB",   "name": "Cocoa ETF",           "category": "food"},
    {"ticker": "BAL",   "name": "Cotton ETF",          "category": "food"},
]
COMMODITY_TTL = 120                  # seconds the prices are kept before a background refresh
COMMODITY_RETRY = 30                 # after a failed fetch, try again this soon
_com_cache = {"data": None, "at": 0.0, "ok": False}
_com_lock = threading.Lock()          # guards _com_cache and _com_refreshing
_com_fetch_lock = threading.Lock()    # only one fetch from Yahoo at a time
_com_refreshing = [False]


def _com_row(com, closes):
    """One commodity as the page expects it, from its recent daily closing prices (oldest first)."""
    closes = [float(x) for x in closes if x is not None and x == x]       # drop missing values (NaN)
    if not closes:
        return None
    latest = closes[-1]
    prev = closes[-2] if len(closes) > 1 else latest
    change = latest - prev
    return {"ticker": com["ticker"], "name": com["name"], "category": com["category"], "price": round(latest, 2),
            "change": round(change, 2), "change_pct": round(change / prev * 100, 2) if prev > 0 else 0,
            "updated": datetime.now().strftime("%H:%M")}


def _com_empty(com):
    return {"ticker": com["ticker"], "name": com["name"], "category": com["category"], "price": None, "change": None,
            "change_pct": None, "updated": "--"}


def _com_closes_from_batch(df, ticker):
    """The Close column for one ticker out of a yf.download() table, whichever way round its columns are."""
    try:
        cols = df.columns
        if getattr(cols, "nlevels", 1) < 2:
            return list(df["Close"]) if "Close" in cols else []
        if ticker in cols.get_level_values(0):
            return list(df[ticker]["Close"])
        if ticker in cols.get_level_values(1):
            return list(df.xs(ticker, axis=1, level=1)["Close"])
    except Exception:                                           # noqa: BLE001 - treated as missing, asked for separately
        pass
    return []


def _com_one(com):
    """The old way, for a ticker the batch didn't return."""
    try:
        hist = yf.Ticker(com["ticker"]).history(period="5d")
        if hist is not None and not hist.empty:
            return _com_row(com, list(hist["Close"]))
    except Exception:                                           # noqa: BLE001
        pass
    return None


def _fetch_commodities():
    """Every commodity, in the listed order. Never raises: a price that can't be had is None."""
    from concurrent.futures import ThreadPoolExecutor
    tickers = list(dict.fromkeys(c["ticker"] for c in COMMODITIES))
    rows = {}
    try:
        df = yf.download(tickers, period="5d", interval="1d", group_by="ticker", threads=True, progress=False, auto_adjust=False)
        if df is not None and not df.empty:
            for com in COMMODITIES:
                if com["ticker"] not in rows:
                    row = _com_row(com, _com_closes_from_batch(df, com["ticker"]))
                    if row:
                        rows[com["ticker"]] = row
    except Exception:                                           # noqa: BLE001 - fall back to asking one by one
        log.exception("Batch download of commodity prices failed")
    missing = [c for c in {c["ticker"]: c for c in COMMODITIES}.values() if c["ticker"] not in rows]
    if missing:
        with ThreadPoolExecutor(max_workers=12) as pool:
            for com, row in zip(missing, pool.map(_com_one, missing)):
                if row:
                    rows[com["ticker"]] = row
    # Keep each entry's own name (one ticker can be listed twice under two names)
    return [({**rows[c["ticker"]], "name": c["name"], "category": c["category"]} if c["ticker"] in rows else _com_empty(c)) for c in COMMODITIES]


def _store_new_commodities():
    """Fetch and keep new prices (call with _com_fetch_lock held). If nothing at all came back (Yahoo down), the
    prices kept before stay and another try is made after COMMODITY_RETRY seconds."""
    data = _fetch_commodities()
    ok = any(r["price"] is not None for r in data)
    with _com_lock:
        if ok or not _com_cache["data"]:
            _com_cache.update(data=data, ok=ok)
        _com_cache["at"] = time.time() if ok else time.time() - COMMODITY_TTL + COMMODITY_RETRY


def _refresh_commodities():
    """The background refresh."""
    try:
        with _com_fetch_lock:
            _store_new_commodities()
    except Exception:                                           # noqa: BLE001 - tried again on a later visit
        log.exception("Refreshing commodity prices failed")
    finally:
        with _com_lock:
            _com_refreshing[0] = False


def _refresh_commodities_soon():
    """Start a background refresh unless one is already running."""
    with _com_lock:
        if _com_refreshing[0]:
            return
        _com_refreshing[0] = True
    threading.Thread(target=_refresh_commodities, daemon=True, name="commodities").start()


@app.on_event("startup")
def _warm_commodities():
    """Fetch the prices as the server starts, so the first visitor gets them at once."""
    if os.getenv("AYM_NO_WARMUP", "").lower() not in ("1", "true", "yes"):
        _refresh_commodities_soon()


@app.get("/api/market/commodities")
def get_commodities():
    """Live commodity prices, about 100 across all categories (see the notes above COMMODITIES)."""
    with _com_lock:
        data, age = _com_cache["data"], time.time() - _com_cache["at"]
    if data is not None:
        if age >= COMMODITY_TTL:
            _refresh_commodities_soon()                 # this visitor still gets the kept prices straight away
        return data
    # Nothing kept yet (the very first request): wait for the fetch. If the start-up fetch is already running, this
    # waits for it and uses its answer instead of asking Yahoo a second time.
    with _com_fetch_lock:
        with _com_lock:
            have = _com_cache["data"] is not None
        if not have:
            _store_new_commodities()
    with _com_lock:
        return _com_cache["data"] or [_com_empty(c) for c in COMMODITIES]

@app.get("/api/market/macro")
def get_macro():
    """Fetch macro economic indicators."""
    indicators = [
        {"ticker": "^VIX", "name": "VIX Fear Index"},
        {"ticker": "DX-Y.NYB", "name": "Dollar Index"},
        {"ticker": "^TNX", "name": "10Y Treasury Yield"},
        {"ticker": "GC=F", "name": "Gold"},
    ]
    result = []
    for ind in indicators:
        try:
            t = yf.Ticker(ind["ticker"])
            hist = t.history(period="2d")
            if hist is not None and not hist.empty:
                latest = float(hist['Close'].iloc[-1])
                prev = float(hist['Close'].iloc[-2]) if len(hist) > 1 else latest
                change_pct = ((latest - prev) / prev * 100) if prev > 0 else 0
                result.append({
                    "ticker": ind["ticker"],
                    "name": ind["name"],
                    "price": round(latest, 2),
                    "change_pct": round(change_pct, 2)
                })
        except:
            result.append({"ticker": ind["ticker"], "name": ind["name"], "price": None, "change_pct": None})
    return result

@app.get("/api/market/sentiment")
def get_sentiment():
    r = query("""
        SELECT ROUND(AVG(t.rsi_14),2) as avg_rsi, ROUND(AVG(l.price_change_pct),2) as avg_change,
               SUM(CASE WHEN l.price_change_pct>0 THEN 1 ELSE 0 END) as gainers,
               SUM(CASE WHEN l.price_change_pct<0 THEN 1 ELSE 0 END) as losers,
               COUNT(*) as total
        FROM stocks_live l LEFT JOIN stocks_technicals t ON l.ticker=t.ticker
        WHERE l.price_change_pct IS NOT NULL AND l.current_price IS NOT NULL AND l.last_updated >= DATE_SUB((SELECT MAX(last_updated) FROM stocks_live), INTERVAL 14 DAY)
        AND (l.sector!='Indices' OR l.sector IS NULL)
    """)
    if not r or not r[0]: return {"score":50,"label":"Neutral","avg_rsi":None,"avg_change":None}
    d = r[0]
    def f(v):
        try: return float(v) if v is not None else None
        except: return None
    avg_rsi=f(d["avg_rsi"]); avg_change=f(d["avg_change"])
    gainers=f(d["gainers"]) or 0; total=f(d["total"]) or 1
    score=50.0
    if avg_rsi: score+=(avg_rsi-50)*0.30
    if total and gainers: score+=((gainers/total)*100-50)*0.40
    if avg_change: score+=min(max(avg_change*5,-15),15)
    score=round(max(0,min(100,score)),1)
    if score>=75: label="Extreme Greed"
    elif score>=60: label="Greed"
    elif score>=45: label="Neutral"
    elif score>=30: label="Fear"
    else: label="Extreme Fear"
    return {"score":score,"label":label,"avg_rsi":avg_rsi,"avg_change":avg_change,
            "gainers":int(gainers),"losers":int(f(d["losers"]) or 0),"total":int(total)}

@app.get("/api/market/pe-vs-growth")
def get_pe():
    return query("""
        SELECT l.ticker,l.company_name,l.sector,f.pe_ratio,l.market_cap,l.price_change_pct,a.analyst_rating
        FROM stocks_fundamentals f JOIN stocks_live l ON f.ticker=l.ticker
        LEFT JOIN stocks_analyst a ON f.ticker=a.ticker
        WHERE f.pe_ratio IS NOT NULL AND f.pe_ratio>0 AND f.pe_ratio<200
        AND l.market_cap>1000000000 AND l.current_price IS NOT NULL AND l.last_updated >= DATE_SUB((SELECT MAX(last_updated) FROM stocks_live), INTERVAL 14 DAY)
        AND (l.sector!='Indices' OR l.sector IS NULL)
        ORDER BY l.market_cap DESC LIMIT 300
    """)

@app.get("/api/market/rsi-distribution")
def get_rsi():
    return query("""
        SELECT CASE
            WHEN rsi_14<20 THEN 'Extremely Oversold (<20)'
            WHEN rsi_14<30 THEN 'Oversold (20-30)'
            WHEN rsi_14<40 THEN 'Below Neutral (30-40)'
            WHEN rsi_14<50 THEN 'Slightly Below (40-50)'
            WHEN rsi_14<60 THEN 'Slightly Above (50-60)'
            WHEN rsi_14<70 THEN 'Above Neutral (60-70)'
            WHEN rsi_14<80 THEN 'Overbought (70-80)'
            ELSE 'Extreme Overbought (>80)' END as rsi_zone,
            COUNT(*) as stock_count
        FROM stocks_technicals WHERE rsi_14 IS NOT NULL
        GROUP BY rsi_zone ORDER BY MIN(rsi_14)
    """)

@app.get("/api/market/volume-by-sector")
def get_vol_sec():
    return query("""SELECT sector,SUM(volume) as total_volume,COUNT(*) as stock_count
        FROM stocks_live WHERE volume IS NOT NULL AND sector IS NOT NULL AND sector!='Indices'
        AND current_price IS NOT NULL AND last_updated >= DATE_SUB((SELECT MAX(last_updated) FROM stocks_live), INTERVAL 14 DAY) GROUP BY sector ORDER BY total_volume DESC""")

@app.get("/api/market/most-volatile")
def get_volatile(limit: int=12):
    return query("""
        SELECT l.ticker,l.company_name,l.sector,l.current_price,l.price_change_pct,t.volatility,t.beta,a.analyst_rating
        FROM stocks_technicals t JOIN stocks_live l ON t.ticker=l.ticker
        LEFT JOIN stocks_analyst a ON t.ticker=a.ticker
        WHERE t.volatility IS NOT NULL AND l.current_price IS NOT NULL AND l.last_updated >= DATE_SUB((SELECT MAX(last_updated) FROM stocks_live), INTERVAL 14 DAY)
        AND (l.sector!='Indices' OR l.sector IS NULL) ORDER BY t.volatility DESC LIMIT %s
    """, [limit])

@app.get("/api/market/dividend-leaders")
def get_divs(limit: int=12):
    return query("""
        SELECT l.ticker,l.company_name,l.sector,l.current_price,l.price_change_pct,d.dividend_yield,d.dividend_rate,a.analyst_rating
        FROM stocks_dividends d JOIN stocks_live l ON d.ticker=l.ticker
        LEFT JOIN stocks_analyst a ON d.ticker=a.ticker
        WHERE d.dividend_yield IS NOT NULL AND d.dividend_yield>0 AND d.dividend_yield<50
        AND l.current_price IS NOT NULL AND l.last_updated >= DATE_SUB((SELECT MAX(last_updated) FROM stocks_live), INTERVAL 14 DAY) AND (l.sector!='Indices' OR l.sector IS NULL)
        ORDER BY d.dividend_yield DESC LIMIT %s
    """, [limit])

@app.get("/api/market/52week-proximity")
def get_52w(limit: int=15):
    return query("""
        SELECT ticker,company_name,sector,current_price,week_52_high,week_52_low,
               ROUND((week_52_high-current_price)/NULLIF(week_52_high,0)*100,1) as distance_from_high_pct,
               price_change_pct
        FROM stocks_live WHERE week_52_high IS NOT NULL AND week_52_low IS NOT NULL
        AND current_price IS NOT NULL AND last_updated >= DATE_SUB((SELECT MAX(last_updated) FROM stocks_live), INTERVAL 14 DAY) AND market_cap>5000000000
        AND (sector!='Indices' OR sector IS NULL) ORDER BY market_cap DESC LIMIT %s
    """, [limit])

@app.get("/api/market/breadth")
def get_breadth():
    return query("""
        SELECT l.sector,COUNT(*) as total,
               SUM(CASE WHEN l.current_price>t.ma_50 THEN 1 ELSE 0 END) as above_ma50,
               SUM(CASE WHEN l.current_price<=t.ma_50 THEN 1 ELSE 0 END) as below_ma50
        FROM stocks_live l JOIN stocks_technicals t ON l.ticker=t.ticker
        WHERE t.ma_50 IS NOT NULL AND l.current_price IS NOT NULL AND l.last_updated >= DATE_SUB((SELECT MAX(last_updated) FROM stocks_live), INTERVAL 14 DAY)
        AND l.sector IS NOT NULL AND l.sector!='Indices'
        GROUP BY l.sector ORDER BY above_ma50 DESC
    """)

@app.get("/api/market/volume-spikes")
def get_vspikes(limit: int=12):
    return query("""
        SELECT ticker,company_name,sector,current_price,price_change_pct,
               volume,avg_volume,ROUND(volume/NULLIF(avg_volume,0),2) as volume_ratio
        FROM stocks_live WHERE volume IS NOT NULL AND avg_volume IS NOT NULL AND avg_volume>0
        AND current_price IS NOT NULL AND last_updated >= DATE_SUB((SELECT MAX(last_updated) FROM stocks_live), INTERVAL 14 DAY) AND (sector!='Indices' OR sector IS NULL)
        AND volume>avg_volume*1.5 ORDER BY volume_ratio DESC LIMIT %s
    """, [limit])

# ======================================================
# ANALYST
# ======================================================
@app.get("/api/analyst/consensus")
def get_consensus(sector: Optional[str]=None, rating: Optional[str]=None, limit: int=1000):
    sql = """
        SELECT l.ticker,l.company_name,l.sector,l.industry,l.current_price,l.price_change_pct,
               l.market_cap,l.week_52_high,l.week_52_low,
               a.analyst_rating,a.target_price,a.num_analysts,a.upside_pct,
               t.rsi_14,t.beta,t.volatility,t.ma_50,t.ma_200,t.macd,
               f.pe_ratio,f.eps,f.profit_margin,f.roe,d.dividend_yield
        FROM stocks_analyst a JOIN stocks_live l ON a.ticker=l.ticker
        LEFT JOIN stocks_technicals t ON a.ticker=t.ticker
        LEFT JOIN stocks_fundamentals f ON a.ticker=f.ticker
        LEFT JOIN stocks_dividends d ON a.ticker=d.ticker
        WHERE a.analyst_rating IS NOT NULL AND a.num_analysts IS NOT NULL AND a.num_analysts>0
        AND l.current_price IS NOT NULL AND l.last_updated >= DATE_SUB((SELECT MAX(last_updated) FROM stocks_live), INTERVAL 14 DAY) AND a.target_price IS NOT NULL
        AND (l.sector!='Indices' OR l.sector IS NULL)
    """
    params=[]
    if sector: sql+=" AND l.sector=%s"; params.append(sector)
    if rating: sql+=" AND a.analyst_rating=%s"; params.append(rating)
    sql+=" ORDER BY a.num_analysts DESC,l.market_cap DESC LIMIT %s"; params.append(limit)
    return query(sql,params)

@app.get("/api/analyst/sectors")
def get_analyst_sectors():
    return query("""
        SELECT l.sector,COUNT(*) as total_covered,
               SUM(CASE WHEN a.analyst_rating IN ('strong_buy','buy') THEN 1 ELSE 0 END) as buy_count,
               SUM(CASE WHEN a.analyst_rating='hold' THEN 1 ELSE 0 END) as hold_count,
               SUM(CASE WHEN a.analyst_rating IN ('sell','strong_sell') THEN 1 ELSE 0 END) as sell_count,
               ROUND(AVG(a.upside_pct),1) as avg_upside_pct
        FROM stocks_analyst a JOIN stocks_live l ON a.ticker=l.ticker
        WHERE a.analyst_rating IS NOT NULL AND a.num_analysts>0 AND l.current_price IS NOT NULL AND l.last_updated >= DATE_SUB((SELECT MAX(last_updated) FROM stocks_live), INTERVAL 14 DAY)
        AND (l.sector!='Indices' OR l.sector IS NULL)
        GROUP BY l.sector ORDER BY avg_upside_pct DESC
    """)

# ======================================================
# PREDICTIONS
# ======================================================
@app.get("/api/ai-predictions")
def get_predictions(sector: Optional[str]=None, limit: int=1000):
    sql = """
        SELECT p.ticker,p.buy_signal,p.trend,p.momentum_score,p.risk_level,
               p.confidence_pct,p.model_used,p.target_1w,p.target_1m,p.target_3m,
               p.prob_up_1w,p.prob_up_1m,p.prob_up_3m,p.upper_1m,p.lower_1m,p.last_updated,
               p.run_date,p.actual_1w,p.actual_1w_date,p.direction_correct_1w,
               l.company_name,l.sector,l.current_price,l.price_change_pct,l.market_cap,
               a.analyst_rating,a.target_price,a.upside_pct
        FROM stocks_predictions p
        JOIN stocks_live l ON p.ticker=l.ticker
        LEFT JOIN stocks_analyst a ON p.ticker=a.ticker
        WHERE l.current_price IS NOT NULL AND l.last_updated >= DATE_SUB((SELECT MAX(last_updated) FROM stocks_live), INTERVAL 14 DAY) AND p.target_1m IS NOT NULL
        AND (l.sector!='Indices' OR l.sector IS NULL)
    """
    params=[]
    if sector: sql+=" AND l.sector=%s"; params.append(sector)
    sql+=" ORDER BY p.confidence_pct DESC,l.market_cap DESC LIMIT %s"; params.append(limit)
    return query(sql,params)

@app.get("/api/predictions/top")
def get_top_predictions(limit: int = 5):
    """
    The model's best stocks for the next 3 months (the Market tab's Top 5 table).
    Ranked by expected gain x chance of going up, so a likely +15% beats an unlikely +40%.
    Only stocks with a prediction from the latest run, a Buy / Strong Buy signal, a market cap of at
    least $2B and normal daily volume of at least 300K shares (no tiny or rarely traded stocks).
    """
    limit = max(1, min(int(limit or 5), 20))
    rows = query("""
        SELECT p.ticker, p.buy_signal, p.target_3m, p.prob_up_3m, p.run_date,
               l.company_name, l.current_price, l.market_cap, l.avg_volume, l.volume
        FROM stocks_predictions p
        JOIN stocks_live l ON p.ticker = l.ticker
        WHERE l.current_price IS NOT NULL AND l.current_price > 0 AND p.target_3m IS NOT NULL
          AND l.last_updated >= DATE_SUB((SELECT MAX(last_updated) FROM stocks_live), INTERVAL 14 DAY)
          AND p.run_date >= DATE_SUB((SELECT MAX(run_date) FROM stocks_predictions), INTERVAL 10 DAY)
          AND UPPER(p.buy_signal) IN ('BUY', 'STRONG BUY')
          AND (l.sector != 'Indices' OR l.sector IS NULL)
          AND p.ticker NOT LIKE '%%=F' AND p.ticker NOT LIKE '^%%'
          AND l.market_cap >= 2000000000
          AND COALESCE(l.avg_volume, l.volume, 0) >= 300000
    """) or []
    out = []
    for r in rows:
        try:
            price, target = float(r["current_price"]), float(r["target_3m"])
        except (TypeError, ValueError):
            continue
        upside = (target / price - 1) * 100
        prob = r.get("prob_up_3m")
        prob = float(prob) if prob is not None else None
        if upside <= 0 or (prob is not None and prob < 50):
            continue
        out.append({
            "ticker": r["ticker"], "company_name": r.get("company_name"),
            "price": round(price, 2), "target_3m": round(target, 2), "upside_pct": round(upside, 2),
            "prob_up_3m": round(prob, 1) if prob is not None else None,
            "signal": r.get("buy_signal"), "run_date": r.get("run_date"),
            "_score": upside * ((prob if prob is not None else 50) / 100),
        })
    out.sort(key=lambda x: x["_score"], reverse=True)
    for x in out:
        x.pop("_score", None)
    return out[:limit]


@app.get("/api/ai-predictions/{ticker}")
def get_prediction(ticker: str):
    r = query("""
        SELECT p.*,l.company_name,l.sector,l.current_price as live_price,l.price_change_pct,l.market_cap,
               a.analyst_rating,a.target_price as analyst_target,a.num_analysts,a.upside_pct
        FROM stocks_predictions p
        JOIN stocks_live l ON p.ticker=l.ticker
        LEFT JOIN stocks_analyst a ON p.ticker=a.ticker
        WHERE p.ticker=%s
    """, [ticker.upper()])
    if not r: return {}
    d = r[0]
    for field in ['key_factors','price_history','predicted_path','sentiment_json']:
        if d.get(field) and isinstance(d[field],str):
            try: d[field]=json.loads(d[field])
            except: d[field]=[]
    # Outcome of the most recent prediction that has been scored (the current one is still pending)
    try:
        o = query("""SELECT run_date, price_at_run, target_1w, actual_price, eval_date, direction_correct
                     FROM stocks_prediction_log WHERE ticker=%s AND eval_date IS NOT NULL
                     ORDER BY run_date DESC LIMIT 1""", [ticker.upper()])
        d['last_outcome'] = o[0] if o else None
    except Exception:
        d['last_outcome'] = None  # log table not created yet (run predict.py once)
    return d

# ======================================================
# EARNINGS
# ======================================================
@app.get("/api/earnings/calendar")
def get_earnings(limit: int=500):
    return _shared_json(("earnings", limit), lambda: query("""
        SELECT e.ticker,l.company_name,l.sector,e.next_earnings_date,
               e.eps_estimate,e.eps_actual,e.earnings_surprise_pct,
               l.current_price,l.price_change_pct,l.market_cap
        FROM stocks_earnings e JOIN stocks_live l ON e.ticker=l.ticker
        WHERE l.current_price IS NOT NULL AND l.last_updated >= DATE_SUB((SELECT MAX(last_updated) FROM stocks_live), INTERVAL 14 DAY)
        AND (l.sector!='Indices' OR l.sector IS NULL)
        AND (e.next_earnings_date IS NOT NULL OR e.eps_actual IS NOT NULL)
        ORDER BY e.next_earnings_date IS NULL,                          -- stocks with no date go last
                 e.next_earnings_date < CURDATE(),                      -- upcoming (today on) first, then ones already reported
                 CASE WHEN e.next_earnings_date >= CURDATE() THEN e.next_earnings_date END ASC,   -- upcoming: soonest first
                 e.next_earnings_date DESC,                             -- reported: newest first
                 l.market_cap DESC LIMIT %s
    """, [limit]))

def _json_safe(v):
    """NaN and infinity are not valid JSON (Yahoo sends them for some stocks): turn them into None."""
    if isinstance(v, float):
        return v if v == v and v not in (float("inf"), float("-inf")) else None
    if isinstance(v, dict):
        return {k: _json_safe(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_json_safe(x) for x in v]
    return v


@app.get("/api/earnings/{ticker}")
def get_stock_earnings(ticker: str):
    return _json_safe(_stock_earnings(ticker))


def _stock_earnings(ticker: str):
    """The Earnings tab. Yahoo refuses these requests from the server (Nov 2026), so nothing here asks Yahoo live:
      * next earnings date, EPS estimate and EPS actual (last 12 months): from stocks_earnings, which the Monday earnings
        job fills for every stock (fetch_earnings.py);
      * earnings per share for each recent quarter: from the company's own SEC filings (company_info.eps_history).
    Analysts' estimates for each past quarter (beat or miss) have no free source that works from the server."""
    from datetime import date
    t = ticker.upper().strip()[:20]
    out = {"ticker": t, "next_earnings_date": None, "date_passed": False, "eps_estimate": None, "eps_actual": None,
           "updated": None, "history": [], "eps_history": [], "eps_found": None}
    try:
        rows = query("SELECT next_earnings_date, eps_estimate, eps_actual, last_updated FROM stocks_earnings WHERE ticker = %s", [t])
    except Exception as e:
        print(f"Earnings for {t} from the database failed: {e}")
        rows = []
    if rows:
        r = rows[0]
        try:                                                   # query() gives dates as text
            when = date.fromisoformat(str(r.get("next_earnings_date") or "")[:10])
        except ValueError:
            when = None
        out.update(next_earnings_date=when.isoformat() if when else None,
                   date_passed=bool(when and when < date.today()),
                   eps_estimate=r.get("eps_estimate"), eps_actual=r.get("eps_actual"),
                   updated=str(r.get("last_updated"))[:10] if r.get("last_updated") else None)
    eps = company_info.eps_history(t)
    out.update(eps_history=eps.get("quarters") or [], eps_found=eps.get("found"))
    if eps.get("error"):
        out["eps_error"] = eps["error"]
    return out

# ======================================================
# NEWS
# ======================================================
def _fetch_news(ticker, count=10):
    """Live news for a ticker: yfinance + Yahoo Finance RSS + Google News, merged and cached."""
    try:
        t = ticker.upper()
        return _nu_cached(f"stock:{t}:{count}", lambda: _build_stock_news(t, count))
    except Exception as e:
        print(f"Stock news error for {ticker}: {e}")
        return []

@app.get("/api/news/market")
def get_market_news():
    all_news=[]; seen=set()
    for sym in ["SPY","AAPL","MSFT","NVDA","GOOGL","AMZN","TSLA","JPM","META"]:
        for a in _fetch_news(sym,5):
            if a['title'] not in seen:
                seen.add(a['title']); all_news.append(a)
    all_news.sort(key=lambda x: x.get('published') or 0, reverse=True)
    return all_news[:15]

# === LIVE NEWS (start) ===
# World news from RSS feeds (Market page) and per-stock news (stock popup).
# Feeds are fetched in parallel and cached for a few minutes so pages load fast.
import urllib.request as _nu_req
import xml.etree.ElementTree as _nu_ET
import email.utils as _nu_email
import html as _nu_html
import re as _nu_re
import threading as _nu_threading
import time as _nu_time
from concurrent.futures import ThreadPoolExecutor as _NuPool

WORLD_NEWS_SOURCES = [
    # Markets & Economy
    {"url": "https://www.cnbc.com/id/20910258/device/rss/rss.html",  "source": "CNBC Economy", "category": "economy"},
    {"url": "https://www.cnbc.com/id/100727362/device/rss/rss.html", "source": "CNBC World",   "category": "global"},
    {"url": "https://www.cnbc.com/id/100003114/device/rss/rss.html", "source": "CNBC",         "category": "markets"},
    {"url": "https://feeds.marketwatch.com/marketwatch/topstories",  "source": "MarketWatch",  "category": "markets"},
    {"url": "https://feeds.marketwatch.com/marketwatch/marketpulse", "source": "MarketWatch",  "category": "markets"},
    # Business & Finance
    {"url": "https://feeds.bbci.co.uk/news/business/rss.xml",              "source": "BBC Business", "category": "economy"},
    {"url": "https://rss.nytimes.com/services/xml/rss/nyt/Business.xml",   "source": "NY Times",     "category": "economy"},
    # Tech & Crypto
    {"url": "https://techcrunch.com/feed/",            "source": "TechCrunch",    "category": "tech"},
    {"url": "https://feeds.feedburner.com/CoinDesk",   "source": "CoinDesk",      "category": "crypto"},
    {"url": "https://cointelegraph.com/rss",           "source": "CoinTelegraph", "category": "crypto"},
    # Commodities & Energy
    {"url": "https://oilprice.com/rss/main",           "source": "OilPrice",      "category": "commodities"},
    # India & NRI focused
    {"url": "https://economictimes.indiatimes.com/markets/rss.cms", "source": "Economic Times", "category": "global"},
    {"url": "https://www.livemint.com/rss/markets",                 "source": "Mint",           "category": "global"},
]

_NEWS_PER_SOURCE = 8
_NEWS_CACHE = {}
_NEWS_LOCK = _nu_threading.Lock()
_NEWS_TTL = 600  # seconds
_NU_MEDIA = "{http://search.yahoo.com/mrss/}"
_NU_ATOM = "{http://www.w3.org/2005/Atom}"
_NU_CONTENT = "{http://purl.org/rss/1.0/modules/content/}"
_NU_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
          "Accept": "application/rss+xml, application/xml, text/xml, */*"}


def _nu_cached(key, builder):
    now = _nu_time.time()
    with _NEWS_LOCK:
        hit = _NEWS_CACHE.get(key)
        if hit and now - hit[0] < _NEWS_TTL:
            return hit[1]
    value = builder()
    if value:  # never cache an empty result, so a failed fetch is retried next time
        with _NEWS_LOCK:
            _NEWS_CACHE[key] = (now, value)
    return value


def _nu_text(s):
    s = _nu_re.sub(r"<[^>]+>", " ", s or "")
    return _nu_re.sub(r"\s+", " ", _nu_html.unescape(s)).strip()


def _nu_ts(s):
    if not s:
        return None
    try:
        return int(_nu_email.parsedate_to_datetime(s.strip()).timestamp())
    except Exception:
        pass
    try:
        return int(datetime.fromisoformat(s.strip().replace("Z", "+00:00")).timestamp())
    except Exception:
        return None


def _nu_image(item):
    for tag in (_NU_MEDIA + "content", _NU_MEDIA + "thumbnail"):
        for el in item.iter(tag):
            url = el.get("url")
            if url and (el.get("medium") in (None, "image") or tag.endswith("thumbnail")):
                return url
    enc = item.find("enclosure")
    if enc is not None and (enc.get("type") or "").startswith("image") and enc.get("url"):
        return enc.get("url")
    for raw in (item.findtext("description"), item.findtext(_NU_CONTENT + "encoded"),
                item.findtext(_NU_ATOM + "summary"), item.findtext(_NU_ATOM + "content")):
        m = _nu_re.search(r"<img[^>]+src=[\"']([^\"']+)[\"']", raw or "")
        if m:
            return _nu_html.unescape(m.group(1))
    return None


def _nu_parse_feed(xml_bytes, source, category, limit):
    root = _nu_ET.fromstring(xml_bytes)
    items = root.findall("./channel/item") or root.findall(".//item") or root.findall(_NU_ATOM + "entry")
    out = []
    for item in items:
        if len(out) >= limit:
            break
        title = _nu_text(item.findtext("title") or item.findtext(_NU_ATOM + "title"))
        if not title:
            continue
        link = (item.findtext("link") or "").strip()
        if not link:
            a = item.find(_NU_ATOM + "link")
            link = a.get("href", "") if a is not None else ""
        desc = _nu_text(item.findtext("description") or item.findtext(_NU_ATOM + "summary"))[:200]
        src_el = item.find("source")
        src_name = (src_el.text or "").strip() if src_el is not None and src_el.text else source
        out.append({
            "title": title,
            "source": src_name,
            "category": category,
            "url": link,
            "description": desc,
            "image": _nu_image(item),
            "published": _nu_ts(item.findtext("pubDate") or item.findtext(_NU_ATOM + "published")
                                or item.findtext(_NU_ATOM + "updated")),
        })
    return out


def _nu_fetch_feed(url, source, category, limit=_NEWS_PER_SOURCE):
    try:
        req = _nu_req.Request(url, headers=_NU_UA)
        with _nu_req.urlopen(req, timeout=6) as resp:
            data = resp.read()
        return _nu_parse_feed(data, source, category, limit)
    except Exception as e:
        print(f"[news] {source}: could not load feed ({type(e).__name__})")
        return []


def _nu_merge(lists, limit):
    seen, merged = set(), []
    for lst in lists:
        for a in lst:
            key = _nu_re.sub(r"[^a-z0-9]", "", a["title"].lower())[:80]
            if key and key not in seen:
                seen.add(key)
                merged.append(a)
    merged.sort(key=lambda a: a.get("published") or 0, reverse=True)
    return merged[:limit]


def _build_world_news():
    with _NuPool(max_workers=8) as pool:
        results = list(pool.map(lambda s: _nu_fetch_feed(s["url"], s["source"], s["category"]),
                                WORLD_NEWS_SOURCES))
    ok = sum(1 for r in results if r)
    print(f"[news] world news: {ok}/{len(WORLD_NEWS_SOURCES)} feeds loaded, "
          f"{sum(len(r) for r in results)} articles")
    return _nu_merge(results, 100)


def _yf_stock_news(ticker, count):
    """News from yfinance (includes thumbnails when Yahoo provides them)."""
    out = []
    try:
        raw = yf.Ticker(ticker).news or []
    except Exception:
        return out
    for item in raw:
        try:
            c = item.get("content") or {}
            if c:
                title = c.get("title", "")
                source = (c.get("provider") or {}).get("displayName") or "Yahoo Finance"
                url = (c.get("canonicalUrl") or {}).get("url") or (c.get("clickThroughUrl") or {}).get("url") or ""
                ts = _nu_ts(c.get("pubDate") or c.get("displayTime"))
                thumb = c.get("thumbnail") or {}
            else:
                title = item.get("title", "")
                source = item.get("publisher") or "Yahoo Finance"
                url = item.get("link") or ""
                ts = item.get("providerPublishTime")
                thumb = item.get("thumbnail") or {}
            image = None
            res = thumb.get("resolutions") or []
            if res:
                best = sorted(res, key=lambda r: abs((r.get("width") or 0) - 240))[0]
                image = best.get("url")
            image = image or thumb.get("originalUrl")
            if title and title.strip():
                out.append({"title": title.strip(), "source": source, "url": url,
                            "published": ts, "image": image, "category": "markets"})
        except Exception:
            continue
    return out[:count]


def _build_stock_news(ticker, count):
    q = urllib.parse.quote(f"{ticker} stock")
    jobs = [
        lambda: _yf_stock_news(ticker, count),
        lambda: _nu_fetch_feed(f"https://feeds.finance.yahoo.com/rss/2.0/headline?s={ticker}&region=US&lang=en-US",
                               "Yahoo Finance", "markets", count),
        lambda: _nu_fetch_feed(f"https://news.google.com/rss/search?q={q}&hl=en-US&gl=US&ceid=US:en",
                               "Google News", "markets", count),
    ]
    with _NuPool(max_workers=3) as pool:
        results = list(pool.map(lambda f: f(), jobs))
    for a in results[2]:  # Google News titles end with " - Publisher"
        a["title"] = _nu_re.sub(r"\s+-\s+[^-]{2,60}$", "", a["title"]).strip() or a["title"]
    return _nu_merge(results, count)


@app.get("/api/news")
def news_tab(cats: str = "", mine: bool = False, ticker: str = "", days: int = 30, q: str = "",
             offset: int = 0, limit: int = 20, user_id: int = Depends(current_user_id)):
    """The News tab: headlines from the last `days` days (up to 30), newest first, `limit` at a time.
    cats: comma-separated categories (empty = all); mine: only news about stocks in your portfolio or watchlist;
    ticker: only news about that stock (fetched straight away if little is stored for it); q: words in the headline."""
    categories = [c for c in cats.split(",") if c.strip()] or None
    tickers = None
    if ticker.strip():
        t = ticker.strip().upper()[:10]
        tickers = [t]
    elif mine:
        tickers = sorted(set(portfolio.held_tickers(user_id)) | set(watchlist.get_watchlist(user_id)))
    try:
        items, more = news_store.search(get_db, categories, tickers, days, q, offset, limit)
        if ticker.strip() and offset == 0 and len(items) < 5 and re.match(r"^[A-Z0-9.\-]{1,10}$", tickers[0]):
            try:
                if news_store.fetch_stock_now(get_db, tickers[0]):
                    items, more = news_store.search(get_db, categories, tickers, days, q, offset, limit)
            except Exception as e:
                print(f"News fetch for {tickers[0]} failed: {e}")
    except Exception as e:
        print(f"News tab error: {e}")
        return {"status": "error", "message": "News isn't available right now. Please try again in a minute.", "items": []}
    return {"status": "success", "items": items, "more": more, "mine_count": len(tickers or []) if mine else None,
            "categories": [{"key": k, "label": l} for k, l in news_store.CATEGORIES]}


@app.get("/api/news/world")
def get_world_news():
    """Live world finance news from RSS feeds, newest first, with category and image."""
    try:
        return _nu_cached("world", _build_world_news)
    except Exception as e:
        print(f"World news error: {e}")
        return []
# === LIVE NEWS (end) ===


@app.get("/api/news/{ticker}")
def get_stock_news(ticker: str):
    return _fetch_news(ticker.upper(), 10)

# ══════════════════════════════════════════════════════
# PORTFOLIO
# ══════════════════════════════════════════════════════
# ══════════════════════════════════════════════════════
# AI AGENT ENDPOINTS
# ══════════════════════════════════════════════════════
import logging
import queue
import re
import threading
import time
from collections import defaultdict, deque
from typing import List, Literal

import groq
from fastapi import Path, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse, StreamingResponse
from datetime import date as Date
from pydantic import BaseModel, Field, field_validator

from agent import run_agent, explain_single_stock, LLMUnavailable, set_stream_sink, clear_stream_sink
import agent
import ipo_data
import news_feed
import peers
import portfolio
import sentiment
import stock_period
import watchlist
from screener import get_top_movers, get_sector_summary, screen_stocks

log = logging.getLogger("uvicorn.error")

TICKER_RE = re.compile(r"^[A-Za-z0-9.\-^=]{1,10}$")


def _valid_tickers(values):
    return [t.strip() for t in values if isinstance(t, str) and TICKER_RE.match(t.strip())]


# ── Rate limit for the endpoints that spend LLM quota (per signed-in user, sliding 60s window) ──
AGENT_RATE_LIMIT = int(os.getenv("AGENT_RATE_LIMIT", "20"))
_agent_hits = defaultdict(deque)
_agent_hits_lock = threading.Lock()


def _client_id(request: Request) -> str:
    # Behind a proxy or tunnel every request comes from the proxy, so trust its forwarded header
    forwarded = request.headers.get("cf-connecting-ip") or request.headers.get("x-forwarded-for", "").split(",")[0].strip()
    return forwarded or (request.client.host if request.client else "unknown")


def agent_error(status_code: int, message: str) -> JSONResponse:
    return JSONResponse({"status": "error", "message": message}, status_code=status_code)


def check_rate_limit(request: Request):
    """Returns an error response when the client is over the limit, else None."""
    now = time.time()
    user_id = getattr(request.state, "user_id", None)
    key = f"user:{user_id}" if user_id is not None else _client_id(request)
    with _agent_hits_lock:
        hits = _agent_hits[key]
        while hits and now - hits[0] > 60:
            hits.popleft()
        if len(hits) >= AGENT_RATE_LIMIT:
            return agent_error(429, f"You're sending messages too quickly. Please wait a moment (limit {AGENT_RATE_LIMIT} per minute).")
        hits.append(now)
        if len(_agent_hits) > 5000:  # drop clients with no recent activity
            for k in [k for k, v in _agent_hits.items() if not v or now - v[-1] > 60]:
                del _agent_hits[k]
    return None


def describe_ai_error(e):
    """(HTTP status, short safe message) for a failure inside an AI call. Details go to the server log, not the client."""
    if isinstance(e, LLMUnavailable):
        return 503, "The AI assistant isn't available right now."
    if isinstance(e, groq.RateLimitError):
        return 429, "The AI service is busy. Please try again in a minute."
    if isinstance(e, groq.APIConnectionError):  # includes timeouts
        return 504, "I couldn't reach the AI service in time. Please try again."
    log.error("AI endpoint failed", exc_info=e)
    return 500, "Something went wrong on our side. Please try again."


def run_ai(call):
    """Run an AI call and turn failures into short, safe messages."""
    try:
        return call()
    except Exception as e:
        status, message = describe_ai_error(e)
        return agent_error(status, message)


class ScreenerRequest(BaseModel):
    filters: dict = {}
    limit: int = Field(default=50, ge=1, le=200)


# Plain `def` endpoints run in FastAPI's thread pool, so slow LLM / database calls
# do not freeze every other request the way they did inside `async def`.
@app.post("/api/screener")
def run_screener(request: ScreenerRequest):
    try:
        results = screen_stocks(request.filters, limit=request.limit)
        return results or []
    except Exception:
        log.exception("Screener failed")
        return []


class ChatMessage(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(max_length=2000)


class RecommendRequest(BaseModel):
    query: str = Field(min_length=1, max_length=500)
    portfolio_tickers: List[str] = Field(default_factory=list, max_length=30)
    chat_history: List[ChatMessage] = Field(default_factory=list, max_length=20)
    reply_to: str = Field(default="", max_length=300)
    simple: bool = False          # the AI Stock Finder: short answer cards instead of a long text (agent.run_agent)

    @field_validator("portfolio_tickers")
    @classmethod
    def only_valid_tickers(cls, v):
        return _valid_tickers(v)


class PortfolioRequest(BaseModel):
    tickers: List[str] = Field(default_factory=list, max_length=30)   # ticker symbols or company names
    use_holdings: bool = False                                        # review the saved holdings instead

    @field_validator("tickers")
    @classmethod
    def sane_entries(cls, v):
        return [t.strip()[:60] for t in v if isinstance(t, str) and t.strip()]


class ExplainRequest(BaseModel):
    ticker: str = Field(pattern=r"^[A-Za-z0-9.\-^=]{1,10}$")
    query: str = Field(default="", max_length=500)
    simple: bool = False          # the AI Stock Finder: one short answer card instead of a long text


class HoldingIn(BaseModel):
    ticker: str = Field(pattern=r"^[A-Za-z0-9.\-^=]{1,10}$")
    quantity: float = Field(gt=0, le=1e9)
    avg_buy_price: float = Field(gt=0, le=1e7)
    buy_date: Date
    notes: str = Field(default="", max_length=200)


class HoldingEdit(BaseModel):
    quantity: float = Field(gt=0, le=1e9)
    avg_buy_price: float = Field(gt=0, le=1e7)
    buy_date: Date
    notes: str = Field(default="", max_length=200)


def holding_call(fn, user_id, *args):
    try:
        return {"status": "success", **fn(user_id, *args)}
    except portfolio.PortfolioError as e:
        return agent_error(e.status, e.message)
    except Exception:
        log.exception("Portfolio change failed")
        return agent_error(500, "Something went wrong saving that. Please try again.")


@app.get("/api/portfolio")
def get_portfolio(request: Request, user_id: int = Depends(current_user_id)):
    """Your holdings. Each has the prediction model's 3-month target (target_3m) and how far it is from today's price
    (target_3m_pct), only for plans that include stock prediction; other plans get target_locked instead."""
    rows = portfolio.list_holdings(user_id)
    allowed = "stock_prediction" in _plan_features(request)
    for r in rows:
        t3 = r.pop("target_3m", None)
        if not allowed:
            r["target_locked"] = True
            continue
        px = r.get("current_price")
        r["target_3m"] = round(float(t3), 2) if t3 is not None and not r.get("asset_type") == "commodity" else None
        r["target_3m_pct"] = round((r["target_3m"] / float(px) - 1) * 100, 2) if r["target_3m"] and px else None
    return rows


@app.get("/api/portfolio/summary")
def get_portfolio_summary(user_id: int = Depends(current_user_id)):
    return portfolio.summarize(portfolio.list_holdings(user_id))


# ── Where your money is: savings, deposits, property... that people add themselves (my_money.py) ──
class MoneyItemIn(BaseModel):
    kind: str = Field(max_length=20)
    name: str = Field(default="", max_length=200)
    amount: float


def _money_call(fn, *args):
    try:
        return {"status": "success", **fn(*args)}
    except my_money.MoneyError as e:
        return agent_error(e.status, e.message)
    except Exception:
        log.exception("Other money failed")
        return agent_error(500, "Something went wrong. Please try again.")


@app.get("/api/my-money")
def my_money_list(user_id: int = Depends(current_user_id)):
    """The things you added yourself (savings, fixed deposits, real estate...), largest first, plus the kinds you can add."""
    try:
        return {"status": "success", "items": my_money.list_items(user_id), "kinds": my_money.KINDS}
    except Exception:
        log.exception("Other money failed")
        return agent_error(500, "Couldn't load your other money. Please try again.")


@app.post("/api/my-money")
def my_money_add(body: MoneyItemIn, user_id: int = Depends(current_user_id)):
    return _money_call(my_money.add_item, user_id, body.kind, body.name, body.amount)


@app.put("/api/my-money/{item_id}")
def my_money_update(item_id: int, body: MoneyItemIn, user_id: int = Depends(current_user_id)):
    return _money_call(my_money.update_item, user_id, item_id, body.kind, body.name, body.amount)


@app.delete("/api/my-money/{item_id}")
def my_money_delete(item_id: int, user_id: int = Depends(current_user_id)):
    return _money_call(my_money.delete_item, user_id, item_id)


# ── Your personal finance (profile menu): monthly money, optional giving, goals and the wishlist (my_finance.py) ──
class MonthlyIn(BaseModel):
    income: Optional[float] = None
    housing: Optional[float] = None
    bills: Optional[float] = None
    food: Optional[float] = None
    transport: Optional[float] = None
    repayments: Optional[float] = None
    other_spend: Optional[float] = None


class GivingIn(BaseModel):
    on: bool = False
    mode: Optional[str] = Field(default=None, max_length=10)
    value: Optional[float] = None
    causes: str = Field(default="", max_length=200)


class GoalIn(BaseModel):
    name: str = Field(max_length=200)
    target: float
    target_date: str = Field(max_length=10)
    saved: Optional[float] = 0


def _finance_call(fn, *args):
    try:
        return {"status": "success", **fn(*args)}
    except my_finance.FinanceError as e:
        return agent_error(e.status, e.message)
    except Exception:
        log.exception("Your personal finance failed")
        return agent_error(500, "Something went wrong. Please try again.")


@app.get("/api/finance")
def finance_get(user_id: int = Depends(current_user_id)):
    return _finance_call(my_finance.get_all, user_id)


@app.put("/api/finance/monthly")
def finance_monthly_save(body: MonthlyIn, user_id: int = Depends(current_user_id)):
    return _finance_call(my_finance.save_monthly, user_id, body.model_dump() if hasattr(body, "model_dump") else body.dict())


@app.delete("/api/finance/monthly")
def finance_monthly_clear(user_id: int = Depends(current_user_id)):
    return _finance_call(my_finance.clear_monthly, user_id)


@app.put("/api/finance/giving")
def finance_giving_save(body: GivingIn, user_id: int = Depends(current_user_id)):
    return _finance_call(my_finance.save_giving, user_id, body.on, body.mode, body.value, body.causes)


@app.delete("/api/finance/giving")
def finance_giving_clear(user_id: int = Depends(current_user_id)):
    return _finance_call(my_finance.clear_giving, user_id)


@app.post("/api/finance/goals")
def finance_goal_add(body: GoalIn, user_id: int = Depends(current_user_id)):
    return _finance_call(my_finance.add_goal, user_id, body.name, body.target, body.target_date, body.saved)


@app.put("/api/finance/goals/{goal_id}")
def finance_goal_update(goal_id: int, body: GoalIn, user_id: int = Depends(current_user_id)):
    return _finance_call(my_finance.update_goal, user_id, goal_id, body.name, body.target, body.target_date, body.saved)


@app.delete("/api/finance/goals/{goal_id}")
def finance_goal_delete(goal_id: int, user_id: int = Depends(current_user_id)):
    return _finance_call(my_finance.delete_goal, user_id, goal_id)


class WishIn(BaseModel):
    kind: str = Field(max_length=10)                       # "stock" or "item"
    name: str = Field(max_length=200)                      # the stock's symbol, or what the thing is
    category: Optional[str] = Field(default=None, max_length=20)
    amount: Optional[float] = None                         # a stock's budget (optional) or the thing's cost
    want_by: Optional[str] = Field(default=None, max_length=10)
    loan: bool = False
    loan_years: Optional[int] = None


def _wish_args(b):
    return (b.kind, b.name, b.category, b.amount, b.want_by, b.loan, b.loan_years)


@app.post("/api/finance/wishlist")
def finance_wish_add(body: WishIn, user_id: int = Depends(current_user_id)):
    return _finance_call(my_finance.add_wish, user_id, *_wish_args(body))


@app.put("/api/finance/wishlist/{wish_id}")
def finance_wish_update(wish_id: int, body: WishIn, user_id: int = Depends(current_user_id)):
    return _finance_call(my_finance.update_wish, user_id, wish_id, *_wish_args(body))


@app.delete("/api/finance/wishlist/{wish_id}")
def finance_wish_delete(wish_id: int, user_id: int = Depends(current_user_id)):
    return _finance_call(my_finance.delete_wish, user_id, wish_id)


@app.get("/api/finance/wishlist-stocks")
def finance_wish_stocks(request: Request, user_id: int = Depends(current_user_id)):
    """What our data says about each stock on the wishlist; the model's signal only on plans with stock prediction."""
    def read(uid):
        try:
            holdings = portfolio.list_holdings(uid)
        except Exception:
            holdings = []
        return my_finance.wishlist_stocks(uid, "stock_prediction" in _plan_features(request), holdings)
    return _finance_call(read, user_id)


@app.get("/api/portfolio/history")
def portfolio_history(tickers: str = "", user_id: int = Depends(current_user_id)):
    """Up to 5 of your own holdings over the last 3 months, for the Portfolio chart: each with its daily closes and its
    % change over the period. Tickers you don't hold are ignored."""
    held = portfolio.held_tickers(user_id)
    wanted = []
    for t in str(tickers or "").split(","):
        t = t.strip().upper()
        if t in held and t not in wanted:
            wanted.append(t)
    wanted = wanted[:5]
    data = market_history.closes([held[t] for t in wanted], "3mo") if wanted else {}
    series = []
    for t in wanted:
        d = data.get(held[t])
        if d and len(d["closes"]) >= 2:
            c = commodity_groups.direct(t)
            div = (c or {}).get("divisor") or 1                  # some commodities are quoted in cents: show dollars
            closes = [round(v / div, 4) for v in d["closes"]]
            series.append({"ticker": t, "dates": d["dates"], "closes": closes,
                           "change_pct": round((closes[-1] / closes[0] - 1) * 100, 2)})
    return {"status": "success", "series": series, "missing": [t for t in wanted if t not in {x["ticker"] for x in series}]}


@app.get("/api/portfolio/commodities")
def portfolio_commodity_list(user_id: int = Depends(current_user_id)):
    """Commodities that can be owned directly (Add Holding / Add Transaction), with their units."""
    import commodity_groups
    return {"status": "success", "commodities": commodity_groups.catalogue()}


@app.post("/api/portfolio")
def add_portfolio_holding(body: HoldingIn, user_id: int = Depends(current_user_id)):
    """Add a purchase. Buying more of a stock you already hold merges into one position at the weighted-average cost."""
    return holding_call(portfolio.add_holding, user_id, body.ticker, body.quantity, body.avg_buy_price, body.buy_date, body.notes)


@app.put("/api/portfolio/{holding_id}")
def edit_portfolio_holding(holding_id: int, body: HoldingEdit, user_id: int = Depends(current_user_id)):
    return holding_call(portfolio.update_holding, user_id, holding_id, body.quantity, body.avg_buy_price, body.buy_date, body.notes)


@app.delete("/api/portfolio/{holding_id}")
def delete_portfolio_holding(holding_id: int, user_id: int = Depends(current_user_id)):
    return holding_call(portfolio.delete_holding, user_id, holding_id)


class TxIn(BaseModel):
    ticker: str = Field(pattern=r"^[A-Za-z0-9.\-^=]{1,10}$")
    transaction_type: Literal["BUY", "SELL", "DIVIDEND"]
    quantity: float = Field(gt=0, le=1e9)
    price: float = Field(gt=0, le=1e7)          # for a DIVIDEND, the amount per share
    transaction_date: Date
    notes: str = Field(default="", max_length=200)
    apply_to_holdings: bool = False             # also add the shares to / remove them from Holdings


class TxEdit(BaseModel):
    quantity: float = Field(gt=0, le=1e9)
    price: float = Field(gt=0, le=1e7)
    transaction_date: Date
    notes: str = Field(default="", max_length=200)


@app.get("/api/transactions")
def get_transactions(user_id: int = Depends(current_user_id)):
    return portfolio.list_transactions(user_id)


@app.get("/api/transactions/summary")
def get_transactions_summary(user_id: int = Depends(current_user_id)):
    return portfolio.transaction_summary(user_id)


@app.post("/api/transactions")
def add_transaction_entry(body: TxIn, user_id: int = Depends(current_user_id)):
    return holding_call(portfolio.add_transaction, user_id, body.ticker, body.transaction_type, body.quantity, body.price,
                        body.transaction_date, body.notes, body.apply_to_holdings)


@app.put("/api/transactions/{tx_id}")
def edit_transaction_entry(tx_id: int, body: TxEdit, user_id: int = Depends(current_user_id)):
    return holding_call(portfolio.update_transaction, user_id, tx_id, body.quantity, body.price, body.transaction_date, body.notes)


@app.delete("/api/transactions/{tx_id}")
def delete_transaction_entry(tx_id: int, user_id: int = Depends(current_user_id)):
    return holding_call(portfolio.delete_transaction, user_id, tx_id)


@app.get("/api/portfolio/performance")
def portfolio_performance(user_id: int = Depends(current_user_id)):
    """Portfolio value against the same dollars invested in the S&P 500, plus risk measures."""
    try:
        return {"status": "success", **portfolio.performance(user_id)}
    except portfolio.PortfolioError as e:
        return agent_error(e.status, e.message)
    except Exception:
        log.exception("Portfolio performance failed")
        return agent_error(500, "Something went wrong working out performance.")


# ── Administration: who is allowed in ──
@app.get("/admin")
def admin_page(request: Request):
    user = auth.get_user(request.state.user_id)
    if not user or user["status"] != "approved" or not user["is_admin"]:
        return HTMLResponse(auth_pages.notice_page("Administrators only", "You don't have access to this page.", "/", "Back to the dashboard"), status_code=403)
    with open(os.path.join(_BASE_DIR, "admin.html"), encoding="utf-8") as f:
        return HTMLResponse(f.read(), headers={"Cache-Control": "private, no-store"})


# ── Deleting your own account ──

class DeleteAccountBody(BaseModel):
    password: str = Field(min_length=1, max_length=256)


def require_fetch_header(request: Request):
    """Deleting an account must come from the app's own script, which sends this header; another site can't add it without the
    browser asking this server's permission first. (The password is needed as well.)"""
    if request.headers.get("x-requested-with") != "fetch":
        raise HTTPException(status_code=403, detail="This action must be made from the app itself.")


@app.post("/api/profile/delete")
def delete_profile(request: Request, body: DeleteAccountBody, user_id: int = Depends(current_user_id), _fetch: None = Depends(require_fetch_header)):
    """Delete the signed-in person's own account, after they confirm with their password. The account is locked at once and kept
    for 30 days, during which signing in offers to restore it; after that it is removed for good (see auth.py)."""
    client, who = _client_id(request), f"uid:{user_id}"
    if _login_by_client.blocked(client) or _login_by_email.blocked(who):             # guessing the password here is as bad as at sign-in
        return agent_error(429, "Too many wrong passwords. Please wait a few minutes and try again.")
    try:
        result = auth.delete_own_account(user_id, body.password, before_delete=lambda: billing.cancel_for_deletion(user_id))
    except billing.BillingError as e:                                                  # a subscription that could not be stopped: nothing was deleted
        return agent_error(e.status, e.message)
    except auth.WrongPassword as e:
        _login_by_client.record(client); _login_by_email.record(who)
        return agent_error(e.status, e.message)
    except auth.AuthError as e:
        return agent_error(e.status, e.message)
    except auth.AccountsNotSetUp:
        return agent_error(503, "The accounts tables need a database update. Ask the site owner to run: python manage_users.py migrate")
    except Exception:
        log.exception("Deleting an account failed")
        return agent_error(500, "Something went wrong, and your account was not deleted. Please try again.")
    _login_by_client.clear(client); _login_by_email.clear(who)
    response = JSONResponse({"status": "success", **result, "grace_days": auth.DELETION_GRACE_DAYS})
    response.delete_cookie(SESSION_COOKIE)                                           # signed out on this device straight away
    return response


class StatusBody(BaseModel):
    status: Literal["approved", "blocked"]


@app.get("/api/admin/users")
def admin_list_users(admin_id: int = Depends(require_admin)):
    try:
        listing = auth.list_users()
        try:                                                              # who invited each account (never needed for the list to load)
            invited = referrals.invited_by([u["id"] for u in listing["users"]])
            listing["users"] = [{**u, "invited_by": invited.get(u["id"], "")} for u in listing["users"]]
        except Exception:                                                 # noqa: BLE001
            log.exception("Could not load who invited each account")
        return {"status": "success", "you": admin_id, "grace_days": auth.DELETION_GRACE_DAYS, **listing,
                "plans": {str(n): {"name": t.name, "price": t.price} for n, t in tiers.TIERS.items() if n >= tiers.account_tier()}}
    except Exception:
        log.exception("Listing users failed")
        return agent_error(500, "Something went wrong loading the accounts.")


# ── Invite friends (referrals.py) ──

@app.get("/api/referrals")
def my_referrals(request: Request):
    try:
        return {"status": "success", **referrals.mine(request.state.user_id, _email_base(request))}
    except Exception:
        log.exception("Loading invites failed")
        return agent_error(500, "We couldn't load your invite link just now. Please try again.")


@app.get("/api/admin/rewards")
def admin_rewards(admin_id: int = Depends(require_admin)):
    """Admin Center > Rewards: totals, the rules, invite purchases, points balances and points used."""
    try:
        out = referrals.admin_list()
        try:
            out["totals"]["accounts"] = len(auth.list_users()["users"])
        except Exception:                                                 # noqa: BLE001 - only the "of N accounts" line
            out["totals"]["accounts"] = None
        return {"status": "success", **out}
    except Exception:
        log.exception("Loading rewards failed")
        return agent_error(500, "Something went wrong loading the rewards.")


class RewardRule(BaseModel):
    inviter_pct: float
    friend_pct: float
    first_months: int
    later_months: int
    starts: str = ""                 # YYYY-MM-DD (UK date); empty: straight away


@app.post("/api/admin/rewards/rule")
def admin_reward_rule(body: RewardRule, admin_id: int = Depends(require_admin)):
    """A new reward rule from a start date: purchases from then on use it; points already given keep theirs."""
    try:
        starts = 0
        if body.starts.strip():
            try:
                day = datetime.strptime(body.starts.strip(), "%Y-%m-%d")
            except ValueError:
                return agent_error(400, "Pick the start date from the calendar.")
            starts = int(day.replace(tzinfo=ZoneInfo("Europe/London")).timestamp())
        import rewards
        rules = rewards.set_rule(body.model_dump(), starts, admin_id)
        auth.log_event("reward_rule", admin_id, admin_id, f"inviter {body.inviter_pct:g}%, friend {body.friend_pct:g}%, "
                                                          f"{body.first_months} then {body.later_months} months")
        return {"status": "success", "rules": rules}
    except ValueError as e:
        return agent_error(400, str(e))
    except Exception:
        log.exception("Saving a reward rule failed")
        return agent_error(500, "Something went wrong saving the rule.")


class UsePoints(BaseModel):
    plan: int
    points: str


@app.post("/api/rewards/checkout")
def use_points(body: UsePoints, request: Request):
    """Buy a plan with points taken off the price: answers with the Stripe page to go to (billing.start_points_checkout)."""
    import rewards
    plan = tiers.TIERS.get(body.plan)
    if not plan or not plan.price or plan.price <= 0:
        return agent_error(400, "Pick one of the plans.")
    try:
        acc, _ = rewards.account(request.state.user_id)
        q = rewards.quote(acc["balance"], int(round(plan.price * 100)), body.points)
        if q["points"] <= 0:
            return agent_error(409, "Choose how many points to use (you need some points first).")
        return {"status": "success", "url": billing.start_points_checkout(request.state.user_id, body.plan, q["points"], _email_base(request))}
    except rewards.RewardError as e:
        return agent_error(e.status, e.message)
    except billing.BillingError as e:
        return agent_error(e.status, e.message)
    except Exception:
        log.exception("Starting a points purchase failed")
        return agent_error(500, "Something went wrong. Please try again.")


@app.get("/api/admin/summary")
def admin_summary(admin_id: int = Depends(require_admin)):
    try:
        pending = auth.pending_count()
    except Exception:
        log.exception("Counting pending accounts failed")
        return agent_error(500, "Something went wrong counting the pending accounts.")
    try:
        open_tickets = support.open_count()
    except Exception:
        log.exception("Counting open tickets failed")
        open_tickets = 0
    import stock_requests as _requests
    return {"status": "success", "pending": pending, "open_tickets": open_tickets, "stock_requests": _requests.waiting_count()}


@app.post("/api/admin/users/{user_id}/status")
def admin_set_status(user_id: int, body: StatusBody, admin_id: int = Depends(require_admin_action)):
    """Approve or block an account. The change applies to that person's very next request on this server."""
    try:
        return {"status": "success", "user": auth.set_user_status(admin_id, user_id, body.status)}
    except auth.AuthError as e:
        return agent_error(e.status, e.message)
    except Exception:
        log.exception("Changing an account's status failed")
        return agent_error(500, "Something went wrong saving that change.")


# ── Administrators: view the app as a plan ──
# So that an administrator can check what each plan sees without a separate account for each plan or running set-plan every time.
# The choice is a signed cookie for that administrator only (auth.make_preview_token): it changes nobody's account and nothing in
# the database, and while it is set the middleware applies that plan's rules to the administrator's own requests. Admin pages and
# /api/admin/* stay open (they aren't part of any plan), so the way back always works.

class PreviewBody(BaseModel):
    plan: Optional[int] = None          # a plan level, or null to go back to being an administrator


def _preview_catalog() -> list:
    """Every plan an administrator may look at the app as, with what it includes (the labels from the plan table)."""
    return [{**tiers.describe(n), "included": tiers.feature_list(tiers.features_for(n))} for n in sorted(tiers.TIERS)]


@app.get("/api/admin/preview")
def admin_get_preview(request: Request, response: Response, admin_id: int = Depends(require_admin)):
    """The plans an administrator can look at the app as, and the one they are looking at now (null when none)."""
    response.headers["Cache-Control"] = "private, no-store"
    preview = getattr(request.state, "preview", None)
    return {"status": "success", "plans": _preview_catalog(), "current": tiers.describe(preview) if preview is not None else None}


@app.post("/api/admin/preview")
def admin_set_preview(request: Request, body: PreviewBody, admin_id: int = Depends(require_admin_action)):
    """Start looking at the app as plan `plan`, or stop (plan null). Takes effect on this administrator's very next request."""
    if body.plan is None:
        response = JSONResponse({"status": "success", "current": None})
        response.delete_cookie(PREVIEW_COOKIE)
        return response
    if body.plan not in tiers.TIERS:
        return agent_error(400, "That isn't one of the plans.")
    response = JSONResponse({"status": "success", "current": tiers.describe(body.plan)})
    # no max-age: the browser forgets it when it closes, and the signed expiry stops it lasting longer than a working day
    response.set_cookie(PREVIEW_COOKIE, auth.make_preview_token(admin_id, body.plan), httponly=True, samesite="lax", secure=_is_https(request))
    return response


def require_fetch(request: Request, user_id: int = Depends(current_user_id)) -> int:
    """Changes made from the Settings page carry this header. A page on another site can't add it without the browser
    first asking this server's permission, which it refuses."""
    if request.headers.get("x-requested-with") != "fetch":
        raise HTTPException(status_code=403, detail="This action must be made from the app itself.")
    return user_id


# ── Paying for a plan (Stripe: see billing.py) ──
_billing_hits = auth.RateLimiter(12, 3600)         # payment-page requests per account per hour


class PlanBody(BaseModel):
    plan: Optional[int] = Field(default=None, ge=1, le=99)


def _billing_request(request: Request, user_id: int, body_plan, make):
    """What the checkout and portal routes share: no administrators or plan previews, a limit per account, and friendly messages."""
    if getattr(request.state, "is_admin", False) or getattr(request.state, "preview", None) is not None:
        return agent_error(403, "Administrators have every plan already, so there is nothing to buy.")
    if not billing.enabled():
        return agent_error(503, "Paying online isn't set up yet. Please ask an administrator to change your plan.")
    who = f"uid:{user_id}"
    if _billing_hits.blocked(who):
        return agent_error(429, "Too many attempts. Please wait a while and try again.")
    _billing_hits.record(who)
    base = _email_base(request)
    if not base:                                                  # Stripe sends people back to this address: it must be the site's own
        log.error("Can't start a payment: set APP_URL to the dashboard's address (e.g. https://your-app.onrender.com)")
        return agent_error(503, "Paying online isn't ready yet. Please ask an administrator to change your plan.")
    try:
        return {"status": "success", "url": make(base)}
    except billing.BillingError as e:
        return agent_error(e.status, e.message)
    except auth.AuthError as e:                                   # the accounts database said no: its words are fit to show
        log.warning("Payment page not started: %s", e.message)
        return agent_error(e.status, e.message)
    except auth.AccountsNotSetUp:
        log.error("Payments need the accounts tables: run python manage_users.py migrate")
        return agent_error(503, "Paying online isn't ready yet. Please try again later.")
    except Exception as e:
        status, tell, why = billing.explain_failure(e)         # a refused key, a failed connection, a database problem: each says what it is
        log.error("Could not start the payment page: %s", why, exc_info=True)
        return agent_error(status, tell)


@app.post("/api/billing/checkout")
def billing_checkout(request: Request, body: PlanBody, user_id: int = Depends(require_fetch)):
    """The address of Stripe's payment page for the plan asked for. The browser is sent there; the plan changes when Stripe says it was paid."""
    if body.plan is None:
        return agent_error(400, "Please choose a plan.")
    return _billing_request(request, user_id, body.plan, lambda base: billing.start_checkout(user_id, body.plan, base))


@app.post("/api/billing/portal")
def billing_portal(request: Request, body: PlanBody, user_id: int = Depends(require_fetch)):
    """The address of Stripe's page for managing a subscription (cancel, card, invoices); with a plan, the page that switches to it."""
    return _billing_request(request, user_id, body.plan, lambda base: billing.start_portal(user_id, base, body.plan))


@app.post("/api/billing/webhook")
async def billing_webhook(request: Request):
    """Stripe tells us what happened. Open to the internet, so it believes nothing that isn't signed with our webhook secret."""
    if int(request.headers.get("content-length") or 0) > billing.MAX_BODY:
        return JSONResponse({"status": "error", "message": "too large"}, status_code=413)
    payload = await request.body()
    status, text = await run_in_threadpool(billing.handle_webhook, payload, request.headers.get("stripe-signature", ""))
    return JSONResponse({"status": "success" if status < 300 else "error", "message": text}, status_code=status)


def _account_call(fn, *args):
    try:
        return fn(*args)
    except auth.AuthError as e:
        return agent_error(e.status, e.message)
    except support.SupportError as e:
        return agent_error(e.status, e.message)
    except Exception:
        log.exception("Account or Help Desk request failed")
        return agent_error(500, "Something went wrong. Please try again.")


# ── Settings: the signed-in person's own account ──
@app.get("/settings")
def settings_page(request: Request):
    with open(os.path.join(_BASE_DIR, "settings.html"), encoding="utf-8") as f:
        return HTMLResponse(f.read(), headers={"Cache-Control": "private, no-store"})


class NameBody(BaseModel):
    name: str = Field(default="", max_length=200)


class PasswordBody(BaseModel):
    current: str = Field(max_length=200)
    new: str = Field(max_length=200)
    confirm: str = Field(max_length=200)


@app.get("/api/account")
def get_account(user_id: int = Depends(current_user_id)):
    def work():
        profile = auth.get_profile(user_id)
        if not profile:
            raise auth.AuthError("That account no longer exists.", 404)
        return {"status": "success", "account": {**profile, **auth.get_details(user_id)},
                "choices": {"genders": auth.GENDERS, "professions": auth.PROFESSIONS, "invest_ranges": auth.INVEST_RANGES,
                            "purposes": auth.PURPOSES, "follows": auth.FOLLOWS, "sectors": auth.INTEREST_SECTORS,
                            "commodities": auth.INTEREST_COMMODITIES, "expected_returns": auth.EXPECTED_RETURNS, "risk_levels": auth.RISK_LEVELS,
                            "risk_hints": auth.RISK_HINTS, "markets": auth.MARKETS, "salary_ranges": auth.SALARY_RANGES, "plan_buckets": auth.PLAN_BUCKETS}}
    return _account_call(work)


class ProfileBody(BaseModel):
    name: str = Field(default="", max_length=200)
    city: str = Field(default="", max_length=200)
    birth_date: str = Field(default="", max_length=20)
    gender: str = Field(default="", max_length=20)
    profession: str = Field(default="", max_length=200)
    invest_range: str = Field(default="", max_length=20)
    purposes: List[str] = Field(default_factory=list, max_length=20)
    follows: str = Field(default="", max_length=20)
    sectors: List[str] = Field(default_factory=list, max_length=30)
    commodities: List[str] = Field(default_factory=list, max_length=30)
    purposes_other: str = Field(default="", max_length=200)
    sectors_other: str = Field(default="", max_length=200)
    commodities_other: str = Field(default="", max_length=200)
    # The investor answers asked at sign-up. None means the caller didn't send them (the saved ones are kept); an empty answer clears it.
    expected_return: Optional[str] = Field(default=None, max_length=20)
    risk: Optional[str] = Field(default=None, max_length=20)
    markets: Optional[List[str]] = Field(default=None, max_length=10)
    salary: Optional[str] = Field(default=None, max_length=20)
    plan_stocks: Optional[str] = Field(default=None, max_length=10)
    plan_commodities: Optional[str] = Field(default=None, max_length=10)
    plan_ipos: Optional[str] = Field(default=None, max_length=10)


class EmailChangeBody(BaseModel):
    email: str = Field(max_length=300)
    password: str = Field(max_length=200)


@app.put("/api/account/profile")
def save_account_profile(body: ProfileBody, user_id: int = Depends(require_fetch)):
    """Name plus the optional details: region / city, date of birth, gender, profession, and the investing profile."""
    def work():
        sent = (body.expected_return, body.risk, body.markets, body.salary, body.plan_stocks, body.plan_commodities, body.plan_ipos)
        investor = None if all(v is None for v in sent) else auth.clean_investor_profile(
            body.expected_return, body.risk, body.markets, body.salary,
            {"stocks": body.plan_stocks, "commodities": body.plan_commodities, "ipos": body.plan_ipos})
        return {"status": "success", "profile": auth.save_profile(
            user_id, body.name, body.city, body.birth_date, body.gender, body.profession, invest_range=body.invest_range,
            purposes=body.purposes, follows=body.follows, sectors=body.sectors, commodities=body.commodities,
            others={"purposes_other": body.purposes_other, "sectors_other": body.sectors_other, "commodities_other": body.commodities_other},
            investor=investor)}
    return _account_call(work)


@app.get("/api/account/notifications")
def get_account_notifications(user_id: int = Depends(current_user_id)):
    """The notification switches (the dashboard's bell reads these)."""
    return _account_call(lambda: {"status": "success", "notifications": auth.get_details(user_id)["notifications"]})


@app.put("/api/account/notifications")
def save_account_notifications(body: dict = Body(...), user_id: int = Depends(require_fetch)):
    return _account_call(lambda: {"status": "success", "notifications": auth.save_notifications(user_id, body)})


def _xlsx(data: bytes, filename: str):
    import exports
    from fastapi.responses import Response
    return Response(data, media_type=exports.XLSX, headers={"Content-Disposition": f'attachment; filename="{filename}"', "Cache-Control": "no-store"})


@app.get("/api/account/export")
def export_my_data(user_id: int = Depends(current_user_id)):
    """Your Portfolio, Transactions, Other money and Your personal finance as one Excel file."""
    try:
        import exports
        user = auth.get_user(user_id)
        holdings = portfolio.list_holdings(user_id)
        try:
            other = my_money.list_items(user_id)
        except Exception:
            log.exception("Other money for the Excel download failed")
            other = None
        try:
            finance = my_finance.get_all(user_id)
        except Exception:
            log.exception("Your personal finance for the Excel download failed")
            finance = None
        data = exports.my_data_workbook((user or {}).get("email", ""), holdings, portfolio.summarize(holdings),
                                        portfolio.list_transactions(user_id), portfolio.transaction_summary(user_id),
                                        other_money=other, finance=finance)
    except Exception:
        log.exception("Making the Excel download failed")
        return agent_error(500, "Something went wrong making your file. Please try again.")
    return _xlsx(data, f"aymetrix-my-data-{datetime.now():%Y-%m-%d}.xlsx")


# ── Recently viewed stocks (Market page strip) ──
class RecentBody(BaseModel):
    ticker: str = Field(max_length=20)


@app.get("/api/account/recent")
def get_recent_stocks(user_id: int = Depends(current_user_id)):
    return _account_call(lambda: {"status": "success", "tickers": auth.recent_stocks(user_id)})


@app.post("/api/account/recent")
def add_recent_stock(body: RecentBody, user_id: int = Depends(require_fetch)):
    return _account_call(lambda: {"status": "success", "tickers": auth.add_recent_stock(user_id, body.ticker)})


@app.delete("/api/account/recent/{ticker}")
def remove_recent_stock(ticker: str, user_id: int = Depends(require_fetch)):
    """The × on a Recently Viewed stock: takes just that one off the list."""
    return _account_call(lambda: {"status": "success", "tickers": auth.remove_recent_stock(user_id, ticker)})


@app.delete("/api/account/recent")
def clear_recent_stocks(user_id: int = Depends(require_fetch)):
    return _account_call(lambda: {"status": "success", "tickers": auth.clear_recent_stocks(user_id)})


# ── Stock requests: stocks people want that aren't on Aymetrix yet (stock_requests.py) ──
import stock_requests  # noqa: E402


def _requests_call(fn):
    try:
        return fn()
    except stock_requests.RequestError as e:
        return agent_error(e.status, e.message)
    except Exception:
        log.exception("Stock request action failed")
        return agent_error(500, "Something went wrong. Please try again.")


def _stock_added(ticker):
    """A requested stock was just added: forget the copies of the stock list kept in memory, so search, Home and the
    Market tab show it at once instead of within a minute."""
    with _directory_lock:
        _directory_cache.update(at=0.0, rows=_directory_cache["rows"])
    with _shared_lock:
        _shared.clear()


if _stock_added not in stock_requests.after_add:
    stock_requests.after_add.append(_stock_added)


class StockSearchBody(BaseModel):
    q: str = Field(default="", max_length=200)


class StockRequestBody(BaseModel):
    ticker: str = Field(default="", max_length=20)


class StockAddBody(BaseModel):
    sector: str = Field(default="", max_length=60)


@app.post("/api/stock-requests/search")
def stock_request_search(request: Request, body: StockSearchBody, user_id: int = Depends(require_fetch)):
    """Enter pressed on a search that found nothing on Aymetrix: find the real stock, note the interest, start its checks."""
    admin = bool(getattr(request.state, "is_admin", False))
    def work():
        out = stock_requests.search(user_id, body.q, is_admin=admin)
        return {"status": "success", "result": out.pop("status"), **out}
    return _requests_call(work)


@app.post("/api/stock-requests")
def stock_request_create(request: Request, body: StockRequestBody, user_id: int = Depends(require_fetch)):
    """The Request button under a stock that isn't on Aymetrix yet."""
    admin = bool(getattr(request.state, "is_admin", False))
    def work():
        out = stock_requests.request(user_id, body.ticker, is_admin=admin)
        return {"status": "success", "result": out.pop("status"), **out}
    return _requests_call(work)


@app.get("/api/stock-requests/mine")
def stock_requests_mine(user_id: int = Depends(current_user_id)):
    """Settings → My stock requests."""
    return _requests_call(lambda: {"status": "success", "requests": stock_requests.mine(user_id),
                                   "daily_limit": stock_requests.DAILY_LIMIT})


@app.get("/api/admin/stock-requests")
def admin_stock_requests(admin_id: int = Depends(require_admin)):
    return _requests_call(lambda: {"status": "success", **stock_requests.admin_list()})   # its "status" fields are per row


@app.post("/api/admin/stock-requests/{ticker}/add")
def admin_stock_request_add(ticker: str, body: StockAddBody, admin_id: int = Depends(require_admin_action)):
    def work():
        out = stock_requests.admin_add(admin_id, ticker, body.sector)
        auth.log_event("stock_added", None, admin_id, f"{out['ticker']} ({body.sector})")
        return {"status": "success", **out, "message": f"Adding {out['ticker']}. It takes about a minute; everyone who asked for it gets a notification."}
    return _requests_call(work)


@app.post("/api/admin/stock-requests/{ticker}/decline")
def admin_stock_request_decline(ticker: str, admin_id: int = Depends(require_admin_action)):
    def work():
        out = stock_requests.admin_decline(admin_id, ticker)
        auth.log_event("stock_declined", None, admin_id, out["ticker"])
        return {"status": "success", **out, "message": f"{out['ticker']} won't be added."}
    return _requests_call(work)


@app.post("/api/admin/stock-requests/{ticker}/recheck")
def admin_stock_request_recheck(ticker: str, admin_id: int = Depends(require_admin_action)):
    def work():
        out = stock_requests.admin_recheck(admin_id, ticker)
        return {"status": "success", **out, "message": f"Checking {out['ticker']} again. It takes about half a minute."}
    return _requests_call(work)


@app.post("/api/admin/stock-requests/{ticker}/delete")
def admin_stock_request_delete(ticker: str, admin_id: int = Depends(require_admin_action)):
    def work():
        out = stock_requests.admin_delete(admin_id, ticker)
        return {"status": "success", **out, "message": f"{out['ticker']} was deleted from the list."}
    return _requests_call(work)


@app.post("/api/admin/stock-requests-failed/delete")
def admin_stock_requests_delete_failed(admin_id: int = Depends(require_admin_action)):
    def work():
        out = stock_requests.admin_delete_failed(admin_id)
        n = len(out["deleted"])
        return {"status": "success", **out, "message": f"Deleted {n} failed {'stock' if n == 1 else 'stocks'}." if n else "There were no failed stocks."}
    return _requests_call(work)


@app.get("/api/admin/new-listings")
def admin_new_listings(admin_id: int = Depends(require_admin)):
    """IPOs of the last two months that aren't on Aymetrix, so an administrator can check and add them."""
    import ipo_data
    def work():
        try:
            return {"status": "success", **stock_requests.new_listings()}
        except ipo_data.IPOUnavailable:
            return {"status": "success", "listings": [], "days": stock_requests.NEW_LISTINGS_DAYS,
                    "warnings": ["The IPO calendar can't be reached right now. Try again in a few minutes."]}
    return _requests_call(work)


@app.post("/api/admin/new-listings/{ticker}/check")
def admin_new_listing_check(ticker: str, admin_id: int = Depends(require_admin_action)):
    def work():
        out = stock_requests.admin_check_listing(admin_id, ticker)
        return {"status": "success", **out, "message": f"Checking {out['ticker']}. It shows under Requested stocks in about half a minute."}
    return _requests_call(work)


@app.post("/api/admin/stock-requests-activity/{event_id}/delete")
def admin_stock_request_event_delete(event_id: int, admin_id: int = Depends(require_admin_action)):
    return _requests_call(lambda: {"status": "success", **stock_requests.admin_delete_event(admin_id, event_id)})


@app.post("/api/admin/stock-requests-activity/clear")
def admin_stock_request_events_clear(admin_id: int = Depends(require_admin_action)):
    return _requests_call(lambda: {"status": "success", **stock_requests.admin_clear_events(admin_id), "message": "Recent activity cleared."})


_email_changes = auth.RateLimiter(5, 3600)          # new-email confirmation links per account in an hour


@app.post("/api/account/email")
def change_my_email(request: Request, body: EmailChangeBody, user_id: int = Depends(require_fetch)):
    """Start changing your email: a link goes to the new address, and the change happens when it is clicked."""
    key = f"user:{user_id}"
    if _password_changes.blocked(key):
        return agent_error(429, "Too many wrong passwords. Please wait 15 minutes and try again.")
    if _email_changes.blocked(key):
        return agent_error(429, "Too many requests. Please wait an hour and try again, or raise a ticket in Help Desk.")
    base = _email_base(request)
    if not mailer.configured() or not base:
        return agent_error(503, "Email changes aren't available just now. Please raise a ticket in Help Desk and we'll change it for you.")
    try:
        user, new_email, token = auth.start_email_change(user_id, body.password, body.email)
    except auth.AuthError as e:
        if e.status == 403:
            _password_changes.record(key)
        return agent_error(e.status, e.message)
    except Exception:
        log.exception("Starting an email change failed")
        return agent_error(500, "Something went wrong. Your email wasn't changed.")
    _email_changes.record(key)
    mailer.confirm_new_email(new_email, f"{base}/confirm-email?token={urllib.parse.quote(token)}", auth.EMAIL_CHANGE_MINUTES, base)
    return {"status": "success", "message": f"We've sent a link to {new_email}. Click it within {auth.EMAIL_CHANGE_MINUTES} minutes to finish. "
                                            "Until then, keep using your current email."}


@app.get("/confirm-email", response_class=HTMLResponse)
def confirm_email_page(token: str = ""):
    try:
        rec = auth.check_email_change_token(token)
    except Exception:
        log.exception("Checking an email confirmation link failed")
        return HTMLResponse(auth_pages.notice_page("Something went wrong", "We couldn't check this link just now. Please try again in a few minutes."),
                            status_code=503, headers=_NO_REFERRER)
    if not rec:
        return HTMLResponse(auth_pages.email_link_expired_page(), status_code=410, headers=_NO_REFERRER)
    return HTMLResponse(auth_pages.confirm_email_page(token, rec["new_email"]), headers=_NO_REFERRER)


@app.post("/confirm-email")
async def confirm_email(request: Request):
    form = await _read_form(request)
    token = form.get("token", "")
    client = _client_id(request)
    if _reset_tries.blocked(client):
        return HTMLResponse(auth_pages.notice_page("Too many attempts", "Please wait a while and try again."), status_code=429, headers=_NO_REFERRER)
    _reset_tries.record(client)
    try:
        done = await run_in_threadpool(auth.finish_email_change, token)
    except auth.AuthError as e:
        if e.status == 410:
            return HTMLResponse(auth_pages.email_link_expired_page(), status_code=410, headers=_NO_REFERRER)
        rec = auth.check_email_change_token(token)
        return HTMLResponse(auth_pages.confirm_email_page(token, rec["new_email"] if rec else "", e.message), status_code=e.status, headers=_NO_REFERRER)
    except Exception:
        log.exception("Finishing an email change failed")
        return HTMLResponse(auth_pages.notice_page("Something went wrong", "Your email wasn't changed. Please try again in a few minutes."),
                            status_code=503, headers=_NO_REFERRER)
    mailer.email_changed(done["old_email"], done["new_email"], False, _email_base(request))
    return HTMLResponse(auth_pages.email_changed_page(done["new_email"]), headers=_NO_REFERRER)


@app.put("/api/account/name")
def set_account_name(body: NameBody, user_id: int = Depends(require_fetch)):
    return _account_call(lambda: {"status": "success", "name": auth.set_name(user_id, body.name)})


@app.post("/api/account/password")
def change_account_password(request: Request, body: PasswordBody, user_id: int = Depends(require_fetch)):
    """Change the password. Every other browser signed in to this account is signed out; this one gets a fresh cookie."""
    key = f"user:{user_id}"
    if _password_changes.blocked(key):
        return agent_error(429, "Too many attempts. Please wait 15 minutes and try again.")
    try:
        auth.change_password(user_id, body.current, body.new, body.confirm)
    except auth.AuthError as e:
        if e.status == 403:
            _password_changes.record(key)
        return agent_error(e.status, e.message)
    except Exception:
        log.exception("Changing a password failed")
        return agent_error(500, "Something went wrong. Your password wasn't changed.")
    _password_changes.clear(key)
    return _set_session_cookie(request, JSONResponse({"status": "success", "message": "Password changed. Other devices have been signed out."}), user_id)


# ── Help Desk for the signed-in person ──
class TicketBody(BaseModel):
    category: str = Field(max_length=30)
    subject: str = Field(max_length=500)
    message: str = Field(max_length=20000)


class MessageBody(BaseModel):
    message: str = Field(max_length=20000)


class SeenBody(BaseModel):
    ids: List[int] = Field(default_factory=list, max_length=50)


def _email_of(user_id):
    user = auth.access_for(user_id)
    return (user or {}).get("email", "")


@app.get("/api/support/tickets")
def list_my_tickets(user_id: int = Depends(current_user_id)):
    return _account_call(lambda: {"status": "success", "tickets": support.my_tickets(user_id), "categories": support.CATEGORIES})


@app.post("/api/support/tickets")
def raise_ticket(request: Request, body: TicketBody, user_id: int = Depends(require_fetch)):
    key = f"user:{user_id}"
    if _tickets_by_user.blocked(key):
        return agent_error(429, "You've raised several tickets in the last hour. Please add to an existing ticket, or try again later.")

    def work():
        ticket = support.create_ticket(user_id, _email_of(user_id), body.category, body.subject, body.message, _email_base(request))
        _tickets_by_user.record(key)
        return {"status": "success", "ticket": ticket}
    return _account_call(work)


@app.get("/api/support/tickets/{ticket_id}")
def get_my_ticket(ticket_id: int, user_id: int = Depends(current_user_id)):
    return _account_call(lambda: {"status": "success", "ticket": support.my_ticket(user_id, ticket_id)})


@app.post("/api/support/tickets/{ticket_id}/messages")
def reply_my_ticket(request: Request, ticket_id: int, body: MessageBody, user_id: int = Depends(require_fetch)):
    key = f"user:{user_id}"
    if _ticket_replies.blocked(key):
        return agent_error(429, "You're sending replies too quickly. Please wait a while and try again.")

    def work():
        ticket = support.reply_as_user(user_id, _email_of(user_id), ticket_id, body.message, _email_base(request))
        _ticket_replies.record(key)
        return {"status": "success", "ticket": ticket}
    return _account_call(work)


@app.get("/api/support/updates")
def my_support_updates(user_id: int = Depends(current_user_id)):
    """Ticket updates the bell hasn't shown yet."""
    return _account_call(lambda: {"status": "success", "updates": support.pending_notices(user_id)})


@app.post("/api/support/updates/seen")
def my_support_updates_seen(body: SeenBody, user_id: int = Depends(require_fetch)):
    return _account_call(lambda: {"status": "success", "marked": support.notices_shown(user_id, body.ids)})


# ── Admin Center: overview, help desk, activity, admin rights, password reset emails ──
class TicketReplyBody(BaseModel):
    message: str = Field(max_length=20000)
    status: Optional[Literal["open", "in_progress", "resolved"]] = None


class TicketStatusBody(BaseModel):
    status: Literal["open", "in_progress", "resolved"]


class AdminRightsBody(BaseModel):
    is_admin: bool
    password: str = Field(max_length=200)


@app.get("/api/admin/overview")
def admin_overview(admin_id: int = Depends(require_admin)):
    def work():
        now = int(time.time())
        users = auth.list_users()["users"]
        day, week = now - 86400, now - 7 * 86400
        recent = sorted((u for u in users if u.get("last_login_at")), key=lambda u: -u["last_login_at"])[:8]
        try:
            tickets = support.all_tickets()["counts"]
        except Exception:
            log.exception("Counting tickets failed")
            tickets = None
        return {"status": "success", "now": now,
                "users": {"total": len(users), "new_this_week": sum(1 for u in users if (u.get("created_at") or 0) >= week),
                          "signed_in_today": sum(1 for u in users if (u.get("last_login_at") or 0) >= day),
                          "signed_in_this_week": sum(1 for u in users if (u.get("last_login_at") or 0) >= week),
                          "pending": sum(1 for u in users if u["status"] == "pending"),
                          "blocked": sum(1 for u in users if u["status"] == "blocked")},
                "tickets": tickets,
                "recent_sign_ins": [{"email": u["email"], "name": u.get("full_name") or "", "at": u["last_login_at"]} for u in recent]}
    return _account_call(work)


@app.get("/api/admin/tickets")
def admin_tickets(admin_id: int = Depends(require_admin)):
    return _account_call(lambda: {"status": "success", **support.all_tickets()})


@app.get("/api/admin/tickets/{ticket_id}")
def admin_ticket(ticket_id: int, admin_id: int = Depends(require_admin)):
    return _account_call(lambda: {"status": "success", "ticket": support.staff_ticket(ticket_id)})


@app.post("/api/admin/tickets/{ticket_id}/reply")
def admin_ticket_reply(request: Request, ticket_id: int, body: TicketReplyBody, admin_id: int = Depends(require_admin_action)):
    return _account_call(lambda: {"status": "success", "ticket": support.reply_as_staff(admin_id, ticket_id, body.message, body.status, _email_base(request))})


@app.post("/api/admin/tickets/{ticket_id}/status")
def admin_ticket_status(request: Request, ticket_id: int, body: TicketStatusBody, admin_id: int = Depends(require_admin_action)):
    return _account_call(lambda: {"status": "success", "ticket": support.set_status(admin_id, ticket_id, body.status, _email_base(request))})


@app.get("/api/admin/users/export")
def admin_export_users(admin_id: int = Depends(require_admin)):
    """Every account with its profile details, plus a summary sheet, as one Excel file."""
    try:
        import exports
        listing = auth.list_users()
        data = exports.users_workbook(listing["users"], auth.store.all_details(), auth.GENDERS, auth.age_on)
    except Exception:
        log.exception("Making the users download failed")
        return agent_error(500, "Something went wrong making the file. Please try again.")
    return _xlsx(data, f"aymetrix-users-{datetime.now():%Y-%m-%d}.xlsx")


@app.get("/api/admin/activity")
def admin_activity(admin_id: int = Depends(require_admin)):
    return _account_call(lambda: {"status": "success", "events": auth.recent_events(150)})


@app.post("/api/admin/users/{user_id}/admin")
def admin_set_rights(user_id: int, body: AdminRightsBody, admin_id: int = Depends(require_admin_action)):
    """Give or remove administrator rights. The administrator confirms with their own password."""
    key = f"user:{admin_id}"
    if _password_changes.blocked(key):
        return agent_error(429, "Too many wrong passwords. Please wait 15 minutes and try again.")
    try:
        return {"status": "success", "user": auth.set_admin_rights(admin_id, user_id, body.is_admin, body.password)}
    except auth.AuthError as e:
        if e.status == 403:
            _password_changes.record(key)
        return agent_error(e.status, e.message)
    except Exception:
        log.exception("Changing admin rights failed")
        return agent_error(500, "Something went wrong saving that change.")


class AdminEmailBody(BaseModel):
    email: str = Field(max_length=300)


@app.post("/api/admin/users/{user_id}/email")
def admin_change_email(request: Request, user_id: int, body: AdminEmailBody, admin_id: int = Depends(require_admin_action)):
    """Change someone's email (they asked in a Help Desk ticket). Both the old and the new address are told."""
    def work():
        done = auth.admin_change_email(admin_id, user_id, body.email)
        mailer.email_changed(done["old_email"], done["new_email"], True, _email_base(request))
        return {"status": "success", "message": f"Email changed from {done['old_email']} to {done['new_email']}. Both addresses were told."}
    return _account_call(work)


@app.post("/api/admin/users/{user_id}/send-reset")
def admin_send_reset(request: Request, user_id: int, admin_id: int = Depends(require_admin_action)):
    """Email the person a link to set a new password. Their current password keeps working until they use it."""
    def work():
        target = auth.get_user(user_id)
        if not target:
            raise auth.AuthError("That account no longer exists.", 404)
        if not mailer.configured():
            raise auth.AuthError("Email isn't set up yet, so the link can't be sent. See the setup steps for MAIL_WEBHOOK_URL.", 503)
        if not _email_base(request):
            raise auth.AuthError("APP_URL isn't set, so the link can't be made.", 503)
        send_reset_email(target["email"], request, actor_id=admin_id)
        return {"status": "success", "message": f"A password reset link was emailed to {target['email']}."}
    return _account_call(work)


class WatchlistBody(BaseModel):
    tickers: List[str] = Field(default_factory=list, max_length=200)


@app.get("/api/watchlist")
def get_watchlist(user_id: int = Depends(current_user_id)):
    try:
        return {"status": "success", "tickers": watchlist.get_watchlist(user_id)}
    except Exception:
        log.exception("Watchlist load failed")
        return agent_error(500, "Something went wrong loading your watchlist.")


@app.put("/api/watchlist")
def put_watchlist(body: WatchlistBody, user_id: int = Depends(current_user_id)):
    """Replace the whole watchlist (the dashboard sends the full list after each change)."""
    try:
        return {"status": "success", "tickers": watchlist.save_watchlist(user_id, body.tickers)}
    except watchlist.WatchlistError as e:
        return agent_error(e.status, e.message)
    except Exception:
        log.exception("Watchlist save failed")
        return agent_error(500, "Something went wrong saving your watchlist.")


def _tracked_stock(ticker: str) -> bool:
    return bool(query("SELECT 1 FROM stocks_live WHERE ticker=%s LIMIT 1", [ticker.upper()]))


@app.get("/api/stocks/{ticker}/price-range")
def stock_price_range(ticker: str = Path(pattern=r"^[A-Za-z0-9.\-^=]{1,10}$")):
    """First and last trading day we have prices for, so the period picker only offers years that exist."""
    if not _tracked_stock(ticker):
        return agent_error(404, f"{ticker.upper()} isn't in our database.")
    try:
        return {"status": "success", **stock_period.price_range(ticker)}
    except stock_period.PeriodError as e:
        return agent_error(e.status, e.message)
    except Exception:
        log.exception("Price range failed")
        return agent_error(500, "Something went wrong loading the price history.")


@app.get("/api/stocks/{ticker}/period")
def stock_period_performance(ticker: str = Path(pattern=r"^[A-Za-z0-9.\-^=]{1,10}$"), start: Date = Query(...), end: Date = Query(...)):
    """How the stock performed between two dates (a year, a quarter or anything else), against the S&P 500."""
    if not _tracked_stock(ticker):
        return agent_error(404, f"{ticker.upper()} isn't in our database.")
    try:
        return {"status": "success", **stock_period.period_performance(ticker, start, end)}
    except stock_period.PeriodError as e:
        return agent_error(e.status, e.message)
    except Exception:
        log.exception("Period performance failed")
        return agent_error(500, "Something went wrong loading the price history.")



# Big one-day moves inside a chosen period, each with what happened: the S&P 500 that day, whether it was an
# earnings day, and the closest headline. Yahoo only has recent news, so older days use a dated Google News search.
_SPIKE_NAME_RE = re.compile(r"[,.]?\s+(inc|incorporated|corp|corporation|co|company|ltd|limited|plc|holdings?|group|sa|nv|ag|se)\.?$", re.I)


def _spike_company(ticker):
    try:
        rows = query("SELECT company_name FROM stocks_live WHERE ticker=%s LIMIT 1", [ticker])
        name = (rows[0].get("company_name") if rows else "") or ""
    except Exception:
        name = ""
    for _ in range(2):
        name = _SPIKE_NAME_RE.sub("", name.strip())
    return name.strip()


def _spike_earnings_days(ticker):
    """Past earnings dates (YYYY-MM-DD) from Yahoo, cached for a day. Empty if Yahoo has none."""
    key = "earndays:" + ticker
    hit = _NEWS_CACHE.get(key)
    if hit and time.time() - hit[0] < 86400:
        return hit[1]
    days = set()
    try:
        df = yf.Ticker(ticker).get_earnings_dates(limit=60)
        if df is not None:
            days = {str(ix)[:10] for ix in df.index}
    except Exception:
        days = set()
    _NEWS_CACHE[key] = (time.time(), days)
    return days


def _spike_headline(ticker, name, day):
    """
    Closest headline to `day` (YYYY-MM-DD) from a Google News search limited to the days around it.
    Searches by ticker or company name, 2 days either side first, then 4 days either side if nothing turned up.
    """
    d0 = datetime.strptime(day, "%Y-%m-%d")
    who = f'({ticker} OR "{name}")' if name and name.upper() != ticker else ticker
    items = []
    for span in (2, 4):
        after = datetime.fromtimestamp(d0.timestamp() - span * 86400).strftime("%Y-%m-%d")
        before = datetime.fromtimestamp(d0.timestamp() + span * 86400).strftime("%Y-%m-%d")
        q = urllib.parse.quote(f"{who} stock after:{after} before:{before}")
        items = _nu_fetch_feed(f"https://news.google.com/rss/search?q={q}&hl=en-US&gl=US&ceid=US:en",
                               "Google News", "markets", 8)
        if items:
            break
    if not items:
        return None
    target = d0.timestamp() + 12 * 3600
    items.sort(key=lambda a: abs(float(a.get("published") or target) - target))
    a = items[0]
    title = _nu_re.sub(r"\s+-\s+[^-]{2,60}$", "", a["title"]).strip() or a["title"]
    return {"reason": title, "reason_url": a.get("url"), "reason_source": a.get("source")}


@app.get("/api/stocks/{ticker}/period-spikes")
def stock_period_spikes(ticker: str = Path(pattern=r"^[A-Za-z0-9.\-^=]{1,10}$"), start: Date = Query(...), end: Date = Query(...)):
    """The biggest one-day moves in a period (for the markers on the Performance period chart)."""
    t = ticker.upper()
    if not _tracked_stock(t):
        return agent_error(404, f"{t} isn't in our database.")
    try:
        start, end = stock_period.validate_dates(start, end)
    except stock_period.PeriodError as e:
        return agent_error(e.status, e.message)
    key = f"pspikes:{t}:{start}:{end}"
    hit = _NEWS_CACHE.get(key)
    if hit and time.time() - hit[0] < 6 * 3600:
        return hit[1]
    try:
        closes = stock_period.full_history(t)
        try:
            bench = stock_period.full_history(stock_period.BENCHMARK)
        except Exception:
            bench = None
        spikes = stock_period.find_spikes(closes, bench, start, end)
        if spikes:
            earn = _spike_earnings_days(t)
            for sp in spikes:
                d = datetime.strptime(sp["date"], "%Y-%m-%d")
                near = {datetime.fromtimestamp(d.timestamp() - k * 86400).strftime("%Y-%m-%d") for k in range(0, 4)}
                sp["earnings"] = bool(earn & near)      # results usually come out the evening before the move
                sp["reason"] = sp["reason_url"] = sp["reason_source"] = None
            # recent days: today's news feed; older days: dated search
            recent = []
            if any((datetime.now() - datetime.strptime(sp["date"], "%Y-%m-%d")).days <= 7 for sp in spikes):
                recent = _fetch_news(t, 20) or []
            for sp in spikes:
                st = datetime.strptime(sp["date"], "%Y-%m-%d").timestamp() + 12 * 3600
                best, delta = None, 2 * 86400
                for a in recent:
                    if a.get("published") and abs(float(a["published"]) - st) < delta:
                        best, delta = a, abs(float(a["published"]) - st)
                if best:
                    sp["reason"], sp["reason_url"], sp["reason_source"] = best["title"], best.get("url"), best.get("source")
            todo = [sp for sp in spikes if not sp["reason"]]
            if todo:
                name = _spike_company(t)
                with _NuPool(max_workers=6) as pool:
                    for sp, res in zip(todo, pool.map(lambda x: _spike_headline(t, name, x["date"]), todo)):
                        if res:
                            sp.update(res)
        out = {"status": "success", "ticker": t, "spikes": spikes}
        _NEWS_CACHE[key] = (time.time(), out)
        return out
    except stock_period.PeriodError as e:
        return agent_error(e.status, e.message)
    except Exception:
        log.exception("Period spikes failed")
        return agent_error(500, "Something went wrong finding the big moves.")

def _parse_compare_tickers(tickers: str):
    parts = [t.strip() for t in tickers.split(",") if t.strip()]
    valid = _valid_tickers(parts)
    if len(valid) != len(parts):
        return None, agent_error(400, "One of the tickers is not valid.")
    if not 2 <= len({t.upper() for t in valid}) <= peers.MAX_STOCKS:
        return None, agent_error(400, f"Compare between 2 and {peers.MAX_STOCKS} different stocks.")
    return valid, None


@app.get("/api/compare/prices")
def compare_prices(tickers: str = Query(..., min_length=1, max_length=120), start: Optional[Date] = Query(None), end: Optional[Date] = Query(None),
                   period: Optional[str] = Query(None, pattern="^max$")):
    """Closing prices rebased to 100 over a chosen period, so the stocks' relative performance can be charted. The period is
    `start` and `end` (both), `period=max` (everything there is), or, when none is given, the last year."""
    valid, error = _parse_compare_tickers(tickers)
    if error:
        return error
    if period and (start or end):
        return agent_error(400, "Choose either a period or start and end dates, not both.")
    try:
        return {"status": "success", **peers.rebased_prices(valid, start, end, to_max=bool(period))}
    except stock_period.PeriodError as e:
        return agent_error(e.status, e.message)
    except Exception:
        log.exception("Price comparison failed")
        return agent_error(500, "Something went wrong loading prices.")


@app.get("/api/compare/verdict")
def compare_verdict(request: Request, tickers: str = Query(..., min_length=1, max_length=120)):
    """A short AI-written comparison of the stocks, based only on the stored data (cached for an hour)."""
    limited = check_rate_limit(request)
    if limited:
        return limited
    valid, error = _parse_compare_tickers(tickers)
    if error:
        return error

    def call():
        result = peers.verdict(valid)
        if result is None:
            return agent_error(404, "We need at least two stocks we track to compare.")
        return {"status": "success", **result}
    return run_ai(call)


def recommend_payload(body: RecommendRequest) -> dict:
    result = run_agent(
        user_query=body.query.strip(),
        portfolio_tickers=body.portfolio_tickers,
        chat_history=[m.model_dump() for m in body.chat_history],
        reply_to=body.reply_to.strip(),
        simple=body.simple and not body.chat_history and not body.reply_to.strip(),
    )
    out = {
        "status": "success",
        "query": body.query,
        "intent": result.get("intent"),
        "stocks_found": result["stocks_found"],
        "recommendation": result["recommendation"],
        "top_stocks": result["top_stocks"],
        "all_stocks": result["all_stocks"]
    }
    if "cards" in result:
        out.update(cards=result["cards"], note=result.get("note") or "")
    return out


@app.post("/agent/recommend")
def agent_recommend(request: Request, body: RecommendRequest):
    # A single question is the AI stock finder. Carrying on a conversation (earlier messages, or a reply to one) is Bounty, the
    # AI interaction feature, which has its own route (/agent/recommend/stream); this is its fallback, so it needs that plan too.
    if (body.chat_history or body.reply_to.strip()) and "ai_interaction" not in _plan_features(request):
        return _plan_denied(request, "ai_interaction", tiers.describe(getattr(request.state, "tier", None)))
    limited = check_rate_limit(request)
    if limited:
        return limited
    return run_ai(lambda: recommend_payload(body))


@app.post("/agent/recommend/stream")
def agent_recommend_stream(request: Request, body: RecommendRequest):
    """
    The same answer as /agent/recommend, sent as server-sent events so the text appears as it is written:
      data: {"delta": "..."}   a piece of the answer
      data: {"final": {...}}   the complete result (same shape as /agent/recommend), including stock cards
      data: {"error": {"status": 429, "message": "..."}}
    """
    limited = check_rate_limit(request)
    if limited:
        return limited
    events = queue.Queue()

    def worker():
        token = set_stream_sink(lambda text: events.put(("delta", text)))
        try:
            events.put(("final", jsonable_encoder(recommend_payload(body))))
        except Exception as e:
            status, message = describe_ai_error(e)
            events.put(("error", {"status": status, "message": message}))
        finally:
            clear_stream_sink(token)
            events.put(("done", None))

    threading.Thread(target=worker, daemon=True).start()

    def stream():
        while True:
            kind, value = events.get()
            if kind == "done":
                return
            yield f"data: {json.dumps({kind: value})}\n\n"
    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.post("/agent/explain-stock")
def agent_explain_stock(request: Request, body: ExplainRequest):
    limited = check_rate_limit(request)
    if limited:
        return limited
    if body.simple:                                            # the finder's "explain another stock": one short card
        def card():
            built = agent.finder_cards(body.query or body.ticker, [body.ticker.upper()])
            if not built["cards"]:
                return agent_error(404, f"{body.ticker.upper()} isn't on Aymetrix.")
            return {"status": "success", "ticker": body.ticker.upper(), "card": built["cards"][0], "explanation": ""}
        return run_ai(card)
    return run_ai(lambda: {"status": "success", "ticker": body.ticker,
                           "explanation": explain_single_stock(body.ticker, body.query)})


@app.post("/agent/portfolio-review")
def agent_portfolio_review(request: Request, body: PortfolioRequest, user_id: int = Depends(current_user_id)):
    limited = check_rate_limit(request)
    if limited:
        return limited
    if not body.use_holdings and not body.tickers:
        return agent_error(400, "Type at least one ticker or company name, or review your saved holdings.")

    def call():
        try:
            result = portfolio.review(user_id, body.tickers, body.use_holdings)
        except portfolio.PortfolioError as e:
            return agent_error(e.status, e.message)
        return {"status": "success", **result}
    return run_ai(call)

@app.get("/api/ipos")
def get_ipo_calendar(days_back: int = Query(14, ge=0, le=30), days_ahead: int = Query(60, ge=0, le=90)):
    """Upcoming and recently priced US IPOs (cached for 30 minutes)."""
    try:
        return ipo_data.get_ipos(days_back, days_ahead)
    except ipo_data.IPOUnavailable:
        return agent_error(503, "The IPO calendar is unavailable right now. Please try again shortly.")
    except Exception:
        log.exception("IPO calendar failed")
        return agent_error(500, "Something went wrong loading the IPO calendar.")


@app.get("/api/peers/{ticker}")
def get_stock_peers(request: Request, ticker: str = Path(pattern=r"^[A-Za-z0-9.\-^=]{1,10}$"), n: int = Query(4, ge=1, le=5)):
    """Suggested competitors for a stock (database pool, closest picked by AI, cached for a week)."""
    limited = check_rate_limit(request)  # an uncached lookup makes an LLM call
    if limited:
        return limited
    try:
        result = peers.suggest_peers(ticker, n)
    except Exception:
        log.exception("Peer lookup failed")
        return agent_error(500, "Something went wrong finding peers.")
    if result is None:
        return agent_error(404, f"{ticker.upper()} isn't in our database.")
    return {"status": "success", **result}


@app.get("/api/sentiment/{ticker}")
def get_stock_sentiment(request: Request, ticker: str = Path(pattern=r"^[A-Za-z0-9.\-^=]{1,10}$")):
    """AI-scored sentiment of a stock's recent headlines (cached for a few hours)."""
    limited = check_rate_limit(request)  # a refresh makes an LLM call
    if limited:
        return limited

    def call():
        result = sentiment.get_sentiment(ticker)
        if result is None:
            return agent_error(404, f"{ticker.upper()} isn't in our database.")
        return {"status": "success", **result}
    return run_ai(call)


@app.get("/api/compare")
def compare_stocks(tickers: str = Query(..., min_length=1, max_length=120)):
    """Side-by-side metrics. The first ticker is the stock the others are compared against."""
    parts = [t.strip() for t in tickers.split(",") if t.strip()]
    valid = _valid_tickers(parts)
    if len(valid) != len(parts):
        return agent_error(400, "One of the tickers is not valid.")
    if not 2 <= len({t.upper() for t in valid}) <= peers.MAX_STOCKS:
        return agent_error(400, f"Compare between 2 and {peers.MAX_STOCKS} different stocks.")
    try:
        result = peers.build_comparison(valid)
    except Exception:
        log.exception("Comparison failed")
        return agent_error(500, "Something went wrong building the comparison.")
    if valid[0].upper() not in result["tickers"] or len(result["tickers"]) < 2:
        return agent_error(404, "We need at least two stocks we track, including the first one.")
    return {"status": "success", **result}


@app.get("/api/market/signals")
async def market_signals():
    try:
        conn = get_db()
        cursor = conn.cursor(dictionary=True)
        cursor.execute("""
            SELECT l.sector,
                SUM(CASE WHEN p.buy_signal IN ('Buy','Strong Buy') THEN 1 ELSE 0 END) as buy_count,
                SUM(CASE WHEN p.buy_signal = 'Hold' THEN 1 ELSE 0 END) as hold_count,
                SUM(CASE WHEN p.buy_signal IN ('Sell','Strong Sell') THEN 1 ELSE 0 END) as sell_count
            FROM stocks_live l
            JOIN stocks_predictions p ON l.ticker = p.ticker
            WHERE l.sector IS NOT NULL
            GROUP BY l.sector
            ORDER BY buy_count DESC
            LIMIT 10
        """)
        signals = cursor.fetchall()
        conn.close()
        return {"signals": signals}
    except Exception as e:
        return {"signals": [], "error": str(e)}

@app.get("/api/predictions/accuracy")
def prediction_accuracy():
    """Hit rate of the 1-week (7 trading day) direction call, next to what always guessing 'up' would have scored."""
    try:
        r = query("""SELECT COUNT(*) AS total, COALESCE(SUM(direction_correct),0) AS correct,
                            AVG(actual_price > price_at_run)*100 AS always_up_pct,
                            MIN(run_date) AS first_run, MAX(run_date) AS last_run
                     FROM stocks_prediction_log WHERE eval_date IS NOT NULL""")[0]
        total, correct = int(r['total'] or 0), int(r['correct'] or 0)
        if not total:
            return {"total": 0, "correct": 0, "horizon": "7 trading days"}
        pct = round(correct / total * 100, 1)
        up = round(float(r['always_up_pct'] or 0), 1)
        return {"total": total, "correct": correct, "accuracy_pct": pct, "always_up_pct": up,
                "edge_pp": round(pct - up, 1), "first_run": str(r['first_run']), "last_run": str(r['last_run']),
                "horizon": "7 trading days"}
    except Exception:
        log.exception("Accuracy summary failed")
        return {"total": 0, "correct": 0, "error": "Accuracy data is not available yet."}

# ======================================================
# NEWS SENTIMENT  (4-factor: News 40% + Momentum 25% + Volume 15% + Analyst 20%)
# ======================================================

def _score_sentiment(headlines: list) -> dict:
    """Score a list of headline dicts using VADER. Returns weighted sentiment."""
    try:
        from vaderSentiment.vaderSentiment import SentimentIntensityAnalyzer
    except ImportError:
        import subprocess, sys
        subprocess.check_call([sys.executable, "-m", "pip", "install", "vaderSentiment", "-q"])
        from vaderSentiment.vaderSentiment import SentimentIntensityAnalyzer

    analyzer = SentimentIntensityAnalyzer()
    scored = []
    for item in headlines:
        text     = item.get("title", "")
        age_days = item.get("age_days", 0)
        if not text:
            continue
        compound = analyzer.polarity_scores(text)["compound"]  # -1..+1
        # Recency weight: today=1.0, 3d=0.7, 7d=0.4, 14d+=0.2
        if age_days <= 1:   weight = 1.0
        elif age_days <= 3: weight = 0.7
        elif age_days <= 7: weight = 0.4
        else:               weight = 0.2
        scored.append({
            "title":    text,
            "score":    round(compound, 3),
            "weight":   weight,
            "age_days": age_days,
            "source":   item.get("source", ""),
            "url":      item.get("url", ""),
        })

    if not scored:
        return {"score": 0.0, "label": "Neutral", "headlines": [], "count": 0}

    total_weight = sum(s["weight"] for s in scored)
    weighted_sum = sum(s["score"] * s["weight"] for s in scored)
    final_score  = round(weighted_sum / total_weight, 3) if total_weight > 0 else 0.0

    if final_score >= 0.3:   label = "Bullish"
    elif final_score <= -0.2: label = "Bearish"
    else:                     label = "Neutral"

    scored.sort(key=lambda x: abs(x["score"]) * x["weight"], reverse=True)
    return {"score": final_score, "label": label, "headlines": scored[:3], "count": len(scored)}


@app.get("/api/stocks/{ticker}/news-sentiment")
def get_news_sentiment(ticker: str):
    """
    Two-layer sentiment for the bar under the prediction chart (same engine predict.py uses):
      Stock layer (60%):  company news 40%, momentum 25%, volume 15%, analyst 20%
      Market layer (40%): VIX, S&P 500 trend, sector trend, rates, oil, dollar, gold, world news
    """
    t_upper = ticker.upper()
    try:
        import sentiment_engine as se
    except Exception as e:
        return {"ticker": t_upper, "score": 0.0, "label": "Neutral", "error": f"sentiment_engine.py missing: {e}",
                "context_line": "Sentiment data unavailable.", "headlines": [], "count": 0}
    try:
        live = _pf_rows("""SELECT l.sector, l.volume, l.avg_volume, l.price_change_pct,
                                  CAST(l.last_updated AS CHAR) AS updated_at,
                                  a.analyst_rating, a.upside_pct
                           FROM stocks_live l LEFT JOIN stocks_analyst a ON l.ticker=a.ticker
                           WHERE l.ticker=%s""", [t_upper])
        row = live[0] if live else {}
        vr, vnote = None, ""
        if row.get("volume") and row.get("avg_volume"):
            as_of = None
            try:
                as_of = datetime.fromisoformat(str(row.get("updated_at")))
            except Exception:
                pass
            # During market hours today's volume is only partial - adjust for time of day
            vr, vnote = se.adjust_volume_ratio(float(row["volume"]) / float(row["avg_volume"]), as_of=as_of)
        s = se.full_sentiment(
            t_upper, sector=row.get("sector"),
            headlines=_fetch_news(t_upper, 15),
            volume_ratio=vr, volume_note=vnote, day_change_pct=row.get("price_change_pct"),
            analyst_rating=row.get("analyst_rating"),
            upside_pct=row.get("upside_pct") if row.get("analyst_rating") else None,
        )

        # Plain-English line: does sentiment agree with the 1-month prediction?
        pred_up = None
        try:
            p = _pf_rows("""SELECT p.target_1m, l.current_price FROM stocks_predictions p
                            JOIN stocks_live l ON p.ticker=l.ticker WHERE p.ticker=%s""", [t_upper])
            if p and p[0].get("target_1m") and p[0].get("current_price"):
                pred_up = float(p[0]["target_1m"]) > float(p[0]["current_price"])
        except Exception:
            pass
        label = s["label"]
        mkt = s["market_label"].lower()
        if pred_up is None:
            ctx = {"Bullish": "Sentiment is Bullish - company and market signals lean positive.",
                   "Bearish": "Sentiment is Bearish - company and market signals lean negative."}.get(
                   label, "Sentiment is Neutral - no strong signal from news, the market or analysts.")
        elif pred_up and label == "Bullish":
            ctx = "Bullish sentiment supports the upward prediction - company and market signals are aligned."
        elif pred_up and label == "Bearish":
            ctx = "Bearish sentiment contradicts the upward prediction - treat it with caution, signals are mixed."
        elif pred_up:
            ctx = f"Neutral sentiment - the upward prediction isn't strongly backed right now (market mood: {mkt})."
        elif label == "Bearish":
            ctx = "Bearish sentiment aligns with the downward prediction - signals consistently point lower."
        elif label == "Bullish":
            ctx = "Bullish sentiment contradicts the downward prediction - positive signals may limit the fall."
        else:
            ctx = f"Neutral sentiment alongside the downward prediction (market mood: {mkt}) - watch for a change in momentum."
        s["context_line"] = ctx
        return s
    except Exception as e:
        print(f"Sentiment error for {t_upper}: {e}")
        return {"ticker": t_upper, "score": 0.0, "label": "Neutral", "context_line": "Sentiment data unavailable.",
                "headlines": [], "count": 0, "error": str(e)}


@app.get("/api/stocks/{ticker}/price-spikes")
def get_price_spikes(ticker: str, threshold_pct: float = 3.0):
    """
    Big daily moves (> threshold_pct) in the last year, each with:
      - what the whole market (S&P 500) did that day
      - the closest news headline (recent news, or a dated Google News search for older spikes)
      - a plain-English 'driver' line
    """
    t = ticker.upper()
    key = f"spikes:{t}:{threshold_pct}"
    hit = _NEWS_CACHE.get(key)
    if hit and time.time() - hit[0] < 3600:
        return hit[1]
    try:
        hist = yf.Ticker(t).history(period="1y")
        if hist.empty:
            return {"spikes": [], "ticker": t}
        closes = hist["Close"]
        dates = [str(d)[:10] for d in hist.index]
        spy_map = {}
        try:
            spy = yf.Ticker("SPY").history(period="1y")["Close"]
            sd = [str(d)[:10] for d in spy.index]
            for i in range(1, len(spy)):
                spy_map[sd[i]] = (float(spy.iloc[i]) - float(spy.iloc[i - 1])) / float(spy.iloc[i - 1]) * 100
        except Exception:
            pass

        spikes = []
        for i in range(1, len(closes)):
            prev, cur = float(closes.iloc[i - 1]), float(closes.iloc[i])
            if prev <= 0:
                continue
            chg = (cur - prev) / prev * 100
            if abs(chg) < threshold_pct:
                continue
            mkt = spy_map.get(dates[i])
            spikes.append({"date": dates[i], "price": round(cur, 2), "prev_price": round(prev, 2),
                           "change_pct": round(chg, 2), "direction": "up" if chg > 0 else "down",
                           "market_change_pct": round(mkt, 2) if mkt is not None else None,
                           "reason": None, "reason_url": None, "reason_source": None})
        spikes.sort(key=lambda x: x["date"], reverse=True)
        spikes = spikes[:20]

        # 1) recent spikes: match against current news (within 2 days)
        recent = _fetch_news(t, 20)
        for sp in spikes:
            st = datetime.strptime(sp["date"], "%Y-%m-%d").timestamp()
            best, delta = None, 2 * 86400
            for a in recent:
                if a.get("published") and abs(float(a["published"]) - st) < delta:
                    best, delta = a, abs(float(a["published"]) - st)
            if best:
                sp["reason"], sp["reason_url"], sp["reason_source"] = best["title"], best.get("url"), best.get("source")

        # 2) older spikes (Yahoo only keeps about a week of news): a dated Google News search for every spike,
        #    by ticker or company name, 2 then 4 days either side, closest headline to the day
        todo = [sp for sp in spikes if not sp["reason"]]
        if todo:
            name = _spike_company(t)
            with _NuPool(max_workers=6) as pool:
                for sp, res in zip(todo, pool.map(lambda x: _spike_headline(t, name, x["date"]), todo)):
                    if res:
                        sp["reason"], sp["reason_url"], sp["reason_source"] = res["reason"], res["reason_url"], res["reason_source"]

        # 3) plain-English driver
        for sp in spikes:
            m = sp["market_change_pct"]
            c = sp["change_pct"]
            if m is None:
                drv = ""
            elif (m > 0) != (c > 0) and abs(m) >= 0.5:
                drv = f"Stock-specific - it moved against the market (S&P 500 {m:+.1f}% that day)"
            elif abs(m) >= 1.5 and abs(m) >= 0.5 * abs(c):
                drv = f"Market-wide move - the S&P 500 was {m:+.1f}% that day"
            elif abs(c) - abs(m) >= 2:
                drv = f"Mostly stock-specific (S&P 500 only {m:+.1f}% that day)"
            else:
                drv = f"Mixed - market (S&P 500 {m:+.1f}%) and company news both played a part"
            sp["driver"] = drv

        out = {"spikes": spikes, "ticker": t}
        _NEWS_CACHE[key] = (time.time(), out)
        return out
    except Exception as e:
        return {"spikes": [], "error": str(e)}


# === ECONOMIC CALENDAR (start) ===
# Key US economic events for any month (YYYY-MM). Dates follow the official release
# patterns (FOMC dates are the Fed's published schedule). "Previous" and "Actual"
# values come live from FRED (St. Louis Fed) - free, no API key.
from datetime import date as _ed_date, timedelta as _ed_td
import calendar as _ed_cal
import csv as _ed_csv
import io as _ed_io
import urllib.request as _ed_req
from concurrent.futures import ThreadPoolExecutor as _EdPool

FOMC_DECISIONS = {  # second day of each meeting (decision at 2:00 PM ET)
    2026: ["01-28", "03-18", "04-29", "06-17", "07-29", "09-16", "10-28", "12-09"],
    2027: ["01-27", "03-17", "04-28", "06-09", "07-28", "09-15", "10-27", "12-08"],
}

ECO_INFO = {
    "nfp": ("Non-Farm Payrolls", "high", "employment",
            "How many jobs the US economy added last month (excluding farm workers). The single biggest monthly market mover: strong numbers can push yields and the dollar up and reduce the chance of Fed rate cuts; weak numbers do the opposite."),
    "unemp": ("Unemployment Rate", "high", "employment",
              "The share of people who want a job but can't find one. A rising rate signals a slowing economy and makes Fed rate cuts more likely; a falling rate signals strength."),
    "adp": ("ADP Employment Change", "medium", "employment",
            "Private-sector job gains measured by payroll company ADP, released two days before the official jobs report. Traders use it as an early hint for Non-Farm Payrolls."),
    "cpi": ("CPI Inflation (YoY)", "high", "inflation",
            "How much consumer prices rose compared with a year ago. The Fed targets about 2% inflation, so a hotter-than-expected CPI can push rate cuts further away and hit stocks, especially tech."),
    "core_cpi": ("Core CPI (YoY)", "high", "inflation",
                 "CPI without food and energy, which jump around a lot. The Fed watches core inflation closely because it shows the underlying trend."),
    "ppi": ("PPI - Producer Prices (MoM)", "medium", "inflation",
            "Change in prices businesses receive for their goods and services. Rising producer prices often feed through to consumer prices a few months later."),
    "retail": ("Retail Sales (MoM)", "high", "consumer",
               "Monthly change in what Americans spend in shops and online. Consumer spending is about two-thirds of the US economy, so this is a key growth signal."),
    "housing": ("Housing Starts", "low", "housing",
                "Number of new homes builders started (annual rate). A gauge of the housing market, which is very sensitive to mortgage rates."),
    "claims": ("Initial Jobless Claims", "medium", "employment",
               "How many people filed for unemployment benefits for the first time last week. A rising trend is an early warning of layoffs."),
    "ism_mfg": ("ISM Manufacturing PMI", "high", "pmi",
                "Survey of factory purchasing managers. Above 50 means manufacturing is growing, below 50 means it is shrinking."),
    "ism_svc": ("ISM Services PMI", "medium", "pmi",
                "Same survey for the services sector, which is most of the US economy. Above 50 = growing, below 50 = shrinking."),
    "cb_conf": ("CB Consumer Confidence", "medium", "consumer",
                "The Conference Board's survey of how confident households feel about the economy and jobs. Confident consumers tend to spend more."),
    "umich": ("UMich Consumer Sentiment (Prelim)", "medium", "consumer",
              "University of Michigan survey of consumer mood and inflation expectations. The Fed watches the inflation-expectations part closely."),
    "gdp": ("GDP Growth Rate (QoQ, annualised)", "high", "gdp",
            "How fast the US economy grew last quarter, at an annual rate. Two negative quarters in a row is a common definition of recession."),
    "pce": ("PCE Price Index (YoY)", "high", "inflation",
            "The Fed's preferred inflation measure - prices of everything consumers buy. It feeds directly into Fed rate decisions."),
    "core_pce": ("Core PCE Price Index (YoY)", "high", "inflation",
                 "PCE without food and energy. This is the exact number the Fed's 2% inflation target refers to."),
    "fomc_begin": ("FOMC Meeting Begins", "medium", "central_bank",
                   "First day of the Federal Reserve's two-day policy meeting. No announcement today - markets often trade cautiously ahead of the decision."),
    "fomc": ("FOMC Rate Decision", "high", "central_bank",
             "The Federal Reserve announces its interest-rate target, followed by the Fed Chair's press conference. The most important scheduled event for markets: rate moves affect borrowing costs, the dollar and stock valuations."),
    "fomc_min": ("FOMC Meeting Minutes", "medium", "central_bank",
                 "Detailed notes from the Fed's meeting three weeks earlier. Markets read them for hints about the next rate move."),
    "holiday": ("", "low", "holiday",
                "US stock markets (NYSE and Nasdaq) are closed today. No trading and usually no economic data releases."),
}

# FRED series for live Previous / Actual values
FRED_SERIES = {"nfp": "PAYEMS", "unemp": "UNRATE", "adp": "ADPMNUSNERSA", "cpi": "CPIAUCSL",
               "core_cpi": "CPILFESL", "ppi": "PPIFIS", "retail": "RSAFS", "housing": "HOUST",
               "claims": "ICSA", "umich": "UMCSENT", "gdp": "A191RL1Q225SBEA", "pce": "PCEPI",
               "core_pce": "PCEPILFE", "fomc": "DFEDTARU", "fomc_low": "DFEDTARL"}

_FRED_CACHE = {}
_FRED_TTL = 6 * 3600
_FRED_FAIL = {}          # series_id -> time of last failed download
_FRED_RETRY = 30 * 60   # wait 30 min before trying an unreachable FRED series again
_ECO_CACHE = {}
_ECO_TTL = 3 * 3600


def _fred_series(series_id):
    """{ 'YYYY-MM-DD': float } for a FRED series (cached)."""
    hit = _FRED_CACHE.get(series_id)
    if hit and time.time() - hit[0] < _FRED_TTL:
        return hit[1]
    fail = _FRED_FAIL.get(series_id)
    if fail and time.time() - fail < _FRED_RETRY:
        return hit[1] if hit else {}   # FRED was unreachable a moment ago - don't wait on it again yet
    url = f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={series_id}"
    try:
        req = _ed_req.Request(url)      # Python's own client name: FRED never answers one that claims to be a browser ("Mozilla/...")
        with _ed_req.urlopen(req, timeout=10) as resp:
            text = resp.read().decode("utf-8", "ignore")
        rows = list(_ed_csv.reader(_ed_io.StringIO(text)))
        data = {}
        for r in rows[1:]:
            if len(r) >= 2:
                try:
                    data[r[0][:10]] = float(r[1])
                except ValueError:
                    continue
        if data:
            _FRED_CACHE[series_id] = (time.time(), data)
        return data
    except Exception as e:
        print(f"[eco] FRED {series_id}: could not load ({type(e).__name__})")
        _FRED_FAIL[series_id] = time.time()
        return hit[1] if hit else {}


def _ed_month_shift(y, m, k):
    m2 = m + k
    y2 = y + (m2 - 1) // 12
    m2 = (m2 - 1) % 12 + 1
    return y2, m2


def _ed_obs(y, m):
    return f"{y}-{m:02d}-01"


def _ed_holidays(y):
    def observed(d):
        if d.weekday() == 5:
            return d - _ed_td(days=1)
        if d.weekday() == 6:
            return d + _ed_td(days=1)
        return d

    def nth(m, wd, n):
        d = _ed_date(y, m, 1)
        d += _ed_td(days=(wd - d.weekday()) % 7)
        return d + _ed_td(weeks=n - 1)

    def last(m, wd):
        d = _ed_date(y, m, _ed_cal.monthrange(y, m)[1])
        return d - _ed_td(days=(d.weekday() - wd) % 7)

    a = y % 19; b = y // 100; c = y % 100; d_ = b // 4; e = b % 4
    f = (b + 8) // 25; g = (b - f + 1) // 3; h = (19 * a + b - d_ - g + 15) % 30
    i = c // 4; k = c % 4; l = (32 + 2 * e + 2 * i - h - k) % 7; mm = (a + 11 * h + 22 * l) // 451
    easter = _ed_date(y, (h + l - 7 * mm + 114) // 31, ((h + l - 7 * mm + 114) % 31) + 1)
    return {
        observed(_ed_date(y, 1, 1)): "New Year's Day (Market Closed)",
        nth(1, 0, 3): "Martin Luther King Jr. Day (Market Closed)",
        nth(2, 0, 3): "Presidents' Day (Market Closed)",
        easter - _ed_td(days=2): "Good Friday (Market Closed)",
        last(5, 0): "Memorial Day (Market Closed)",
        observed(_ed_date(y, 6, 19)): "Juneteenth (Market Closed)",
        observed(_ed_date(y, 7, 4)): "Independence Day (Market Closed)",
        nth(9, 0, 1): "Labor Day (Market Closed)",
        nth(11, 3, 4): "Thanksgiving (Market Closed)",
        observed(_ed_date(y, 12, 25)): "Christmas Day (Market Closed)",
    }


def _build_eco_month(y, m):
    hol = {}
    for yy in (y - 1, y, y + 1):
        hol.update(_ed_holidays(yy))

    def bizday(d):
        return d.weekday() < 5 and d not in hol

    def nth_wd(wd, n):
        d = _ed_date(y, m, 1)
        d += _ed_td(days=(wd - d.weekday()) % 7)
        return d + _ed_td(weeks=n - 1)

    def last_wd(wd):
        d = _ed_date(y, m, _ed_cal.monthrange(y, m)[1])
        return d - _ed_td(days=(d.weekday() - wd) % 7)

    def nth_biz(n):
        d, c = _ed_date(y, m, 1), 0
        while True:
            if bizday(d):
                c += 1
                if c == n:
                    return d
            d += _ed_td(days=1)

    def on_or_after(day, wd=None):
        d = _ed_date(y, m, day)
        while (wd is not None and d.weekday() != wd) or not bizday(d):
            d += _ed_td(days=1)
        return d

    def biz_back(d):
        while not bizday(d):
            d -= _ed_td(days=1)
        return d

    ev = []  # (date, time, key, ref)

    nfp_day = biz_back(nth_wd(4, 1))
    ev += [(nth_biz(1), "10:00 AM ET", "ism_mfg", None),
           (nth_biz(3), "10:00 AM ET", "ism_svc", None),
           (biz_back(nfp_day - _ed_td(days=2)), "8:15 AM ET", "adp", ("m", -1)),
           (nfp_day, "8:30 AM ET", "nfp", ("m", -1)),
           (nfp_day, "8:30 AM ET", "unemp", ("m", -1))]
    # ADP comes out 2 days before NFP; next month's ADP can fall at the end of this month
    ny, nm = _ed_month_shift(y, m, 1)
    nd = _ed_date(ny, nm, 1)
    nd += _ed_td(days=(4 - nd.weekday()) % 7)
    nd = biz_back(nd)
    adp_next = biz_back(nd - _ed_td(days=2))
    if (adp_next.year, adp_next.month) == (y, m):
        ev.append((adp_next, "8:15 AM ET", "adp", ("m", 0)))
    cpi_day = on_or_after(10, 2)
    ev += [(cpi_day, "8:30 AM ET", "cpi", ("m", -1)),
           (cpi_day, "8:30 AM ET", "core_cpi", ("m", -1)),
           (on_or_after(cpi_day.day + 1), "8:30 AM ET", "ppi", ("m", -1)),
           (on_or_after(15), "8:30 AM ET", "retail", ("m", -1)),
           (on_or_after(17), "8:30 AM ET", "housing", ("m", -1)),
           (biz_back(nth_wd(4, 2)), "10:00 AM ET", "umich", ("m", 0)),
           (biz_back(last_wd(1)), "10:00 AM ET", "cb_conf", None),
           (biz_back(last_wd(4)), "8:30 AM ET", "pce", ("m", -1)),
           (biz_back(last_wd(4)), "8:30 AM ET", "core_pce", ("m", -1))]
    stage = {1: "Advance", 4: "Advance", 7: "Advance", 10: "Advance",
             2: "Second Estimate", 5: "Second Estimate", 8: "Second Estimate", 11: "Second Estimate"}.get(m, "Third Estimate")
    back = {"Advance": -3, "Second Estimate": -4, "Third Estimate": -5}[stage]
    ev.append((biz_back(last_wd(3)), "8:30 AM ET", "gdp", ("q", back, stage)))
    d = nth_wd(3, 1)
    while d.month == m:  # weekly jobless claims, every Thursday
        if bizday(d):
            ev.append((d, "8:30 AM ET", "claims", ("w", d - _ed_td(days=5))))
        d += _ed_td(days=7)

    for yy in (y - 1, y):
        for md in FOMC_DECISIONS.get(yy, []):
            dec = _ed_date(yy, int(md[:2]), int(md[3:]))
            if (dec.year, dec.month) == (y, m):
                ev.append((dec - _ed_td(days=1), "All day", "fomc_begin", None))
                ev.append((dec, "2:00 PM ET", "fomc", ("fed", dec)))
            mins = dec + _ed_td(days=21)
            if (mins.year, mins.month) == (y, m):
                ev.append((mins, "2:00 PM ET", "fomc_min", None))
    # FOMC "begins" can fall in the previous month's last day - handle next month's first decision too
    for md in FOMC_DECISIONS.get(y + (1 if m == 12 else 0), []):
        dec = _ed_date(y + (1 if m == 12 else 0), int(md[:2]), int(md[3:]))
        begin = dec - _ed_td(days=1)
        if (begin.year, begin.month) == (y, m) and (dec.year, dec.month) != (y, m):
            ev.append((begin, "All day", "fomc_begin", None))

    ev = [e for e in ev if (e[0].year, e[0].month) == (y, m)]
    holiday_rows = [(d, name) for d, name in hol.items() if (d.year, d.month) == (y, m)]

    # Live values from FRED (fetched in parallel, only what this month needs)
    keys = {k for _, _, k, ref in ev if ref and k in FRED_SERIES}
    if "fomc" in keys:
        keys.add("fomc_low")
    with _EdPool(max_workers=8) as pool:
        series = dict(zip(keys, pool.map(lambda k: _fred_series(FRED_SERIES[k]), keys)))

    today = _ed_date.today()

    def val(key, obs):
        return series.get(key, {}).get(obs)

    def fmt_value(key, ref):
        """Return (value for this release, value for the release before) as display strings."""
        kind = ref[0]
        if kind == "m":
            ry, rm = _ed_month_shift(y, m, ref[1])
            py, pm = _ed_month_shift(ry, rm, -1)
            cur, prev = (ry, rm), (py, pm)

            def one(yy, mm):
                o = _ed_obs(yy, mm)
                if key in ("cpi", "core_cpi", "pce", "core_pce"):
                    a, b = val(key, o), val(key, _ed_obs(yy - 1, mm))
                    return f"{(a / b - 1) * 100:.1f}%" if a and b else None
                if key in ("ppi", "retail"):
                    py2, pm2 = _ed_month_shift(yy, mm, -1)
                    a, b = val(key, o), val(key, _ed_obs(py2, pm2))
                    return f"{(a / b - 1) * 100:+.1f}%" if a and b else None
                if key in ("nfp", "adp"):
                    py2, pm2 = _ed_month_shift(yy, mm, -1)
                    a, b = val(key, o), val(key, _ed_obs(py2, pm2))
                    if a is None or b is None:
                        return None
                    diff = (a - b) if key == "nfp" else (a - b) / 1000
                    return f"{diff:+,.0f}K"
                if key == "unemp":
                    a = val(key, o)
                    return f"{a:.1f}%" if a is not None else None
                if key == "housing":
                    a = val(key, o)
                    return f"{a:,.0f}K" if a is not None else None
                if key == "umich":
                    a = val(key, o)
                    return f"{a:.1f}" if a is not None else None
                return None
            return one(*cur), one(*prev)
        if kind == "q":
            ry, rm = _ed_month_shift(y, m, ref[1])
            py, pm = _ed_month_shift(ry, rm, -3)
            f = lambda yy, mm: (f"{val('gdp', _ed_obs(yy, mm)):.1f}%" if val('gdp', _ed_obs(yy, mm)) is not None else None)
            return f(ry, rm), f(py, pm)
        if kind == "w":
            sat = ref[1]
            f = lambda d: (f"{val('claims', d.isoformat()) / 1000:,.0f}K" if val('claims', d.isoformat()) is not None else None)
            return f(sat), f(sat - _ed_td(days=7))
        if kind == "fed":
            dec = ref[1]
            up, lo = series.get("fomc", {}), series.get("fomc_low", {})

            def rate_on(d, after):
                for i in range(0, 10 if after else 400):
                    dd = (d + _ed_td(days=i)) if after else (d - _ed_td(days=i))
                    k = dd.isoformat()
                    if k in up and k in lo:
                        return f"{lo[k]:.2f}-{up[k]:.2f}%"
                return None
            return rate_on(dec + _ed_td(days=1), True), rate_on(dec - _ed_td(days=1), False)
        return None, None

    out = []
    for d, t, key, ref in ev:
        name, impact, cat, desc = ECO_INFO[key]
        if key == "gdp":
            name = f"GDP Growth Rate QoQ ({ref[2]})"
        actual = previous = None
        if ref:
            cur, prev = fmt_value(key, ref)
            previous = prev
            if d <= today:
                actual = cur
        out.append({
            "date": d.isoformat(), "time": t, "event": name, "country": "US",
            "impact": impact, "category": cat, "description": desc,
            "actual": actual or "\u2014", "estimate": "\u2014", "previous": previous or "\u2014",
            "result": None, "unit": "", "key": key,
        })
    for d, name in holiday_rows:
        out.append({
            "date": d.isoformat(), "time": "All day", "event": name, "country": "US",
            "impact": "low", "category": "holiday", "description": ECO_INFO["holiday"][3],
            "actual": "\u2014", "estimate": "\u2014", "previous": "\u2014", "result": None, "unit": "", "key": "holiday",
        })
    order = {"high": 0, "medium": 1, "low": 2}
    tkey = lambda s: (0, 0) if s == "All day" else (1, int(s.split(":")[0]) % 12 + (12 if "PM" in s else 0))
    out.sort(key=lambda e: (e["date"], tkey(e["time"]), order[e["impact"]]))
    return out


@app.get("/api/economic-calendar")
def get_economic_calendar(month: str = ""):
    """Economic events for a month (YYYY-MM). Defaults to the current month."""
    try:
        if month:
            y, m = (int(x) for x in month.split("-"))
            if not (1 <= m <= 12 and 2000 <= y <= 2100):
                raise ValueError
        else:
            t = _ed_date.today()
            y, m = t.year, t.month
    except Exception:
        return {"events": [], "error": "Invalid month - use YYYY-MM, e.g. 2026-10"}
    key = f"{y}-{m:02d}"
    hit = _ECO_CACHE.get(key)
    if hit and time.time() - hit[0] < _ECO_TTL:
        return {"events": hit[1], "month": key}
    try:
        events = _build_eco_month(y, m)
        _ECO_CACHE[key] = (time.time(), events)
        return {"events": events, "month": key}
    except Exception as e:
        print(f"Economic calendar error: {e}")
        return {"events": [], "error": "Could not build the economic calendar right now."}
# === ECONOMIC CALENDAR (end) ===


# === DIVIDENDS (start) ===
# Feeds the Dividends tab in the stock popup: verdict banner, 5 tiles,
# annual bar chart, recent payments table.
_DIV_CACHE = {}
_DIV_TTL = 3600  # seconds


def _div_safe(v):
    try:
        f = float(v)
        return f if f == f else None  # drop NaN
    except Exception:
        return None


def _build_dividends(t):
    tk = yf.Ticker(t)
    try:
        info = tk.info or {}
    except Exception:
        info = {}
    try:
        divs = tk.dividends
    except Exception:
        divs = None

    payments = []
    if divs is not None and len(divs):
        for dt, amt in divs.items():
            a = _div_safe(amt)
            if a and a > 0:
                payments.append((dt.strftime("%Y-%m-%d"), a))
    payments.sort()

    today = datetime.now()
    year_ago = datetime.fromtimestamp(today.timestamp() - 365 * 86400).strftime("%Y-%m-%d")
    recent_12m = [a for d, a in payments if d >= year_ago]
    # Still paying? (a payment within roughly the last 15 months)
    active_cutoff = datetime.fromtimestamp(today.timestamp() - 450 * 86400).strftime("%Y-%m-%d")
    active = bool(payments) and payments[-1][0] >= active_cutoff

    if not payments or not active:
        return {"ticker": t, "pays_dividend": False,
                "verdict": f"{t} does not currently pay a dividend.", "verdict_type": "none"}

    # Annual totals for complete calendar years (the current year is still in progress)
    by_year = {}
    for d, a in payments:
        y = int(d[:4])
        by_year[y] = by_year.get(y, 0.0) + a
    full_years = sorted(y for y in by_year if y < today.year)
    annual_history = [{"year": y, "total": round(by_year[y], 4)} for y in full_years][-10:]

    # Consecutive years of increases, counting back from the last full year
    streak = 0
    for i in range(len(full_years) - 1, 0, -1):
        y, prev = full_years[i], full_years[i - 1]
        if y - prev != 1 or by_year[y] <= by_year[prev] * 1.001:
            break
        streak += 1

    n12 = len(recent_12m)
    frequency = ("Monthly" if n12 >= 10 else "Quarterly" if n12 >= 3 else
                 "Semi-annual" if n12 == 2 else "Annual" if n12 == 1 else "Irregular")

    annual_rate = _div_safe(info.get("dividendRate")) or (round(sum(recent_12m), 4) if recent_12m else None)
    price = (_div_safe(info.get("currentPrice")) or _div_safe(info.get("regularMarketPrice"))
             or _div_safe(info.get("previousClose")))
    if not price:
        try:
            h = tk.history(period="5d")
            price = float(h["Close"].iloc[-1]) if not h.empty else None
        except Exception:
            price = None
    yield_pct = round(annual_rate / price * 100, 2) if annual_rate and price else None
    five_yr = _div_safe(info.get("fiveYearAvgDividendYield"))  # Yahoo already gives this in %
    payout = _div_safe(info.get("payoutRatio"))
    payout_pct = round(payout * 100, 1) if payout is not None and payout > 0 else None

    ex_ts = info.get("exDividendDate")
    ex_date = None
    if ex_ts:
        try:
            ex_date = datetime.fromtimestamp(int(ex_ts)).strftime("%Y-%m-%d")
        except Exception:
            ex_date = None
    if not ex_date:
        ex_date = payments[-1][0]

    # Change in the last full year vs the year before
    last_change = None
    if len(full_years) >= 2 and full_years[-1] - full_years[-2] == 1 and by_year[full_years[-2]] > 0:
        last_change = (by_year[full_years[-1]] - by_year[full_years[-2]]) / by_year[full_years[-2]] * 100

    # Plain-English verdict
    amt = f"${annual_rate:.2f} per share a year" if annual_rate else "a dividend"
    yld = f" (a {yield_pct:.2f}% yield)" if yield_pct else ""
    base = f"{t} pays {amt}{yld}, {frequency.lower()}."
    if payout_pct is not None and payout_pct > 100:
        vtype = "warning"
        why = f" It is paying out {payout_pct:.0f}% of its profits - more than it earns - so the dividend could be cut if profits don't recover."
    elif last_change is not None and last_change < -10:
        vtype = "warning"
        why = f" It cut its dividend by {abs(last_change):.0f}% in {full_years[-1]}, which usually signals pressure on profits or cash flow."
    elif streak >= 10:
        vtype = "strong"
        why = f" Dividend champion - it has raised its dividend {streak} years in a row"
        why += f" and pays out {payout_pct:.0f}% of profits, so the payment looks well covered." if payout_pct is not None and payout_pct < 80 else "."
    elif streak >= 3:
        vtype = "good"
        why = f" Reliable grower - it has raised its dividend {streak} years in a row"
        why += f" while paying out {payout_pct:.0f}% of profits." if payout_pct is not None else "."
    elif last_change is not None and abs(last_change) <= 2:
        vtype = "flat"
        why = " The dividend has stayed about the same as last year - steady income, but not growing."
    else:
        vtype = "ok"
        why = " It pays a regular dividend"
        why += f" and paid out {payout_pct:.0f}% of profits." if payout_pct is not None else "."
        if payout_pct is not None and payout_pct >= 80:
            why = f" It pays a regular dividend, but uses {payout_pct:.0f}% of profits to do it, which leaves little room if earnings fall."

    recent_payments = [{"date": d, "amount": round(a, 4)} for d, a in reversed(payments[-8:])]

    return {
        "ticker": t,
        "company": info.get("longName") or info.get("shortName") or t,
        "pays_dividend": True,
        "verdict": base + why,
        "verdict_type": vtype,
        "streak_years": streak,
        "annual_rate": round(annual_rate, 4) if annual_rate else None,
        "yield_pct": yield_pct,
        "five_yr_avg_yield": round(five_yr, 2) if five_yr else None,
        "payout_ratio": payout_pct,
        "ex_date": ex_date,
        "frequency": frequency,
        "annual_history": annual_history,
        "recent_payments": recent_payments,
    }


@app.get("/api/stocks/{ticker}/dividends")
def get_stock_dividends(ticker: str):
    t = ticker.strip().upper()
    hit = _DIV_CACHE.get(t)
    if hit and time.time() - hit[0] < _DIV_TTL:
        return hit[1]
    try:
        data = _build_dividends(t)
        _DIV_CACHE[t] = (time.time(), data)
        return data
    except Exception as e:
        print(f"Dividends error for {t}: {e}")
        return {"ticker": t, "error": str(e)}
# === DIVIDENDS (end) ===


# === PORTFOLIO & TRANSACTIONS (start) ===
# Reads the portfolio / transactions tables (quantity, avg_buy_price, buy_date ...)
# and returns the fields the Portfolio and Transactions tabs use.
def _pf_db():
    return get_db()      # the one connection path (see get_db): same settings, and safe when many requests connect at once


def _pf_rows(sql, params=None):
    conn = _pf_db()
    cur = conn.cursor(dictionary=True)
    cur.execute(sql, params or [])
    rows = cur.fetchall()
    cur.close()
    conn.close()
    out = []
    for row in rows:
        r = {}
        for k, v in row.items():
            if v is None:
                r[k] = None
            elif hasattr(v, "isoformat"):
                r[k] = str(v)[:10]
            elif hasattr(v, "__float__") and not isinstance(v, (int, bool)):
                r[k] = float(v)
            else:
                r[k] = v
        out.append(r)
    return out


# GET /api/portfolio, /api/portfolio/summary, /api/transactions and /api/transactions/summary are answered by the
# account-aware versions earlier in this file. They return every field this tab reads (and more), for the signed-in
# person only. The two forms below keep their original URLs and replies, but save through the same validated,
# per-account code as POST /api/portfolio and POST /api/transactions.
@app.post("/api/portfolio/add")
def add_portfolio(ticker: str, quantity: float, avg_buy_price: float, buy_date: str, user_id: int = Depends(current_user_id)):
    try:
        result = portfolio.add_holding(user_id, ticker, quantity, avg_buy_price, buy_date)
        return {"success": True, "message": result["message"]}
    except portfolio.PortfolioError as e:
        return {"success": False, "message": e.message}
    except Exception:
        log.exception("Add holding failed")
        return {"success": False, "message": "Could not add: something went wrong saving that."}


@app.post("/api/transactions/add")
def add_transaction(ticker: str, transaction_type: str, quantity: float, price: float, transaction_date: str, notes: str = "",
                    user_id: int = Depends(current_user_id)):
    ttype = transaction_type.strip().upper()
    if ttype not in ("BUY", "SELL"):
        return {"success": False, "message": "Type must be BUY or SELL"}
    try:
        result = portfolio.add_transaction(user_id, ticker, ttype, quantity, price, transaction_date, notes)
        return {"success": True, "message": result["message"]}
    except portfolio.PortfolioError as e:
        return {"success": False, "message": e.message}
    except Exception:
        log.exception("Add transaction failed")
        return {"success": False, "message": "Could not add: something went wrong saving that."}
# === PORTFOLIO & TRANSACTIONS (end) ===


# === PORTFOLIO vs S&P 500 BENCHMARK (start) ===
@app.get("/api/portfolio/benchmark")
def portfolio_benchmark(user_id: int = Depends(current_user_id)):
    """Compare portfolio performance vs S&P 500 (SPY)."""
    try:
        import yfinance as yf
        import pandas as pd
        from datetime import date, timedelta

        conn = get_db()
        cur = conn.cursor(dictionary=True)
        cur.execute("SELECT * FROM portfolio WHERE user_id = %s", (user_id,))
        rows = cur.fetchall()
        tickers = sorted({str(r.get("ticker") or "").upper() for r in rows if r.get("ticker")})
        live = {}
        if tickers:
            ph = ",".join(["%s"] * len(tickers))
            cur.execute(
                f"SELECT ticker, current_price, company_name, sector FROM stocks_live WHERE ticker IN ({ph})",
                tickers,
            )
            for r in cur.fetchall():
                live[str(r["ticker"]).upper()] = r
        cur.close()
        conn.close()

        def pick(row, *names):
            for n in names:
                if n in row and row[n] is not None:
                    return row[n]
            return None

        holdings = []
        for r in rows:
            t = str(r.get("ticker") or "").upper()
            qty = float(pick(r, "quantity", "shares", "qty") or 0)
            avg = float(pick(r, "avg_buy_price", "avg_cost", "buy_price", "avg_price") or 0)
            if not t or qty <= 0 or avg <= 0:
                continue
            bd = pick(r, "buy_date", "date_added", "purchase_date", "added_at", "added_on", "created_at")
            bd = str(bd)[:10] if bd else None
            info = live.get(t, {})
            holdings.append({
                "ticker": t, "quantity": qty, "avg_buy_price": avg, "buy_date": bd,
                "current_price": float(info["current_price"]) if info.get("current_price") else None,
                "company_name": info.get("company_name") or t,
                "sector": info.get("sector") or "",
            })

        if not holdings:
            return {"error": "No holdings found"}

        dates = [h["buy_date"] for h in holdings if h["buy_date"]]
        start_date = min(dates) if dates else (date.today() - timedelta(days=365)).strftime("%Y-%m-%d")
        for h in holdings:
            if not h["buy_date"]:
                h["buy_date"] = start_date

        def clean(hist):
            s = hist["Close"].copy()
            idx = s.index
            if getattr(idx, "tz", None) is not None:
                idx = idx.tz_localize(None)
            s.index = idx.normalize()
            return s[~s.index.duplicated(keep="last")]

        # S&P 500 via SPY
        spy_hist = yf.Ticker("SPY").history(start=start_date)
        if spy_hist.empty:
            return {"error": "Could not fetch S&P 500 data"}
        spy = clean(spy_hist)
        spy_start = float(spy.iloc[0])
        spy_current = float(spy.iloc[-1])
        spy_return = round((spy_current - spy_start) / spy_start * 100, 2)

        # Real daily prices for every holding, lined up on SPY trading days
        closes = {}
        for t in sorted({h["ticker"] for h in holdings}):
            try:
                hist = yf.Ticker(t).history(start=start_date)
                if not hist.empty:
                    closes[t] = clean(hist).reindex(spy.index).ffill()
            except Exception:
                continue

        total_invested = 0.0
        total_current = 0.0
        holdings_data = []
        for h in holdings:
            price = h["current_price"]
            if price is None and h["ticker"] in closes:
                last = closes[h["ticker"]].dropna()
                price = float(last.iloc[-1]) if len(last) else None
            if price is None:
                continue
            invested = h["quantity"] * h["avg_buy_price"]
            current_val = h["quantity"] * price
            total_invested += invested
            total_current += current_val
            stock_return = round((price - h["avg_buy_price"]) / h["avg_buy_price"] * 100, 2)

            # What SPY did from this stock's own buy date
            try:
                spy_at_buy = float(spy[spy.index >= pd.Timestamp(h["buy_date"])].iloc[0])
                spy_stock_return = round((spy_current - spy_at_buy) / spy_at_buy * 100, 2)
            except Exception:
                spy_stock_return = spy_return

            holdings_data.append({
                "ticker": h["ticker"],
                "company_name": h["company_name"],
                "sector": h["sector"],
                "stock_return": stock_return,
                "spy_return": spy_stock_return,
                "difference": round(stock_return - spy_stock_return, 2),
                "beating": stock_return > spy_stock_return,
                "invested": round(invested, 2),
                "current_value": round(current_val, 2),
            })

        portfolio_return = round((total_current - total_invested) / total_invested * 100, 2) if total_invested > 0 else 0
        difference = round(portfolio_return - spy_return, 2)

        # Daily portfolio line: on each day, value of the holdings bought by then
        # vs what was paid for those holdings
        combined_chart = []
        spy_chart = []
        for d in spy.index:
            ds = d.strftime("%Y-%m-%d")
            s_ret = round((float(spy[d]) - spy_start) / spy_start * 100, 2)
            spy_chart.append({"date": ds, "spy_return": s_ret})
            value = cost = 0.0
            for h in holdings:
                if h["buy_date"] > ds or h["ticker"] not in closes:
                    continue
                px = closes[h["ticker"]].get(d)
                if px is None or pd.isna(px):
                    continue
                value += h["quantity"] * float(px)
                cost += h["quantity"] * h["avg_buy_price"]
            if cost > 0:
                combined_chart.append({
                    "date": ds,
                    "portfolio_return": round((value - cost) / cost * 100, 2),
                    "spy_return": s_ret,
                })

        return {
            "portfolio_return": portfolio_return,
            "spy_return": spy_return,
            "difference": difference,
            "beating_market": portfolio_return > spy_return,
            "total_invested": round(total_invested, 2),
            "total_current": round(total_current, 2),
            "start_date": start_date,
            "holdings": holdings_data,
            "spy_chart": spy_chart[-252:],
            "combined_chart": combined_chart[-252:],
        }
    except Exception as e:
        print(f"Benchmark error: {e}")
        return {"error": str(e)}
# === PORTFOLIO vs S&P 500 BENCHMARK (end) ===


# === PRICE ALERTS & NOTIFICATIONS (start) ===
# Price alerts (set / list / delete / check) and the notification feed used by
# the dashboard for desktop notifications:
#   - price alert set + price alert reached
#   - important market news
#   - economic events: today's list, 15-minute reminder, result released
from datetime import timezone as _al_tz, timedelta as _al_td

_AL_COLS = {
    "company_name": "VARCHAR(200)",
    "condition_type": "VARCHAR(10) NOT NULL DEFAULT 'above'",
    "price_at_creation": "FLOAT",
    "triggered": "TINYINT(1) NOT NULL DEFAULT 0",
    "triggered_price": "FLOAT",
    "triggered_at": "DATETIME",
    "created_at": "DATETIME",
    "user_id": "INT NULL",          # whose alert it is; alerts made before accounts have none until claimed
}
_AL_STATE = {"ready": False, "cols": set()}


def _al_db():
    return get_db()


def _al_setup():
    """Create price_alerts if missing and add any missing columns (works with older table layouts)."""
    if _AL_STATE["ready"]:
        return
    db = _al_db()
    cur = db.cursor()
    try:
        cur.execute("""CREATE TABLE IF NOT EXISTS price_alerts (
            id INT AUTO_INCREMENT PRIMARY KEY,
            ticker VARCHAR(20) NOT NULL,
            company_name VARCHAR(200),
            condition_type VARCHAR(10) NOT NULL DEFAULT 'above',
            target_price FLOAT NOT NULL,
            price_at_creation FLOAT,
            triggered TINYINT(1) NOT NULL DEFAULT 0,
            triggered_price FLOAT,
            triggered_at DATETIME,
            created_at DATETIME
        )""")
        cur.execute("""SELECT COLUMN_NAME FROM INFORMATION_SCHEMA.COLUMNS
                       WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'price_alerts'""")
        have = {r[0].lower() for r in cur.fetchall()}
        for col, typ in _AL_COLS.items():
            if col not in have:
                cur.execute(f"ALTER TABLE price_alerts ADD COLUMN {col} {typ}")
                have.add(col)
                if col == "condition_type" and "alert_type" in have:
                    # older layout stored the direction in alert_type
                    cur.execute("UPDATE price_alerts SET condition_type = LOWER(alert_type) "
                                "WHERE LOWER(alert_type) IN ('above','below')")
        cur.execute("UPDATE price_alerts SET triggered = 0 WHERE triggered IS NULL")
        db.commit()
        _AL_STATE["cols"] = have
        _AL_STATE["ready"] = True
    finally:
        cur.close()
        db.close()


def _al_live_prices(tickers):
    """{ticker: (price, last_updated)} from stocks_live (kept fresh by scheduler.py)."""
    if not tickers:
        return {}
    db = _al_db()
    cur = db.cursor()
    try:
        ph = ",".join(["%s"] * len(tickers))
        cur.execute(f"SELECT ticker, current_price, last_updated, company_name FROM stocks_live WHERE ticker IN ({ph})",
                    list(tickers))
        return {r[0]: (r[1], r[2], r[3]) for r in cur.fetchall()}
    finally:
        cur.close()
        db.close()


def _al_price_now(ticker, live):
    """Latest price: stocks_live if updated in the last 20 minutes, otherwise ask Yahoo directly."""
    row = live.get(ticker)
    if row and row[0] is not None and row[1] is not None:
        try:
            if (datetime.now() - row[1]).total_seconds() < 20 * 60:
                return float(row[0])
        except Exception:
            pass
    try:
        p = yf.Ticker(ticker).fast_info.last_price
        if p and p == p:
            return float(p)
    except Exception:
        pass
    return float(row[0]) if row and row[0] is not None else None


def _al_row(r, live=None):
    price = None
    if live is not None and r["ticker"] in live and live[r["ticker"]][0] is not None:
        price = float(live[r["ticker"]][0])
    tgt = float(r["target_price"])
    return {
        "id": r["id"],
        "ticker": r["ticker"],
        "company_name": r.get("company_name") or (live.get(r["ticker"], (None, None, None))[2] if live else None) or r["ticker"],
        "condition_type": (r.get("condition_type") or "above").lower(),
        "target_price": round(tgt, 4),
        "price_at_creation": r.get("price_at_creation"),
        "current_price": price,
        "distance_pct": round((tgt - price) / price * 100, 2) if price else None,
        "triggered": bool(r.get("triggered")),
        "triggered_price": r.get("triggered_price"),
        "triggered_at": str(r["triggered_at"]) if r.get("triggered_at") else None,
        "created_at": str(r["created_at"]) if r.get("created_at") else None,
    }


@app.get("/api/alerts")
def get_alerts(user_id: int = Depends(current_user_id)):
    """All price alerts, newest first, with today's price and distance to target."""
    try:
        _al_setup()
        db = _al_db()
        cur = db.cursor(dictionary=True)
        cur.execute("SELECT * FROM price_alerts WHERE user_id = %s ORDER BY triggered ASC, id DESC", (user_id,))
        rows = cur.fetchall()
        cur.close()
        db.close()
        live = _al_live_prices({r["ticker"] for r in rows})
        return {"alerts": [_al_row(r, live) for r in rows]}
    except Exception as e:
        print(f"[alerts] list error: {e}")
        return {"alerts": [], "error": str(e)}


@app.post("/api/alerts/create")
def create_alert(payload: dict = Body(...), user_id: int = Depends(current_user_id)):
    """Body: {ticker, target_price, condition_type: 'above'|'below'}."""
    try:
        _al_setup()
        ticker = str(payload.get("ticker") or "").strip().upper()
        cond = str(payload.get("condition_type") or "above").strip().lower()
        try:
            target = float(payload.get("target_price"))
        except (TypeError, ValueError):
            target = 0.0
        if not ticker:
            return {"status": "error", "success": False, "message": "No stock selected."}
        if cond not in ("above", "below"):
            return {"status": "error", "success": False, "message": "Condition must be 'above' or 'below'."}
        if not target or target <= 0:
            return {"status": "error", "success": False, "message": "Please enter a valid target price."}

        live = _al_live_prices({ticker})
        if ticker not in live:
            return {"status": "error", "success": False, "message": f"{ticker} is not in the database."}
        price = _al_price_now(ticker, live)
        company = live[ticker][2] or payload.get("company_name") or ticker
        if price:
            if cond == "above" and target <= price:
                return {"status": "error", "success": False,
                        "message": f"{ticker} is already at ${price:,.2f}. For an 'above' alert, pick a price higher than that."}
            if cond == "below" and target >= price:
                return {"status": "error", "success": False,
                        "message": f"{ticker} is already at ${price:,.2f}. For a 'below' alert, pick a price lower than that."}

        cols = ["ticker", "company_name", "condition_type", "target_price", "price_at_creation", "triggered", "created_at", "user_id"]
        vals = [ticker, company, cond, target, price, 0, datetime.now(), user_id]
        if "alert_type" in _AL_STATE["cols"]:
            cols.append("alert_type"); vals.append(cond)
        if "current_price" in _AL_STATE["cols"]:
            cols.append("current_price"); vals.append(price)
        db = _al_db()
        cur = db.cursor()
        cur.execute(f"INSERT INTO price_alerts ({', '.join(cols)}) VALUES ({', '.join(['%s'] * len(cols))})", vals)
        db.commit()
        new_id = cur.lastrowid
        cur.close()
        db.close()
        alert = {"id": new_id, "ticker": ticker, "company_name": company, "condition_type": cond,
                 "target_price": target, "price_at_creation": price, "current_price": price}
        word = "rises above" if cond == "above" else "falls below"
        return {"status": "success", "success": True, "id": new_id, "alert": alert,
                "message": f"You'll be notified when {ticker} {word} ${target:,.2f}"
                           + (f" (now ${price:,.2f})" if price else "")}
    except Exception as e:
        print(f"[alerts] create error: {e}")
        return {"status": "error", "success": False, "message": "Could not save the alert: " + str(e)}


@app.delete("/api/alerts/{alert_id}")
def delete_alert(alert_id: int, user_id: int = Depends(current_user_id)):
    try:
        _al_setup()
        db = _al_db()
        cur = db.cursor()
        cur.execute("DELETE FROM price_alerts WHERE id=%s AND user_id=%s", (alert_id, user_id))
        db.commit()
        n = cur.rowcount
        cur.close()
        db.close()
        return {"status": "success", "success": True, "deleted": n}
    except Exception as e:
        return {"status": "error", "success": False, "message": str(e)}


@app.get("/api/alerts/check")
def check_alerts(user_id: int = Depends(current_user_id)):
    """Checks every active alert against the latest price. Each alert fires exactly once."""
    try:
        _al_setup()
        db = _al_db()
        cur = db.cursor(dictionary=True)
        cur.execute("SELECT * FROM price_alerts WHERE triggered = 0 AND user_id = %s", (user_id,))
        rows = cur.fetchall()
        cur.close()
        db.close()
        if not rows:
            return {"triggered": [], "checked": 0}
        live = _al_live_prices({r["ticker"] for r in rows})
        fired = []
        db = _al_db()
        cur = db.cursor()
        for r in rows:
            price = _al_price_now(r["ticker"], live)
            if price is None:
                continue
            cond = (r.get("condition_type") or "above").lower()
            tgt = float(r["target_price"])
            if (cond == "above" and price >= tgt) or (cond == "below" and price <= tgt):
                # only the first caller flips triggered 0 -> 1, so two open tabs can't both notify
                cur.execute("UPDATE price_alerts SET triggered=1, triggered_price=%s, triggered_at=%s "
                            "WHERE id=%s AND triggered=0 AND user_id=%s", (price, datetime.now(), r["id"], user_id))
                if cur.rowcount == 1:
                    item = _al_row(r, live)
                    item.update({"current_price": round(price, 4), "triggered": True, "distance_pct": None,
                                 "triggered_price": round(price, 4),
                                 "triggered_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")})
                    fired.append(item)
        db.commit()
        cur.close()
        db.close()
        return {"triggered": fired, "checked": len(rows)}
    except Exception as e:
        print(f"[alerts] check error: {e}")
        return {"triggered": [], "error": str(e)}


# ---- notification feed: important market news + economic events ----
_NT_KEYWORDS = [
    # central banks & rates
    r"\bfed\b", r"federal reserve", r"\bpowell\b", r"\bfomc\b", r"rate cut", r"rate hike", r"interest rate",
    r"\becb\b", r"bank of england", r"bank of japan", r"central bank", r"treasury yield", r"bond yield",
    # macro data
    r"inflation", r"\bcpi\b", r"\bpce\b", r"jobs report", r"payrolls", r"unemployment", r"\bgdp\b",
    r"recession", r"retail sales", r"jobless claims",
    # market moves
    r"s&p 500", r"\bdow\b", r"nasdaq", r"wall street", r"stock market", r"stocks? (fall|fell|drop|slide|sink|tumble|plunge|surge|soar|jump|rally|rise|climb)",
    r"sell-?off", r"\bcrash", r"record high", r"all-time high", r"bear market", r"correction", r"\bvix\b", r"volatility",
    # policy & world
    r"tariff", r"trade war", r"sanction", r"shutdown", r"debt ceiling", r"stimulus",
    # commodities
    r"oil price", r"crude", r"\bopec", r"gold price", r"gold (hits|record|surges|falls)",
    # earnings season
    r"earnings season",
]
_NT_RX = _nu_re.compile("|".join(_NT_KEYWORDS), _nu_re.I)
_NT_CATS = {"markets", "economy", "global", "commodities"}
_NT_EVENT_REFRESH = {}   # event id -> last forced refresh time (for release results)


def _nt_id(*parts):
    return hashlib.md5("|".join(str(p) for p in parts).encode("utf-8")).hexdigest()[:16]


def _nt_ny_offset(utc_dt):
    y = utc_dt.year
    mar = datetime(y, 3, 1)
    start = mar + _al_td(days=(6 - mar.weekday()) % 7 + 7, hours=7)       # 2nd Sun Mar, 2am EST
    nov = datetime(y, 11, 1)
    end = nov + _al_td(days=(6 - nov.weekday()) % 7, hours=6)             # 1st Sun Nov, 2am EDT
    naive = utc_dt.replace(tzinfo=None)
    return -4 if start <= naive < end else -5


def _nt_now_ny():
    u = datetime.now(_al_tz.utc)
    return (u + _al_td(hours=_nt_ny_offset(u))).replace(tzinfo=None)


def _nt_release_ts(date_str, time_str):
    """'2026-10-15' + '8:30 AM ET' -> unix seconds (UTC). 'All day' -> 9:30 AM ET."""
    try:
        d = datetime.strptime(date_str, "%Y-%m-%d")
        t = (time_str or "").replace("ET", "").strip()
        if not t or t.lower().startswith("all"):
            hh, mm = 9, 30
        else:
            tt = datetime.strptime(t, "%I:%M %p")
            hh, mm = tt.hour, tt.minute
        ny = d.replace(hour=hh, minute=mm)
        guess = ny + _al_td(hours=5)
        off = _nt_ny_offset(guess)
        return int((ny - _al_td(hours=off)).replace(tzinfo=_al_tz.utc).timestamp())
    except Exception:
        return None


def _nt_market_news():
    try:
        items = _nu_cached("world", _build_world_news) or []
    except Exception:
        items = []
    cutoff = time.time() - 6 * 3600
    out = []
    for a in items:
        if a.get("category") not in _NT_CATS:
            continue
        if (a.get("published") or 0) < cutoff:
            continue
        title = a.get("title") or ""
        if not _NT_RX.search(title):
            continue
        out.append({"id": "n" + _nt_id(_nu_re.sub(r"[^a-z0-9]", "", title.lower())[:80]),
                    "title": title, "source": a.get("source"), "url": a.get("url"),
                    "published": a.get("published"), "category": a.get("category")})
    return out[:15]


def _nt_events():
    now_ny = _nt_now_ny()
    today = now_ny.date().isoformat()
    month = now_ny.strftime("%Y-%m")
    data = get_economic_calendar(month)
    events = data.get("events") or []
    now_ts = time.time()

    # Results: once a release time has passed and the value is still missing, refresh FRED
    # every 15 minutes (the normal cache is hours long) so the result shows up quickly.
    need = []
    for e in events:
        if e.get("category") == "holiday" or e.get("actual") not in (None, "", "\u2014"):
            continue
        key = e.get("key")
        rts = _nt_release_ts(e["date"], e.get("time"))
        if key in FRED_SERIES and rts and 0 < now_ts - rts < 36 * 3600 and e["date"] <= today:
            eid = _nt_id(e["date"], e["event"])
            if now_ts - _NT_EVENT_REFRESH.get(eid, 0) > 15 * 60:
                _NT_EVENT_REFRESH[eid] = now_ts
                need.append(key)
    if need:
        for k in set(need) | ({"fomc_low"} if "fomc" in need else set()):
            _FRED_CACHE.pop(FRED_SERIES.get(k), None)
        _ECO_CACHE.pop(month, None)
        events = (get_economic_calendar(month).get("events") or events)

    out = []
    for e in events:
        if e.get("impact") not in ("high", "medium") and e.get("category") != "holiday":
            continue
        rts = _nt_release_ts(e["date"], e.get("time"))
        actual = e.get("actual")
        has_actual = actual not in (None, "", "\u2014")
        recent = rts is not None and -86400 < now_ts - rts < 36 * 3600
        if e["date"] != today and not (has_actual and recent):
            continue
        out.append({
            "id": "e" + _nt_id(e["date"], e["event"]),
            "date": e["date"], "time_et": e.get("time"), "release_ts": rts,
            "event": e["event"], "impact": e.get("impact"), "category": e.get("category"),
            "actual": actual if has_actual else None,
            "previous": e.get("previous") if e.get("previous") not in (None, "", "\u2014") else None,
            "is_today": e["date"] == today,
        })
    return out, today


@app.get("/api/notifications/feed")
def notifications_feed():
    """Candidates for desktop notifications. The dashboard remembers what it already showed."""
    try:
        news = _nt_market_news()
    except Exception as e:
        print(f"[notify] news error: {e}")
        news = []
    try:
        events, today = _nt_events()
    except Exception as e:
        print(f"[notify] events error: {e}")
        events, today = [], _nt_now_ny().date().isoformat()
    return {"server_time": int(time.time()), "today_ny": today, "news": news, "events": events}
# === PRICE ALERTS & NOTIFICATIONS (end) ===


if __name__ == "__main__":
    import uvicorn
    print("="*60)
    print("  STOCK MARKET PRO  API Server")
    print("  http://localhost:8000")
    print("  http://localhost:8000/docs")
    print("="*60)
    uvicorn.run(app, host="0.0.0.0", port=8000)

# -------------------------------------------------------------
#  MISSING ENDPOINTS  added to fix 404s
# -------------------------------------------------------------

# -- 1. WORLD NEWS --------------------------------------------
# (world news moved above "if __name__" - see LIVE NEWS block)

# -- 2. DIVIDENDS ----------------------------------------------
# (dividends moved above "if __name__" - see DIVIDENDS block)


# -- 3. ECONOMIC CALENDAR --------------------------------------
# (moved above "if __name__" - see ECONOMIC CALENDAR block)


# -- 4. PORTFOLIO ----------------------------------------------
# (An old get_db() and ensure_portfolio_tables() used to live here. On Render the app is
#  imported, so code below "if __name__" DOES run there - that old get_db() replaced the
#  real one with a version that ignored DB_PORT/DB_SSL, and every stock query timed out.
#  Removed. Tables are created by the PORTFOLIO and PRICE ALERTS blocks above.)

# (portfolio endpoints moved above "if __name__" - see PORTFOLIO & TRANSACTIONS block)

# -- 5. TRANSACTIONS -------------------------------------------
# (transaction endpoints moved above "if __name__" - see PORTFOLIO & TRANSACTIONS block)

# -- 6. PRICE ALERTS -------------------------------------------
# (moved above "if __name__" - see PRICE ALERTS & NOTIFICATIONS block)



