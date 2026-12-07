"""Helpers for tests that need accounts but no database: an in-memory user store and a signed-in test client."""
from unittest import mock

from fastapi.testclient import TestClient

import _path  # noqa: F401
import api
import auth
import tiers
import watchlist


def _no_database(*args, **kwargs):
    raise AssertionError("A test tried to open a real database connection. Stub the data layer it calls instead.")


# Safety net: the tests run against fakes only. Anything that reaches for the real database fails loudly instead of
# quietly reading (or writing) your live data. It sits at the one place every connection comes from; tests that check
# SQL or connection settings install their own fake over it.
import mysql.connector

mysql.connector.connect = _no_database


# A stand-in for the top plan. Ordinary tests use accounts on it so the plan limits don't get in their way; the tests about
# the plans themselves (test_tiers.py) ask for the real tiers explicitly and take this one out while they run.
FULL_TIER = 99

# A complete, valid set of answers to the investor questions on the sign-up form. Every test that signs someone up through
# /register sends these along (the questions are required), unless the test is about the questions themselves.
SIGNUP_ANSWERS = {"accept": "yes", "expected_return": "5_10", "risk": "medium", "markets": ["us"], "salary": "prefer_not",
                  "plan_stocks": "60", "plan_commodities": "30", "plan_ipos": "10"}
tiers.TIERS[FULL_TIER] = tiers.Tier(FULL_TIER, "Everything", 0.0, tuple(tiers.FEATURES))


class FakeStore:
    """Stands in for auth.MySQLStore. Same methods, kept in a dict."""

    def __init__(self):
        self.users, self.next_id = {}, 1
        self.profiles = {}               # user_profiles rows by account id
        self.fail_with = None            # set to an exception to make every call raise it
        self.gets = 0                    # how many times the database would have been asked for one account
        self.purged = []                 # ids of accounts removed for good
        self.events = []                 # what the admin page's activity list would show: (kind, user_id, actor_id, detail)
        self.subscriptions = {}          # paid plans (billing.py): account id -> the row
        self.stripe_events = set()       # Stripe messages already handled

    def _check(self):
        if self.fail_with:
            raise self.fail_with

    @staticmethod
    def _public(u):
        return {"id": u["id"], "email": u["email"], "status": u.get("status", "approved"), "is_admin": bool(u.get("is_admin", False)),
                "tier": u.get("tier", FULL_TIER), "created_at": u.get("created_at"), "deleted_at": u.get("deleted_at")}

    def create(self, email, password_hash, status="pending", is_admin=False):
        self._check()
        if any(u["email"] == email for u in self.users.values()):
            raise auth.AuthError("An account with that email already exists. Try signing in instead.", 409)
        user_id, self.next_id = self.next_id, self.next_id + 1
        self.users[user_id] = {"id": user_id, "email": email, "password_hash": password_hash, "status": status, "is_admin": is_admin,
                               "tier": tiers.account_tier(),      # what the real table's column default gives a new sign-up
                               "created_at": 1_700_000_000 + user_id, "last_login_at": None, "reviewed_at": None, "deleted_at": None}
        return user_id

    def find_by_email(self, email):
        self._check()
        u = next((u for u in self.users.values() if u["email"] == email), None)
        return {**self._public(u), "password_hash": u["password_hash"]} if u else None

    def get(self, user_id):
        self._check()
        self.gets += 1
        u = self.users.get(user_id)
        return self._public(u) if u else None

    # The optional profile details (user_profiles in the real database): one dict per account, kept as saved
    def details(self, user_id):
        self._check()
        return dict(self.profiles[user_id]) if user_id in self.profiles else None

    def all_details(self):
        self._check()
        return {uid: {"user_id": uid, **row} for uid, row in self.profiles.items()}

    def save_details(self, user_id, fields, now):
        self._check()
        allowed = ("city", "birth_date", "gender", "profession", "notify_prefs", "invest_range", "interests", "recent_stocks")
        self.profiles.setdefault(user_id, {}).update({k: v for k, v in fields.items() if k in allowed})

    def profile(self, user_id):
        self._check()
        u = self.users.get(user_id)
        return {**self._public(u), "full_name": u.get("full_name"), "last_login_at": u.get("last_login_at")} if u else None

    def set_name(self, user_id, name):
        self._check()
        self.users[user_id]["full_name"] = name

    def list_users(self):
        self._check()
        return [{**self._public(u), "created_at": u.get("created_at"), "last_login_at": u.get("last_login_at"), "reviewed_at": u.get("reviewed_at"),
                 "deleted_at": u.get("deleted_at")} for u in sorted(self.users.values(), key=lambda u: -u["id"])]

    def set_status(self, user_id, status, reviewed_by):
        self._check()
        self.users[user_id]["status"] = status
        self.users[user_id]["reviewed_at"] = 1_800_000_000
        self.users[user_id]["reviewed_by"] = reviewed_by

    def touch_login(self, user_id):
        self._check()
        self.users[user_id]["last_login_at"] = 1_800_000_000

    def mark_deleted(self, user_id, when):
        self._check()
        u = self.users.get(user_id)
        if not u or u["status"] != "approved":
            return False
        u["status"], u["deleted_at"] = "deleted", when
        return True

    def restore(self, user_id):
        self._check()
        u = self.users.get(user_id)
        if not u or u["status"] != "deleted":
            return False
        u["status"], u["deleted_at"] = "approved", None
        return True

    def other_admins(self, user_id):
        self._check()
        return sum(1 for u in self.users.values() if u["is_admin"] and u["status"] == "approved" and u["id"] != user_id)

    def purge_if_expired(self, user_id, cutoff):
        self._check()
        u = self.users.get(user_id)
        if not u or u["status"] != "deleted" or u.get("deleted_at") is None or u["deleted_at"] > cutoff:
            return False
        del self.users[user_id]
        self.purged.append(user_id)
        return True

    def purge_expired(self, cutoff):
        self._check()
        return [user_id for user_id in list(self.users) if self.purge_if_expired(user_id, cutoff)]

    # paid plans (billing.py)
    def get_subscription(self, user_id):
        self._check()
        row = self.subscriptions.get(user_id)
        return dict(row) if row else None

    def find_subscription_by_customer(self, customer_id):
        self._check()
        row = next((r for r in self.subscriptions.values() if r["stripe_customer_id"] == customer_id), None)
        return dict(row) if row else None

    def save_subscription(self, user_id, fields, now):
        self._check()
        if user_id not in self.subscriptions and "stripe_customer_id" not in fields:      # like the real store: only a whole row, with its customer, can start one
            raise auth.AuthError("There is no payment record for this account yet.", 409)
        row = self.subscriptions.setdefault(user_id, {"user_id": user_id, "stripe_customer_id": None, "stripe_subscription_id": None, "status": None, "tier": None,
                                                      "base_tier": None, "granted": False, "current_period_end": None, "cancel_at_period_end": False})
        row.update({k: v for k, v in fields.items() if k in row})
        row["granted"], row["cancel_at_period_end"] = bool(row["granted"]), bool(row["cancel_at_period_end"])
        row["updated_at"] = now

    def subscription_states(self):
        self._check()
        return {uid: {"status": r["status"], "granted": r["granted"], "cancel_at_period_end": r["cancel_at_period_end"]} for uid, r in self.subscriptions.items()}

    def set_tier(self, user_id, level):
        self._check()
        self.users[user_id]["tier"] = int(level)

    def claim_event(self, event_id, kind, now):
        self._check()
        if event_id in self.stripe_events:
            return False
        self.stripe_events.add(event_id)
        return True

    def release_event(self, event_id):
        self.stripe_events.discard(event_id)

    def add_event(self, kind, user_id, actor_id, detail, now):
        self._check()
        self.events.append((kind, user_id, actor_id, detail))


auth.store = FakeStore()


def add_user(email, status="approved", is_admin=False, user_id=None, tier=FULL_TIER):
    """Put an account straight into the fake store (no password needed) and return its id."""
    store = auth.store
    uid = user_id or store.next_id
    store.next_id = max(store.next_id, uid + 1)
    store.users[uid] = {"id": uid, "email": email, "password_hash": "", "status": status, "is_admin": is_admin, "tier": tier,
                        "created_at": 1_700_000_000 + uid, "last_login_at": None, "reviewed_at": None, "deleted_at": None}
    auth.access_cache.invalidate(uid)
    return uid


class AccountsTestCase:
    """Mixin: a fresh fake store, empty caches and rate limits for every test, restored afterwards."""

    def setUp(self):
        self._saved = (auth.store, api.ALLOW_SIGNUP, api.SIGNUP_CODE, api.REQUIRE_APPROVAL)
        auth.store = FakeStore()
        auth.access_cache.clear()
        api._shared.clear()              # ready-made market answers must not carry over from one test to the next
        api.ALLOW_SIGNUP, api.SIGNUP_CODE, api.REQUIRE_APPROVAL = True, "", True
        for limiter in (api._login_by_client, api._login_by_email, api._signups, api._public_hits):
            limiter.reset()
        api._agent_hits.clear()
        # personal data endpoints answer with empty data, so a test can see whether a request got through
        for target, name, value in ((api.portfolio, "list_holdings", []), (api.watchlist, "get_watchlist", [])):
            mock.patch.object(target, name, return_value=value).start()
        self.addCleanup(mock.patch.stopall)

    def tearDown(self):
        auth.store, api.ALLOW_SIGNUP, api.SIGNUP_CODE, api.REQUIRE_APPROVAL = self._saved
        auth.access_cache.clear()
        for limiter in (api._login_by_client, api._login_by_email, api._signups, api._public_hits):
            limiter.reset()
        api._agent_hits.clear()


def signed_in_client(user_id=1, is_admin=False, create=True, tier=FULL_TIER, **kwargs):
    """A test client carrying a valid session cookie for `user_id`, who is made an approved account if it isn't one yet
    (pass create=False for a cookie whose account does not exist; `tier` picks its plan, by default one with everything).
    Also makes sure no test can reach the real database
    through the accounts layer."""
    if not isinstance(auth.store, FakeStore):
        auth.store = FakeStore()
    if create and user_id not in auth.store.users:
        add_user(f"user{user_id}@example.com", "approved", is_admin, user_id, tier)
    auth.access_cache.clear()
    client = TestClient(api.app, **kwargs)
    client.cookies.set(api.SESSION_COOKIE, auth.make_token(user_id))
    return client
