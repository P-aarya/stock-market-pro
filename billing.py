"""
Paid plans through Stripe: buy a plan, change or cancel it, and keep each account's plan in step with what Stripe says.

How it fits together (nothing here ever sees a card number: Stripe's own pages take the payment):

  * "Upgrade" asks start_checkout() for the address of Stripe's payment page and sends the browser there.
  * Someone who already pays asks start_portal() instead: Stripe's customer portal shows what the change costs and does it.
    The same portal is "Manage subscription" (cancel, change card, invoices).
  * Stripe then tells us what happened, by webhook (handle_webhook). The plan on the account changes ONLY from that: the page the
    browser comes back to proves nothing, since anyone can open that address without paying.
  * For every webhook we ask Stripe for the customer's subscription as it is now (sync_customer) instead of trusting the order or
    the contents of the message. Stripe may deliver events twice or out of order; asking again makes that harmless.

A plan stays on while Stripe calls the subscription trialing, active or past_due (a payment failed and Stripe is retrying it).
When it ends, the account goes back to the plan it had before paying (base_tier).

Settings (environment variables, never in the code):
    STRIPE_SECRET_KEY      sk_test_... while testing, sk_live_... on the real site. Without it the site works as before:
                           "Upgrade" asks people to email an administrator.
    STRIPE_WEBHOOK_SECRET  whsec_... for the webhook address (Stripe shows it when the address is added; the Stripe CLI prints one
                           when testing on your own computer)
"""
import hashlib
import logging
import os
import re
import threading
import time
import uuid

import auth
import mailer
import tiers

log = logging.getLogger("billing")

GRANTING = frozenset({"trialing", "active", "past_due"})        # Stripe subscription states that keep a paid plan on
HANDLED_EVENTS = frozenset({"checkout.session.completed", "invoice.paid", "invoice.payment_failed",
                            "customer.subscription.created", "customer.subscription.updated", "customer.subscription.deleted"})
PORTAL_MARK = "aymetrix"                                        # marks the portal configuration this app made
PRICE_TTL = 300                                                 # seconds a looked-up price or portal setting is remembered
MAX_BODY = 1_000_000                                            # the biggest webhook message accepted (real ones are a few KB)


class BillingError(Exception):
    """Something to tell the person, with the HTTP status to use."""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.message, self.status = message, status


# ── settings ──

def _setting(name: str) -> str:
    """An environment value without the spaces, or the quote marks, that often get pasted around it (Render keeps them as part of the value)."""
    value = os.getenv(name, "").strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        value = value[1:-1].strip()
    return value


def secret_key() -> str:
    return _setting("STRIPE_SECRET_KEY")


def webhook_secret() -> str:
    return _setting("STRIPE_WEBHOOK_SECRET")


def enabled() -> bool:
    """Whether paying is set up. Without a key the profile page keeps asking people to email an administrator."""
    return bool(secret_key())


def mode() -> str:
    """'test' or 'live', from the key: so nobody mistakes one for the other."""
    key = secret_key()
    return "live" if key.startswith(("sk_live_", "rk_live_")) else "test" if key.startswith(("sk_test_", "rk_test_")) else "unknown"


def key_problem() -> str:
    """Why the key in STRIPE_SECRET_KEY can't be right, judged from its shape alone (none of it is ever shown). "" when it looks like a secret key."""
    key = secret_key()
    if not key:
        return "STRIPE_SECRET_KEY is empty"
    if key.startswith("pk_"):
        return "it is the PUBLISHABLE key (pk_...), but the site needs the SECRET key (sk_...)"
    if key.startswith("whsec_"):
        return "it is the webhook signing secret (whsec_...), which belongs in STRIPE_WEBHOOK_SECRET"
    if re.search(r"\s|[\"']", key):
        return "it has a space or a quote mark inside it"
    if mode() == "unknown":
        return "it doesn't start with sk_test_ or sk_live_"
    return ""


def explain_failure(e) -> tuple:
    """For a failure nobody planned for while starting a payment: (HTTP status, what to tell the person, what to write in the log).
    The person gets the truth in general words (never a key, never Stripe's text); the log says exactly what to fix. Stripe's own
    error classes tell a key it refused from a connection that failed, so a refused key is no longer reported as 'couldn't reach'."""
    kind, vendor = type(e).__name__, type(e).__module__.split(".")[0]
    detail = " ".join(str(e).split())[:200]
    unready = "Paying online isn't set up correctly yet. Please ask an administrator to change your plan."
    if vendor == "stripe" and kind == "AuthenticationError":
        problem = key_problem()
        what = f"The problem: {problem}." if problem else f"It looks like a {mode()} key, so it may have a typo, or have been deleted or rolled in Stripe, or belong to another Stripe account."
        return 503, unready, (f"Stripe REJECTED the secret key this server uses (STRIPE_SECRET_KEY). {what} To fix it: in Stripe open Developers > API keys, "
                              f"copy the whole Secret key into STRIPE_SECRET_KEY in Render's Environment tab (no quote marks, no spaces), save, and let Render redeploy. "
                              f"Stripe said: {detail}")
    if vendor == "stripe" and kind == "PermissionError":
        return 503, unready, ("Stripe accepted the key but it isn't allowed to do this. A restricted key (rk_...) needs permission to write Customers and "
                              f"Checkout Sessions and to read Prices; the standard Secret key (sk_...) has them all. Stripe said: {detail}")
    if vendor == "stripe" and kind == "APIConnectionError":
        return 502, "We couldn't reach our payment provider just now. Please try again in a moment.", \
            f"This server could not connect to Stripe (a network problem, or Stripe is having trouble). Stripe said: {detail}"
    if vendor == "stripe" and kind == "RateLimitError":
        return 429, "Payments are very busy right now. Please try again in a minute.", f"Stripe says too many requests were sent. Stripe said: {detail}"
    if vendor == "stripe":
        return 502, "We couldn't start the payment just now. Please try again in a moment.", f"Stripe refused the request ({kind}). Stripe said: {detail}"
    if isinstance(e, ImportError) and getattr(e, "name", "") == "stripe":
        return 503, "Paying online isn't ready yet. Please try again later.", "The stripe library isn't installed on this server: run pip install -r requirements.txt (Render does this on every deploy)."
    if vendor == "mysql":
        return 503, "Your plan can't be saved just now. Please try again in a minute.", f"The database refused or could not be reached ({kind}): {detail}"
    return 502, "We couldn't start the payment just now. Please try again in a moment.", f"Unexpected {kind}: see the traceback below."


def _sdk():
    """The Stripe library, set up with our key. Imported here rather than at the top so a site without payments, and every
    start-up, doesn't pay for loading it."""
    key = secret_key()
    if not key:
        raise BillingError("Payments aren't set up yet.", 503)
    import stripe
    stripe.api_key = key
    stripe.max_network_retries = 2                              # a hiccup on the way to Stripe is retried before anyone sees it
    return stripe


def _d(x):
    """A Stripe object as plain dicts and lists, so the code reads the same for the library's objects and for a test's."""
    return x.to_dict() if hasattr(x, "to_dict") else x


def _int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


# ── the plans, as Stripe knows them ──

def paid_plans():
    """[(level, Tier)] for every plan that costs money, cheapest first."""
    return [(n, t) for n, t in sorted(tiers.TIERS.items()) if t.price and t.price > 0]


def lookup_key(level) -> str:
    """The name each plan's monthly price has in Stripe. Built from the plan's number, which never changes, rather than its name."""
    return f"aymetrix_tier{int(level)}_monthly"


_KEY = re.compile(r"^aymetrix_tier(\d+)_monthly$")


def level_of(price):
    """The plan number a Stripe price stands for, or None when it isn't one of ours."""
    price = price or {}
    found = _KEY.match(price.get("lookup_key") or "")
    level = int(found.group(1)) if found else _int((price.get("metadata") or {}).get("tier"))
    return level if level in tiers.TIERS and tiers.TIERS[level].price else None


_cache = {"prices": {}, "portal": None}
_cache_lock = threading.Lock()


def _forget():
    with _cache_lock:
        _cache["prices"], _cache["portal"] = {}, None


def _price_id(sdk, level) -> str:
    now = time.time()
    with _cache_lock:
        hit = _cache["prices"].get(level)
        if hit and now - hit[0] < PRICE_TTL:
            return hit[1]
    found = _d(sdk.Price.list(lookup_keys=[lookup_key(level)], active=True, limit=1)).get("data") or []
    if not found:
        raise BillingError("This plan isn't set up for payment yet. Please try again later.", 503)
    with _cache_lock:
        _cache["prices"][level] = (now, found[0]["id"])
    return found[0]["id"]


def _portal_config_id(sdk):
    """The customer portal settings this app made (see setup_plans); None means Stripe's default ones."""
    now = time.time()
    with _cache_lock:
        hit = _cache["portal"]
        if hit and now - hit[0] < PRICE_TTL:
            return hit[1]
    chosen = None
    for config in _d(sdk.billing_portal.Configuration.list(active=True, limit=100)).get("data") or []:
        if (config.get("metadata") or {}).get("app") == PORTAL_MARK:
            chosen = config["id"]
            break
    with _cache_lock:
        _cache["portal"] = (now, chosen)
    return chosen


# ── buying, and managing what was bought ──

def _account(user_id):
    user = auth.store.get(user_id)
    if not user or user.get("status") != "approved":
        raise BillingError("Please sign in.", 401)
    return user


def _check_plan(user, level):
    plan = tiers.TIERS.get(level)
    if not plan or not plan.price:
        raise BillingError("That plan can't be bought online.", 400)
    if level <= tiers.resolve(user.get("tier")).level:
        raise BillingError("You are already on this plan or a higher one.", 409)
    return plan


_replace_lock = threading.Lock()


def _missing(e, param="") -> bool:
    """True when Stripe says something we hold an id for does not exist: deleted at Stripe, or made under the other set of keys
    (test mode and live mode are separate worlds, so every customer saved while testing is unknown once the live keys are used)."""
    return getattr(e, "code", "") == "resource_missing" and param in str(getattr(e, "param", "") or "")


def _make_customer(sdk, user, replacing=False) -> str:
    # The key makes a double click (or two servers) share one customer. Stripe answers a key it has seen in the last 24 hours with
    # the FIRST answer, even if that customer has since been deleted, so a replacement must never reuse a key: it gets a one-off one
    # (the library repeats the same key if it has to retry this one call, which is all the key is needed for here).
    key = f"aymetrix-customer-{user['id']}-{hashlib.sha1(user['email'].encode()).hexdigest()[:10]}"
    made = _d(sdk.Customer.create(email=user["email"], metadata={"user_id": str(user["id"])},
                                  idempotency_key=f"{key}-again-{uuid.uuid4().hex[:12]}" if replacing else key))
    return made["id"]


def _customer_id(sdk, user):
    """The Stripe customer of this account, made on first use and kept so there is only ever one."""
    row = auth.store.get_subscription(user["id"])
    if row:
        if not row["granted"]:
            auth.store.save_subscription(user["id"], {"base_tier": tiers.resolve(user.get("tier")).level}, int(time.time()))   # the plan to go back to
        return row["stripe_customer_id"]
    customer = _make_customer(sdk, user)
    auth.store.save_subscription(user["id"], {"stripe_customer_id": customer, "granted": 0, "base_tier": tiers.resolve(user.get("tier")).level},
                                 int(time.time()))
    return customer


def _replace_customer(sdk, user, gone) -> str:
    """The customer we kept for this account no longer exists at Stripe, so whatever plan it carried is over (the account goes back
    to the plan it had before paying) and the account starts again with a new customer."""
    with _replace_lock:                                          # two requests finding it gone at once must not make two customers
        row = auth.store.get_subscription(user["id"])
        if row and row["stripe_customer_id"] != gone:
            return row["stripe_customer_id"]                     # the other request already did it
        log.warning("Stripe customer %s no longer exists; starting a new one for account %s", gone, user["id"])
        sync_customer(gone)
        fresh = auth.store.get(user["id"]) or user
        customer = _make_customer(sdk, fresh, replacing=True)
        auth.store.save_subscription(user["id"], {"stripe_customer_id": customer, "stripe_subscription_id": None, "status": "none", "granted": 0, "tier": None,
                                                  "cancel_at_period_end": 0, "current_period_end": None,
                                                  "base_tier": tiers.resolve(fresh.get("tier")).level}, int(time.time()))
        return customer


# ── Invite rewards (rewards.py): using points to take money off a plan ──
# TO DO (payments): someone with points chooses a plan and how many points to use in Settings > Invite friends > "Use my points
# on a plan"; the page asks /api/rewards/checkout, which calls start_points_checkout below. 1 point = $1 (rewards.POINT_VALUE).
# To switch it on:
#   1. In start_points_checkout: q = rewards.quote(balance, price_cents, points) says how many points can be used and what is
#      left to pay. Take the points first with rewards.redeem(user_id, q["points"], plan.name, price_cents, ref) (ref: a
#      unique id you choose for this purchase, e.g. "pts_<user>_<time>"); it refuses if they don't have them.
#   2. Open a Checkout Session like start_checkout does, with a one-off discount of q["off_cents"] (a coupon with
#      amount_off=q["off_cents"], currency "usd", duration "once", or `discounts=[{"coupon": ...}]`), and metadata
#      {"aymetrix_points_ref": ref}. Return its URL. If the points cover the whole price, Stripe still records a $0 first bill.
#   3. On "checkout.session.expired" for a session with that metadata, call rewards.give_back(ref) so the points come back.
#   4. Make points_checkout_ready() return True.
# Points are given automatically: when a referred person's first plan bill is paid, process_event below passes it to
# referrals.bill_paid, and both people get their points.

def points_checkout_ready() -> bool:
    """Whether "Use my points on a plan" is set up (see above). Until then Settings says it is coming soon."""
    return False


def start_points_checkout(user_id, level, points, base_url) -> str:
    """The Stripe page for plan `level` with `points` taken off the price. Not set up yet (see above)."""
    raise BillingError("Using points on a plan isn't available just yet. It will be soon: your points are kept for you until their date.", 503)


def start_checkout(user_id, level, base_url) -> str:
    """The address of Stripe's payment page for this plan. Raises BillingError with something to tell the person."""
    user = _account(user_id)
    _check_plan(user, level)
    row = auth.store.get_subscription(user_id)
    if row and row["granted"]:
        raise BillingError("You already have a subscription. Use Upgrade on the plans page: it changes your plan without charging you twice.", 409)
    sdk = _sdk()
    price = _price_id(sdk, level)
    customer = _customer_id(sdk, user)

    def create(customer):
        return _d(sdk.checkout.Session.create(
            mode="subscription", customer=customer, client_reference_id=str(user_id), line_items=[{"price": price, "quantity": 1}],
            success_url=f"{base_url}/?billing=success", cancel_url=f"{base_url}/?billing=cancel",
            subscription_data={"metadata": {"user_id": str(user_id), "tier": str(level)}}))
    try:
        session = create(customer)
    except Exception as e:                                       # noqa: BLE001
        if not _missing(e, "customer"):
            raise
        session = create(_replace_customer(sdk, user, customer))
    if not session.get("url"):
        raise BillingError("We couldn't start the payment. Please try again.", 502)
    return session["url"]


def start_portal(user_id, base_url, level=None) -> str:
    """The address of Stripe's customer portal. With `level`, the portal opens on the confirmation of a switch to that plan."""
    user = _account(user_id)
    row = auth.store.get_subscription(user_id)
    if not row:
        raise BillingError("You don't have a subscription to manage yet.", 404)
    sdk = _sdk()
    args = {"customer": row["stripe_customer_id"], "return_url": f"{base_url}/?billing=portal"}
    config = _portal_config_id(sdk)
    if config:
        args["configuration"] = config
    try:
        if level is not None:
            _check_plan(user, level)
            if not (row["granted"] and row["stripe_subscription_id"]):
                raise BillingError("You don't have a subscription to change. Choose a plan to subscribe instead.", 409)
            sub = _d(sdk.Subscription.retrieve(row["stripe_subscription_id"]))
            items = (sub.get("items") or {}).get("data") or []
            if len(items) != 1:
                raise BillingError("Your subscription can't be changed here. Please open Manage subscription.", 409)
            args["flow_data"] = {"type": "subscription_update_confirm", "subscription_update_confirm": {
                "subscription": sub["id"], "items": [{"id": items[0]["id"], "price": _price_id(sdk, level), "quantity": 1}]}}
        return _d(sdk.billing_portal.Session.create(**args))["url"]
    except Exception as e:                                       # noqa: BLE001
        if not _missing(e):
            raise
        sync_customer(row["stripe_customer_id"])                 # what we held is gone at Stripe: make the account match, then say so
        raise BillingError("We couldn't find your subscription at Stripe, so your account has been brought up to date. Please reload the page.", 409) from e


def profile_info(user_id) -> dict:
    """What the profile page needs: whether paying is set up, and where this person's subscription stands."""
    if not enabled():
        return {"enabled": False}
    info = {"enabled": True, "can_manage": False, "subscription": None}
    row = auth.store.get_subscription(user_id)
    if row:
        info["can_manage"] = True
        if row.get("stripe_subscription_id") and row.get("status"):
            plan = tiers.TIERS.get(row.get("tier"))
            info["subscription"] = {"status": row["status"], "granted": bool(row["granted"]), "plan": plan.name if plan else None,
                                    "renews_at": row.get("current_period_end"), "cancel_at_period_end": bool(row.get("cancel_at_period_end")),
                                    "past_due": row["status"] == "past_due"}
    return info


# ── keeping the account's plan in step with Stripe ──

_sync_lock = threading.Lock()


def _pick(subs):
    """The subscription that counts: the highest plan among those that are on, else the newest of the rest."""
    live = [s for s in subs if s.get("status") in GRANTING]
    if len(live) > 1:
        log.warning("A customer has %d live subscriptions: %s", len(live), [s.get("id") for s in live])
    if live:
        return max(live, key=lambda s: (level_of((((s.get("items") or {}).get("data") or [{}])[0]).get("price")) or 0, s.get("created") or 0))
    return max(subs, key=lambda s: s.get("created") or 0) if subs else None


def _state_of(sub):
    if not sub:
        return None
    item = (((sub.get("items") or {}).get("data")) or [{}])[0]
    ends = item.get("current_period_end") or sub.get("current_period_end")          # on the item since Stripe's 2025 API change
    return {"sub_id": sub.get("id"), "status": sub.get("status"), "level": level_of(item.get("price")), "ends": _int(ends),
            "cancel": bool(sub.get("cancel_at_period_end") or sub.get("cancel_at"))}


def sync_customer(customer_id):
    """Ask Stripe what this customer's subscription is now and make the account match. Returns what it did (for the log)."""
    row = auth.store.find_subscription_by_customer(customer_id)
    if not row:
        log.warning("Stripe event for a customer we don't know: %s", customer_id)
        return "unknown customer"
    try:
        subs = _d(_sdk().Subscription.list(customer=customer_id, status="all", limit=20)).get("data") or []
    except Exception as e:                                       # noqa: BLE001
        if not _missing(e, "customer"):
            raise
        subs = []                                                # a customer that is gone has no subscription
    return apply_state(row, _state_of(_pick(subs)))


def _tell_about_purchase(user, row, plan, previous, state, now):
    """Email the purchase inbox (PURCHASE_EMAIL, else SUPPORT_EMAIL) that this account has bought `plan`, or moved to it from
    `previous`. Called at the moment the plan goes on, which happens once per purchase however many times Stripe repeats itself.
    Never raises: the plan is already on, and a failed email must not make Stripe send the message again."""
    try:
        mailer.plan_purchased(email=(user or {}).get("email") or f"account #{row['user_id']}", user_id=row["user_id"], plan=plan.name, price=plan.price,
                              previous=previous.name if previous else "", status=state.get("status") or "", customer=row.get("stripe_customer_id") or "",
                              test=mode() == "test", when=now)
    except Exception:                                            # noqa: BLE001
        log.exception("Could not send the email about account %s buying the %s plan", row.get("user_id"), plan.name)


def apply_state(row, state):
    user_id, now = row["user_id"], int(time.time())
    granted = bool(state and state["status"] in GRANTING and state["level"])
    with _sync_lock:
        row = auth.store.find_subscription_by_customer(row["stripe_customer_id"]) or row          # as it is now, not as it was a moment ago
        user = auth.store.get(user_id) or {}
        before = tiers.TIERS.get(row.get("tier")) if row["granted"] else None
        if granted:
            base = row.get("base_tier")
            if base is None or (not row["granted"] and base >= state["level"]):
                current = tiers.resolve(user.get("tier")).level
                base = current if current != state["level"] else tiers.account_tier()
            if tiers.resolve(user.get("tier")).level != state["level"]:
                auth.store.set_tier(user_id, state["level"])
            auth.store.save_subscription(user_id, {"stripe_subscription_id": state["sub_id"], "status": state["status"], "tier": state["level"],
                                                   "base_tier": base, "granted": 1, "current_period_end": state["ends"],
                                                   "cancel_at_period_end": int(state["cancel"])}, now)
            after = tiers.TIERS[state["level"]]
            auth.access_cache.invalidate(user_id)
            if not row["granted"]:
                _tell_about_purchase(user, row, after, None, state, now)
                auth.log_event("subscription_started", user_id, user_id, after.name)
                return f"now on {after.name}"
            if before and before.level != after.level:
                _tell_about_purchase(user, row, after, before, state, now)
                auth.log_event("subscription_changed", user_id, user_id, f"{before.name} to {after.name}")
                return f"changed from {before.name} to {after.name}"
            return "unchanged"
        fields = {"status": state["status"] if state else "none", "granted": 0, "tier": None, "cancel_at_period_end": 0,
                  "current_period_end": state["ends"] if state else None, "stripe_subscription_id": state["sub_id"] if state else None}
        if row["granted"]:
            back = row.get("base_tier") or tiers.account_tier()
            auth.store.set_tier(user_id, back)
            auth.store.save_subscription(user_id, fields, now)
            auth.access_cache.invalidate(user_id)
            auth.log_event("subscription_ended", user_id, user_id, f"back to {tiers.describe(back)['name']}")
            return f"ended, back to {tiers.describe(back)['name']}"
        auth.store.save_subscription(user_id, fields, now)
        return "not subscribed"


def cancel_for_deletion(user_id):
    """Stop the subscription of an account that is being deleted, so nobody keeps being charged for it. Raises BillingError if
    it can't be stopped: the account is then not deleted, which is better than charging someone who is gone."""
    row = auth.store.get_subscription(user_id)
    if not row or not row["granted"] or not row.get("stripe_subscription_id"):
        return
    if not enabled():
        raise BillingError("We couldn't cancel your subscription just now, so your account was not deleted. Please try again later.", 503)
    try:
        _sdk().Subscription.cancel(row["stripe_subscription_id"])
    except Exception as e:                                       # noqa: BLE001
        if getattr(e, "code", "") != "resource_missing":         # already gone at Stripe: nothing left to stop
            log.exception("Could not cancel subscription %s for a deleted account", row["stripe_subscription_id"])
            raise BillingError("We couldn't cancel your subscription just now, so your account was not deleted. Please try again in a few minutes.", 503) from e
    sync_customer(row["stripe_customer_id"])


# ── what Stripe tells us ──

def process_event(event):
    """Act on one verified event. Raises if something went wrong (the caller then lets Stripe try again)."""
    kind, obj = event["type"], (event.get("data") or {}).get("object") or {}
    customer = obj.get("customer") if isinstance(obj, dict) else None
    if kind == "checkout.session.completed":
        user_id = _int(obj.get("client_reference_id"))
        if user_id and customer and auth.store.get(user_id) and not auth.store.find_subscription_by_customer(customer):
            if not auth.store.get_subscription(user_id):         # a payment from a customer we had not linked yet
                auth.store.save_subscription(user_id, {"stripe_customer_id": customer, "granted": 0}, int(time.time()))
    if not customer:
        return "no customer"
    result = sync_customer(customer)
    if kind == "invoice.paid":                                   # invite points (referrals.py, rewards.py)
        row = auth.store.find_subscription_by_customer(customer)
        if row:                                                 # a referred person's first plan bill gives both people points
            import referrals
            plan = tiers.TIERS.get(row.get("tier")) if row.get("tier") else None
            referrals.bill_paid(row["user_id"], obj, plan.name if plan else "")
    if kind == "invoice.payment_failed":
        row = auth.store.find_subscription_by_customer(customer)
        if row:
            auth.log_event("payment_failed", row["user_id"], row["user_id"], "")
    return result


def handle_webhook(payload: bytes, signature: str):
    """Check and act on a message from Stripe. Returns (HTTP status, short text). Anything but 2xx makes Stripe send it again."""
    secret = webhook_secret()
    if not secret or not enabled():
        return 503, "payments are not set up"
    if len(payload) > MAX_BODY:
        return 413, "too large"
    sdk = _sdk()
    try:
        event = _d(sdk.Webhook.construct_event(payload, signature or "", secret))
    except ValueError:
        return 400, "unreadable"
    except Exception as e:                                       # noqa: BLE001 - the library's own SignatureVerificationError
        if type(e).__name__ == "SignatureVerificationError":
            return 400, "bad signature"
        raise
    kind, event_id = event.get("type"), event.get("id")
    if kind not in HANDLED_EVENTS:
        return 200, "ignored"
    if not auth.store.claim_event(event_id, kind, int(time.time())):
        return 200, "already handled"
    try:
        result = process_event(event)
    except Exception:
        auth.store.release_event(event_id)                       # not done: let Stripe's retry through
        log.exception("Could not handle the Stripe event %s (%s)", event_id, kind)
        return 500, "could not handle it"
    log.info("Stripe %s %s: %s", kind, event_id, result)
    return 200, "ok"


# ── setting Stripe up (manage_stripe.py) ──

def portal_features(pairs):
    """The customer portal's settings: cancel at the end of the paid period, change card, invoices, and switch between our plans
    (up at once with the difference charged, down at the end of the period). `pairs` is [(product id, price id)]."""
    return {
        "customer_update": {"enabled": False},
        "invoice_history": {"enabled": True},
        "payment_method_update": {"enabled": True},
        "subscription_cancel": {"enabled": True, "mode": "at_period_end", "proration_behavior": "none",
                                "cancellation_reason": {"enabled": True, "options": ["too_expensive", "missing_features", "switched_service", "unused",
                                                                                   "too_complex", "low_quality", "customer_service", "other"]}},
        "subscription_update": {"enabled": True, "default_allowed_updates": ["price"], "proration_behavior": "create_prorations",
                                "products": [{"product": product, "prices": [price]} for product, price in pairs],
                                "schedule_at_period_end": {"conditions": [{"type": "decreasing_item_amount"}]}},
    }


def setup_plans(sdk, base_url=""):
    """Create (or bring up to date) a Stripe product and monthly price for every paid plan, and the customer portal settings.
    Safe to run again: whatever is already right is left alone. Returns lines describing what was done."""
    done, pairs = [], []
    for level, plan in paid_plans():
        key, cents = lookup_key(level), int(round(plan.price * 100))
        found = _d(sdk.Price.list(lookup_keys=[key], active=True, limit=1)).get("data") or []
        name = f"Aymetrix {plan.name}"
        if found:
            price = found[0]
            product_id = price["product"] if isinstance(price["product"], str) else price["product"]["id"]
            sdk.Product.modify(product_id, name=name)
            right = price.get("unit_amount") == cents and price.get("currency") == "usd" and (price.get("recurring") or {}).get("interval") == "month"
            if right:
                done.append(f"{name}: ${plan.price:.2f} a month is already there")
            else:
                price = _d(sdk.Price.create(product=product_id, unit_amount=cents, currency="usd", recurring={"interval": "month"}, lookup_key=key,
                                            transfer_lookup_key=True, metadata={"tier": str(level)}))
                done.append(f"{name}: new price ${plan.price:.2f} a month (the old one is kept for people already on it)")
        else:
            product = _d(sdk.Product.create(name=name, metadata={"tier": str(level)}))
            product_id = product["id"]
            price = _d(sdk.Price.create(product=product_id, unit_amount=cents, currency="usd", recurring={"interval": "month"}, lookup_key=key,
                                        metadata={"tier": str(level)}))
            done.append(f"{name}: created at ${plan.price:.2f} a month")
        pairs.append((product_id, price["id"]))
    existing = [c for c in (_d(sdk.billing_portal.Configuration.list(active=True, limit=100)).get("data") or [])
                if (c.get("metadata") or {}).get("app") == PORTAL_MARK]
    settings = {"features": portal_features(pairs), "business_profile": {"headline": "Manage your Aymetrix subscription"}, "name": "Aymetrix plans"}
    if base_url:
        settings["default_return_url"] = f"{base_url}/?billing=portal"
    if existing:
        sdk.billing_portal.Configuration.modify(existing[0]["id"], **settings)
        done.append("Customer portal settings updated")
    else:
        sdk.billing_portal.Configuration.create(metadata={"app": PORTAL_MARK}, **settings)
        done.append("Customer portal settings created")
    _forget()
    return done


def check(sdk):
    """What exists in Stripe for this app, without changing anything. Returns lines."""
    lines = []
    for level, plan in paid_plans():
        found = _d(sdk.Price.list(lookup_keys=[lookup_key(level)], active=True, limit=1)).get("data") or []
        lines.append(f"{plan.name:<10} ${plan.price:>5.2f}  " + (f"ready ({found[0]['id']})" if found else "NOT in Stripe yet: run setup"))
    ours = [c for c in (_d(sdk.billing_portal.Configuration.list(active=True, limit=100)).get("data") or []) if (c.get("metadata") or {}).get("app") == PORTAL_MARK]
    lines.append("Customer portal: " + ("ready" if ours else "NOT set up yet: run setup"))
    return lines


def check_server() -> list:
    """What this running copy of the site needs besides Stripe's own settings, without changing anything. Returns lines.
    Run it where the site runs (Render's Shell tab) to see what the site itself sees. Never shows a secret."""
    lines = ["Webhook secret: " + ("set" if webhook_secret() else "NOT set (STRIPE_WEBHOOK_SECRET): Stripe's messages would be refused")]
    site = mailer.app_url("")
    lines.append("Site address Stripe sends people back to: " + (site if site else "NOT known (set APP_URL; Render sets RENDER_EXTERNAL_URL itself)"))
    inbox = mailer.purchase_inbox()
    lines.append("Purchase notices go to: " + (inbox if inbox else "NOT set (set PURCHASE_EMAIL, or SUPPORT_EMAIL): no email will be sent when someone buys a plan"))
    lines.append("Email sending: " + ("set up" if mailer.configured() else "NOT set up (MAIL_WEBHOOK_URL and MAIL_WEBHOOK_SECRET): no email of any kind can be sent"))

    def work(conn):
        cur = conn.cursor()
        for table in ("subscriptions", "stripe_events"):
            cur.execute(f"SELECT 1 FROM {table} LIMIT 1")
            cur.fetchall()
    try:
        auth.store._run(work)
        lines.append("Database: payment tables ready")
    except auth.AccountsNotSetUp:
        lines.append("Database: payment tables NOT created yet. Run: python manage_users.py migrate")
    except Exception as e:                                       # noqa: BLE001
        lines.append(f"Database: can't be reached from here ({type(e).__name__}: {str(e)[:120]})")
    return lines
