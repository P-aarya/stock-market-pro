"""Paying for a plan through Stripe (billing.py). No network and no database: Stripe is a fake kept in memory, except that its signature
check on the webhook is the real library's. The things that matter most are tested hardest: a plan changes only when Stripe says so,
the same message twice does nothing twice, people can't buy what they shouldn't, and a deleted account stops being charged."""
import hashlib
import hmac
import json
import os
import re
import time
import unittest
from contextlib import contextmanager
from types import SimpleNamespace
from unittest import mock

from fastapi.testclient import TestClient

import _path  # noqa: F401
from _accounts import AccountsTestCase, add_user, signed_in_client
from _fakedb import FakeConn
import api
import auth
import billing
import mailer
import tiers

try:
    import stripe
except ImportError:                      # in requirements.txt, but not every machine has it installed yet
    stripe = None

REAL = {n: t for n, t in tiers.TIERS.items() if n <= 6}
FETCH = {"X-Requested-With": "fetch"}
SITE = "https://aymetrix.example"
KEY = "sk_test_" + "0" * 24                           # made up: the tests never talk to Stripe
HOOK = "whsec_" + "1" * 24
OWNER = "owner@example.com"                           # where the "someone bought a plan" emails go in these tests
PW ="correct-horse-9"
PW_HASH = auth.hash_password(PW)
NAMES = {n: t.name for n, t in REAL.items()}


class FakeStripe:
    """Just the parts of the Stripe library the app uses, in memory. `calls` records what was asked."""

    def __init__(self):
        self.calls, self.customers, self.subs, self.prices, self.configs = [], [], [], {}, []
        self.fail_listing = None                      # an exception raised the next time subscriptions are listed
        self.cancel_fails = None
        self.gone = set()                             # customers that no longer exist at Stripe (deleted there, or made under the other keys)
        self.idem = {}                                # idempotency key -> the first answer, which Stripe repeats for 24 hours (deleted customer or not)
        self.Webhook = stripe.Webhook
        me = self

        def record(name, kw):
            me.calls.append((name, kw))

        def exists(customer):
            if customer in me.gone:                   # what Stripe's library raises for an unknown customer
                err = Exception(f"No such customer: '{customer}'")
                err.code, err.param = "resource_missing", "customer"
                raise err

        class Customer:
            @staticmethod
            def create(**kw):
                record("Customer.create", kw)
                key = kw.get("idempotency_key")
                if key in me.idem:
                    return me.idem[key]
                made = {"id": f"cus_{len(me.customers) + 1}", **kw}
                me.customers.append(made)
                if key:
                    me.idem[key] = made
                return made

        class Price:
            @staticmethod
            def list(lookup_keys=None, active=None, limit=None):
                return {"data": [me.prices[k] for k in (lookup_keys or []) if k in me.prices]}

            @staticmethod
            def create(**kw):
                record("Price.create", kw)
                price = {"id": f"price_{len(me.prices) + 100}", "product": kw["product"], "unit_amount": kw["unit_amount"], "currency": kw["currency"],
                         "recurring": kw["recurring"], "lookup_key": kw["lookup_key"], "metadata": kw.get("metadata", {})}
                me.prices[kw["lookup_key"]] = price
                return price

        class Product:
            @staticmethod
            def create(**kw):
                record("Product.create", kw)
                return {"id": f"prod_{kw['metadata']['tier']}", **kw}

            @staticmethod
            def modify(pid, **kw):
                record("Product.modify", {"id": pid, **kw})

        class CheckoutSession:
            @staticmethod
            def create(**kw):
                record("checkout.Session.create", kw)
                exists(kw.get("customer"))
                return {"id": "cs_1", "url": "https://checkout.stripe.test/pay/cs_1"}

        class PortalSession:
            @staticmethod
            def create(**kw):
                record("billing_portal.Session.create", kw)
                exists(kw.get("customer"))
                return {"id": "bps_1", "url": "https://billing.stripe.test/session/bps_1"}

        class PortalConfiguration:
            @staticmethod
            def list(**kw):
                return {"data": list(me.configs)}

            @staticmethod
            def create(**kw):
                record("Configuration.create", kw)
                me.configs.append({"id": f"bpc_{len(me.configs) + 1}", **kw})

            @staticmethod
            def modify(cid, **kw):
                record("Configuration.modify", {"id": cid, **kw})

        class Subscription:
            @staticmethod
            def list(customer=None, status=None, limit=None):
                record("Subscription.list", {"customer": customer})
                exists(customer)
                if me.fail_listing:
                    raise me.fail_listing
                return {"data": [s for s in me.subs if s["customer"] == customer]}

            @staticmethod
            def retrieve(sid):
                return next(s for s in me.subs if s["id"] == sid)

            @staticmethod
            def cancel(sid):
                record("Subscription.cancel", {"id": sid})
                if me.cancel_fails:
                    raise me.cancel_fails
                next(s for s in me.subs if s["id"] == sid)["status"] = "canceled"

        self.Customer, self.Price, self.Product, self.Subscription = Customer, Price, Product, Subscription
        self.checkout = SimpleNamespace(Session=CheckoutSession)
        self.billing_portal = SimpleNamespace(Session=PortalSession, Configuration=PortalConfiguration)

    def stock_prices(self):
        for level, plan in billing.paid_plans():
            self.prices[billing.lookup_key(level)] = {"id": f"price_{level}", "product": f"prod_{level}", "unit_amount": int(round(plan.price * 100)), "currency": "usd",
                                                      "recurring": {"interval": "month"}, "lookup_key": billing.lookup_key(level), "metadata": {"tier": str(level)}}
        return self

    def asked(self, name):
        return [kw for n, kw in self.calls if n == name]


def subscription(level=3, status="active", customer="cus_1", sid="sub_1", ends=1_900_000_000, cancel=False, created=1_800_000_000, price=None):
    """A subscription as Stripe's current API shapes it (the period end is on the item)."""
    price = price if price is not None else {"id": f"price_{level}", "lookup_key": billing.lookup_key(level), "metadata": {"tier": str(level)}}
    return {"id": sid, "status": status, "customer": customer, "created": created, "cancel_at_period_end": cancel, "cancel_at": None,
            "items": {"data": [{"id": "si_1", "current_period_end": ends, "price": price}]}}


def event(kind, obj, eid="evt_1"):
    return {"id": eid, "object": "event", "type": kind, "data": {"object": obj}}


def signed(payload, secret=HOOK, at=None):
    body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    stamp = int(at or time.time())
    return body, f"t={stamp},v1=" + hmac.new(secret.encode(), f"{stamp}.".encode() + body, hashlib.sha256).hexdigest()


@unittest.skipIf(stripe is None, "the stripe package is not installed here (pip install -r requirements.txt)")
class BillingCase(AccountsTestCase, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.fake = FakeStripe().stock_prices()
        mock.patch.dict(tiers.TIERS, REAL, clear=True).start()
        mock.patch.dict(os.environ, {"STRIPE_SECRET_KEY": KEY, "STRIPE_WEBHOOK_SECRET": HOOK, "APP_URL": SITE,
                                     "PURCHASE_EMAIL": OWNER, "SUPPORT_EMAIL": ""}).start()
        self.mails = []                                          # the emails the site would have sent, caught here instead
        mock.patch.object(mailer, "send", lambda to, subject, text, html_body: self.mails.append(
            {"to": to, "subject": subject, "text": text, "html": html_body})).start()
        mock.patch.object(billing, "_sdk", lambda: self.fake).start()
        billing._forget(); api._billing_hits.reset()

    def person(self, email="pay@example.com", tier=1):
        uid = add_user(email, tier=tier)
        return uid, signed_in_client(uid, tier=tier)

    def tier_of(self, uid):
        return auth.store.users[uid]["tier"]

    def subscribe(self, uid, level=3, status="active", customer="cus_1", base=1, **kw):
        """The state after a successful purchase: a customer row, a subscription at Stripe, and the sync that follows."""
        if not auth.store.get_subscription(uid):
            auth.store.save_subscription(uid, {"stripe_customer_id": customer, "granted": 0, "base_tier": base}, 0)
        self.fake.subs[:] = [s for s in self.fake.subs if s["customer"] != customer] + [subscription(level, status, customer, **kw)]
        return billing.sync_customer(customer)

    def kinds(self):
        return [e[0] for e in auth.store.events]

    def post_event(self, payload, secret=HOOK, **headers):
        body, header = signed(payload, secret)
        return TestClient(api.app).post("/api/billing/webhook", content=body, headers={"stripe-signature": header, "content-type": "application/json", **headers})


class ThePlansInStripe(BillingCase):
    def test_every_paid_plan_gets_a_name_made_from_its_number_and_the_free_plan_none(self):
        self.assertEqual([n for n, _ in billing.paid_plans()], [2, 3, 4, 5, 6])
        self.assertEqual(billing.lookup_key(3), "aymetrix_tier3_monthly")
        for level in range(2, 7):
            self.assertEqual(billing.level_of({"lookup_key": billing.lookup_key(level)}), level)
        self.assertIsNone(billing.level_of({"lookup_key": "aymetrix_tier1_monthly"}))          # Free is not for sale
        self.assertIsNone(billing.level_of({"lookup_key": "someone_elses_price"}))
        self.assertIsNone(billing.level_of({"lookup_key": "aymetrix_tier9_monthly"}))
        self.assertEqual(billing.level_of({"metadata": {"tier": "4"}}), 4)                      # falls back to the price's own note
        self.assertIsNone(billing.level_of(None))

    def test_setup_creates_a_product_and_monthly_price_for_each_paid_plan_at_the_price_in_tiers_py(self):
        self.fake = FakeStripe()
        mock.patch.object(billing, "_sdk", lambda: self.fake).start()
        lines = billing.setup_plans(self.fake, SITE)
        made = self.fake.asked("Price.create")
        self.assertEqual([(k["lookup_key"], k["unit_amount"], k["currency"], k["recurring"]) for k in made],
                         [(f"aymetrix_tier{n}_monthly", int(round(REAL[n].price * 100)), "usd", {"interval": "month"}) for n in range(2, 7)])
        self.assertEqual([k["name"] for k in self.fake.asked("Product.create")], [f"Aymetrix {NAMES[n]}" for n in range(2, 7)])
        self.assertEqual(sum("created at" in line for line in lines), 5)

    def test_running_setup_again_changes_nothing(self):
        self.fake = FakeStripe()
        billing.setup_plans(self.fake, SITE)
        before = len(self.fake.calls)
        lines = billing.setup_plans(self.fake, SITE)
        self.assertEqual([n for n, _ in self.fake.calls[before:] if n in ("Price.create", "Product.create", "Configuration.create")], [])
        self.assertEqual(sum("already there" in line for line in lines), 5)

    def test_a_changed_price_gets_a_new_stripe_price_that_takes_over_the_name(self):
        self.fake = FakeStripe().stock_prices()
        self.fake.prices["aymetrix_tier2_monthly"]["unit_amount"] = 500                        # Stripe has an old amount
        billing.setup_plans(self.fake, SITE)
        made = self.fake.asked("Price.create")
        self.assertEqual([(k["lookup_key"], k["unit_amount"], k["transfer_lookup_key"]) for k in made], [("aymetrix_tier2_monthly", 999, True)])

    def test_a_renamed_plan_renames_its_stripe_product(self):
        self.fake = FakeStripe().stock_prices()
        billing.setup_plans(self.fake, SITE)
        self.assertIn(("Product.modify", {"id": "prod_3", "name": f"Aymetrix {NAMES[3]}"}), self.fake.calls)

    def test_the_customer_portal_lets_people_cancel_at_period_end_and_switch_between_all_five_plans(self):
        self.fake = FakeStripe().stock_prices()
        billing.setup_plans(self.fake, SITE)
        config = self.fake.asked("Configuration.create")[0]
        features = config["features"]
        self.assertEqual(config["metadata"], {"app": "aymetrix"})
        self.assertEqual(features["subscription_cancel"]["mode"], "at_period_end")
        update = features["subscription_update"]
        self.assertEqual(update["default_allowed_updates"], ["price"]); self.assertEqual(update["proration_behavior"], "create_prorations")
        self.assertEqual(update["products"], [{"product": f"prod_{n}", "prices": [f"price_{n}"]} for n in range(2, 7)])
        self.assertEqual(update["schedule_at_period_end"], {"conditions": [{"type": "decreasing_item_amount"}]})        # downgrades wait for the period's end
        self.assertTrue(features["payment_method_update"]["enabled"] and features["invoice_history"]["enabled"])
        self.assertEqual(config["default_return_url"], f"{SITE}/?billing=portal")
        billing.setup_plans(self.fake, SITE)
        self.assertEqual(len(self.fake.asked("Configuration.create")), 1); self.assertEqual(len(self.fake.asked("Configuration.modify")), 1)

    def test_check_says_what_is_missing_without_changing_anything(self):
        empty = FakeStripe()
        lines = billing.check(empty)
        self.assertEqual(sum("NOT in Stripe yet" in line for line in lines), 5); self.assertIn("NOT set up yet", lines[-1])
        self.assertEqual([n for n, _ in empty.calls if n != "Subscription.list"], [])


class StartingAPayment(BillingCase):
    def buy(self, client, plan, **kw):
        return client.post("/api/billing/checkout", json={"plan": plan}, headers=FETCH, **kw)

    def test_a_free_account_gets_stripes_payment_page_for_the_plan_it_chose(self):
        uid, c = self.person()
        r = self.buy(c, 3)
        self.assertEqual((r.status_code, r.json()), (200, {"status": "success", "url": "https://checkout.stripe.test/pay/cs_1"}))
        ask = self.fake.asked("checkout.Session.create")[0]
        self.assertEqual((ask["mode"], ask["client_reference_id"], ask["customer"], ask["line_items"]), ("subscription", str(uid), "cus_1", [{"price": "price_3", "quantity": 1}]))
        self.assertEqual((ask["success_url"], ask["cancel_url"]), (f"{SITE}/?billing=success", f"{SITE}/?billing=cancel"))
        self.assertEqual(ask["subscription_data"], {"metadata": {"user_id": str(uid), "tier": "3"}})

    def test_the_account_is_known_to_stripe_once_and_remembers_the_plan_to_go_back_to(self):
        uid, c = self.person()
        self.buy(c, 3); self.buy(c, 4)
        self.assertEqual(len(self.fake.asked("Customer.create")), 1)                            # a second attempt reuses the customer
        self.assertEqual(self.fake.asked("Customer.create")[0]["metadata"], {"user_id": str(uid)})
        row = auth.store.get_subscription(uid)
        self.assertEqual((row["stripe_customer_id"], row["base_tier"], row["granted"]), ("cus_1", 1, False))
        self.assertEqual(self.tier_of(uid), 1)                                                   # nothing changed by merely starting

    def test_nobody_can_buy_what_they_shouldnt(self):
        uid, c = self.person(tier=3)
        for plan, why in ((1, "free"), (3, "the plan they are on"), (2, "a lower plan"), (99, "no such plan")):
            r = self.buy(c, plan)
            self.assertGreaterEqual(r.status_code, 400, why); self.assertEqual(r.json()["status"], "error", why)
        self.assertEqual(self.fake.asked("checkout.Session.create"), [])
        self.assertEqual(self.buy(c, 5).status_code, 200)                                        # a higher one is fine
        self.assertEqual(c.post("/api/billing/checkout", json={}, headers=FETCH).status_code, 400)
        self.assertEqual(c.post("/api/billing/checkout", json={"plan": "gold"}, headers=FETCH).status_code, 422)

    def test_someone_who_already_pays_is_sent_to_change_their_plan_not_to_pay_twice(self):
        uid, c = self.person()
        self.subscribe(uid, 3)
        r = self.buy(c, 5)
        self.assertEqual(r.status_code, 409); self.assertIn("without charging you twice", r.json()["message"])
        self.assertEqual(self.fake.asked("checkout.Session.create"), [])

    def test_it_needs_a_signed_in_person_and_the_apps_own_header(self):
        self.assertEqual(TestClient(api.app).post("/api/billing/checkout", json={"plan": 3}, headers=FETCH).status_code, 401)
        uid, c = self.person()
        self.assertEqual(c.post("/api/billing/checkout", json={"plan": 3}).status_code, 403)    # no header: could be another site
        self.assertEqual(self.fake.calls, [])

    def test_every_plan_including_free_may_ask_but_administrators_and_previews_have_nothing_to_buy(self):
        for level in range(1, 6):
            self.assertEqual(self.buy(signed_in_client(50 + level, tier=level), 6).status_code, 200, level)
        admin = signed_in_client(70, is_admin=True)
        self.assertEqual(self.buy(admin, 3).status_code, 403)

    def test_without_a_stripe_key_it_says_so_and_asks_for_nothing(self):
        with mock.patch.dict(os.environ, {"STRIPE_SECRET_KEY": ""}):
            uid, c = self.person()
            r = self.buy(c, 3)
        self.assertEqual(r.status_code, 503); self.assertIn("ask an administrator", r.json()["message"]); self.assertEqual(self.fake.calls, [])

    def test_without_the_sites_own_address_it_refuses_rather_than_send_stripe_a_broken_link(self):
        with mock.patch.dict(os.environ, {"APP_URL": "", "RENDER_EXTERNAL_URL": ""}):
            uid, c = self.person()
            r = self.buy(c, 3)
        self.assertEqual(r.status_code, 503); self.assertEqual(self.fake.asked("checkout.Session.create"), [])

    def test_a_plan_that_is_not_in_stripe_yet_is_explained(self):
        self.fake.prices.clear(); billing._forget()
        uid, c = self.person()
        r = self.buy(c, 3)
        self.assertEqual(r.status_code, 503); self.assertIn("isn't set up for payment", r.json()["message"])

    def test_a_stripe_failure_is_told_kindly_and_leaks_nothing(self):
        uid, c = self.person()
        with mock.patch.object(self.fake.checkout.Session, "create", side_effect=RuntimeError("boom " + KEY)), self.assertLogs("uvicorn.error", level="ERROR"):
            r = self.buy(c, 3)
        self.assertEqual(r.status_code, 502); self.assertNotIn(KEY, r.text); self.assertNotIn("boom", r.text)

    def test_the_number_of_attempts_is_limited(self):
        uid, c = self.person()
        codes = [self.buy(c, 3).status_code for _ in range(14)]
        self.assertEqual(codes[:12], [200] * 12); self.assertEqual(codes[12:], [429, 429])


class ManagingASubscription(BillingCase):
    def portal(self, client, plan=None):
        return client.post("/api/billing/portal", json={"plan": plan} if plan else {}, headers=FETCH)

    def test_someone_with_no_subscription_is_told_so(self):
        uid, c = self.person()
        r = self.portal(c)
        self.assertEqual(r.status_code, 404); self.assertEqual(self.fake.asked("billing_portal.Session.create"), [])

    def test_a_subscriber_gets_stripes_page_for_cards_invoices_and_cancelling(self):
        uid, c = self.person(); self.subscribe(uid, 3)
        self.fake.configs.append({"id": "bpc_9", "metadata": {"app": "aymetrix"}}); billing._forget()
        r = self.portal(c)
        self.assertEqual((r.status_code, r.json()["url"]), (200, "https://billing.stripe.test/session/bps_1"))
        ask = self.fake.asked("billing_portal.Session.create")[0]
        self.assertEqual((ask["customer"], ask["return_url"], ask["configuration"]), ("cus_1", f"{SITE}/?billing=portal", "bpc_9"))
        self.assertNotIn("flow_data", ask)

    def test_upgrading_opens_stripes_confirmation_of_that_exact_switch(self):
        uid, c = self.person(); self.subscribe(uid, 3)
        r = self.portal(c, 5)
        self.assertEqual(r.status_code, 200)
        flow = self.fake.asked("billing_portal.Session.create")[0]["flow_data"]
        self.assertEqual(flow, {"type": "subscription_update_confirm", "subscription_update_confirm": {
            "subscription": "sub_1", "items": [{"id": "si_1", "price": "price_5", "quantity": 1}]}})

    def test_a_switch_that_makes_no_sense_is_refused(self):
        uid, c = self.person(); self.subscribe(uid, 4)
        for plan in (4, 2):
            self.assertEqual(self.portal(c, plan).status_code, 409, plan)
        self.assertEqual(self.portal(c, 1).status_code, 400)                                     # Free isn't for sale at all
        other, c2 = self.person("other@example.com")
        auth.store.save_subscription(other, {"stripe_customer_id": "cus_7", "granted": 0}, 0)    # a customer who is not subscribed
        self.assertEqual(self.portal(c2, 5).status_code, 409)

    def test_a_subscription_with_several_items_cant_be_switched_here(self):
        uid, c = self.person(); self.subscribe(uid, 3)
        self.fake.subs[0]["items"]["data"].append({"id": "si_2", "price": {}})
        self.assertEqual(self.portal(c, 5).status_code, 409)

    def test_it_needs_a_sign_in_and_the_header_and_a_key(self):
        self.assertEqual(TestClient(api.app).post("/api/billing/portal", json={}, headers=FETCH).status_code, 401)
        uid, c = self.person(); self.subscribe(uid, 3)
        self.assertEqual(c.post("/api/billing/portal", json={}).status_code, 403)
        with mock.patch.dict(os.environ, {"STRIPE_SECRET_KEY": ""}):
            self.assertEqual(self.portal(c).status_code, 503)


class WhatStripeTellsUs(BillingCase):
    def setUp(self):
        super().setUp()
        self.uid, self.c = self.person()
        auth.store.save_subscription(self.uid, {"stripe_customer_id": "cus_1", "granted": 0, "base_tier": 1}, 0)

    def send(self, kind="customer.subscription.updated", eid="evt_1", obj=None, **kw):
        return self.post_event(event(kind, obj or subscription(**kw), eid))

    def test_a_signed_message_about_a_paid_subscription_puts_the_account_on_that_plan(self):
        self.fake.subs.append(subscription(3))
        r = self.send()
        self.assertEqual((r.status_code, r.json()["message"]), (200, "ok"))
        row = auth.store.get_subscription(self.uid)
        self.assertEqual((self.tier_of(self.uid), row["granted"], row["tier"], row["base_tier"], row["status"], row["current_period_end"]), (3, True, 3, 1, "active", 1_900_000_000))
        self.assertIn(("subscription_started", self.uid, self.uid, NAMES[3]), auth.store.events)

    def test_the_page_the_browser_comes_back_to_changes_nothing_only_stripe_does(self):
        self.assertEqual(TestClient(api.app).get("/?billing=success").status_code in (200, 302, 401), True)
        self.assertEqual((self.tier_of(self.uid), auth.store.get_subscription(self.uid)["granted"]), (1, False))
        self.c.get("/?billing=success")
        self.assertEqual(self.tier_of(self.uid), 1)

    def test_messages_that_arent_signed_properly_are_refused_and_change_nothing(self):
        self.fake.subs.append(subscription(3))
        body, header = signed(event("customer.subscription.updated", subscription(3)))
        client = TestClient(api.app)
        cases = {"no signature": {}, "a made-up signature": {"stripe-signature": "t=1,v1=00"}, "the wrong secret": {"stripe-signature": signed(body, "whsec_" + "9" * 24)[1]},
                 "a signature from long ago": {"stripe-signature": signed(body, at=time.time() - 3600)[1]}}
        for why, headers in cases.items():
            r = client.post("/api/billing/webhook", content=body, headers={"content-type": "application/json", **headers})
            self.assertEqual(r.status_code, 400, why)
        self.assertEqual((self.tier_of(self.uid), self.fake.asked("Subscription.list")), (1, []))

    def test_a_signed_message_that_isnt_json_is_refused(self):
        body, header = signed(b"not json at all")
        self.assertEqual(TestClient(api.app).post("/api/billing/webhook", content=body, headers={"stripe-signature": header}).status_code, 400)

    def test_without_a_webhook_secret_nothing_is_accepted(self):
        with mock.patch.dict(os.environ, {"STRIPE_WEBHOOK_SECRET": ""}):
            self.assertEqual(self.send().status_code, 503)

    def test_a_huge_message_is_turned_away(self):
        body = b"{" + b" " * (billing.MAX_BODY + 10) + b"}"
        r = TestClient(api.app).post("/api/billing/webhook", content=body, headers={"stripe-signature": "t=1,v1=0"})
        self.assertEqual(r.status_code, 413)

    def test_it_needs_no_sign_in_because_it_is_stripe_calling_but_nothing_else_does(self):
        self.assertIn("/api/billing/webhook", api._OPEN_PATHS)
        self.assertNotIn("/api/billing/checkout", api._OPEN_PATHS); self.assertNotIn("/api/billing/portal", api._OPEN_PATHS)

    def test_kinds_of_message_we_dont_use_are_acknowledged_and_ignored(self):
        r = self.post_event(event("charge.refunded", {"customer": "cus_1"}, "evt_9"))
        self.assertEqual((r.status_code, r.json()["message"]), (200, "ignored")); self.assertEqual(self.fake.asked("Subscription.list"), [])

    def test_the_same_message_twice_is_acted_on_once(self):
        self.fake.subs.append(subscription(3))
        first, second = self.send(eid="evt_7"), self.send(eid="evt_7")
        self.assertEqual((first.json()["message"], second.json()["message"]), ("ok", "already handled"))
        self.assertEqual(len(self.fake.asked("Subscription.list")), 1)
        self.assertEqual(self.kinds().count("subscription_started"), 1)

    def test_messages_out_of_order_cant_undo_the_truth(self):
        self.fake.subs.append(subscription(3, "active"))
        self.send("customer.subscription.updated", "evt_new")
        self.send("customer.subscription.deleted", "evt_old", subscription(3, "canceled"))       # a stale message arriving late
        self.assertEqual(self.tier_of(self.uid), 3)                                                # Stripe still says active, so it stays

    def test_a_subscription_that_ends_puts_the_account_back_where_it_was(self):
        self.fake.subs.append(subscription(3))
        self.send(eid="evt_a")
        self.fake.subs[0]["status"] = "canceled"
        r = self.send("customer.subscription.deleted", "evt_b")
        self.assertEqual(r.status_code, 200)
        row = auth.store.get_subscription(self.uid)
        self.assertEqual((self.tier_of(self.uid), row["granted"], row["tier"], row["status"]), (1, False, None, "canceled"))
        self.assertIn(("subscription_ended", self.uid, self.uid, "back to Free"), auth.store.events)

    def test_a_failed_payment_keeps_the_plan_while_stripe_retries_and_is_noted_for_the_administrators(self):
        self.fake.subs.append(subscription(3))
        self.send(eid="evt_a")
        self.fake.subs[0]["status"] = "past_due"
        r = self.send("invoice.payment_failed", "evt_b", {"id": "in_1", "customer": "cus_1"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual((self.tier_of(self.uid), auth.store.get_subscription(self.uid)["status"]), (3, "past_due"))
        self.assertIn(("payment_failed", self.uid, self.uid, ""), auth.store.events)

    def test_a_paid_invoice_brings_a_lapsed_account_back(self):
        self.fake.subs.append(subscription(3, "past_due")); self.send(eid="evt_a")
        self.fake.subs[0]["status"] = "active"
        self.send("invoice.paid", "evt_b", {"id": "in_2", "customer": "cus_1"})
        self.assertEqual(auth.store.get_subscription(self.uid)["status"], "active")

    def test_checkout_finishing_links_a_customer_we_hadnt_linked_and_gives_them_the_plan(self):
        other, _ = self.person("late@example.com")                                                 # no customer row yet
        self.fake.subs.append(subscription(4, customer="cus_5"))
        obj = {"id": "cs_5", "client_reference_id": str(other), "customer": "cus_5", "subscription": "sub_1"}
        r = self.post_event(event("checkout.session.completed", obj, "evt_c"))
        self.assertEqual(r.status_code, 200); self.assertEqual(self.tier_of(other), 4)
        self.assertEqual(auth.store.get_subscription(other)["stripe_customer_id"], "cus_5")

    def test_a_checkout_cant_hand_a_customer_to_the_wrong_account(self):
        other, _ = self.person("late@example.com")
        self.fake.subs.append(subscription(4, customer="cus_1"))                                   # cus_1 already belongs to self.uid
        obj = {"id": "cs_5", "client_reference_id": str(other), "customer": "cus_1"}
        self.post_event(event("checkout.session.completed", obj, "evt_d"))
        self.assertEqual((self.tier_of(other), auth.store.get_subscription(other)), (1, None)); self.assertEqual(self.tier_of(self.uid), 4)

    def test_a_customer_we_dont_know_is_acknowledged_without_harm(self):
        self.fake.subs.append(subscription(3, customer="cus_unknown"))
        with self.assertLogs("billing", level="WARNING"):
            r = self.send(obj=subscription(3, customer="cus_unknown"))
        self.assertEqual(r.status_code, 200); self.assertEqual(self.tier_of(self.uid), 1)

    def test_if_asking_stripe_fails_the_message_is_not_marked_done_so_the_retry_works(self):
        self.fake.subs.append(subscription(3))
        self.fake.fail_listing = RuntimeError("Stripe is down")
        with self.assertLogs("billing", level="ERROR"):
            first = self.send(eid="evt_r")
        self.assertEqual((first.status_code, self.tier_of(self.uid)), (500, 1))
        self.fake.fail_listing = None
        again = self.send(eid="evt_r")
        self.assertEqual((again.status_code, again.json()["message"], self.tier_of(self.uid)), (200, "ok", 3))


class ThePlanFollowsStripe(BillingCase):
    def setUp(self):
        super().setUp()
        self.uid, _ = self.person()

    def test_each_state_of_a_subscription_is_either_on_or_off(self):
        for status, on in (("active", True), ("trialing", True), ("past_due", True), ("unpaid", False), ("canceled", False), ("incomplete", False),
                           ("incomplete_expired", False), ("paused", False)):
            auth.store.subscriptions.clear(); auth.store.users[self.uid]["tier"] = 1
            self.subscribe(self.uid, 3, status)
            self.assertEqual(self.tier_of(self.uid), 3 if on else 1, status)

    def test_changing_plan_moves_the_account_and_keeps_the_plan_to_go_back_to(self):
        self.subscribe(self.uid, 3)
        self.assertEqual(self.subscribe(self.uid, 5), f"changed from {NAMES[3]} to {NAMES[5]}")
        row = auth.store.get_subscription(self.uid)
        self.assertEqual((self.tier_of(self.uid), row["tier"], row["base_tier"]), (5, 5, 1))
        self.assertIn(("subscription_changed", self.uid, self.uid, f"{NAMES[3]} to {NAMES[5]}"), auth.store.events)
        self.fake.subs[0]["status"] = "canceled"; billing.sync_customer("cus_1")
        self.assertEqual(self.tier_of(self.uid), 1)

    def test_an_older_account_goes_back_to_the_plan_it_had_not_to_free(self):
        auth.store.users[self.uid]["tier"] = 2
        self.subscribe(self.uid, 4, base=2)
        self.assertEqual(self.tier_of(self.uid), 4)
        self.fake.subs[0]["status"] = "canceled"; billing.sync_customer("cus_1")
        self.assertEqual(self.tier_of(self.uid), 2)

    def test_the_plan_to_go_back_to_is_worked_out_when_nobody_recorded_it(self):
        auth.store.users[self.uid]["tier"] = 2
        auth.store.save_subscription(self.uid, {"stripe_customer_id": "cus_1", "granted": 0}, 0)    # no base_tier saved
        self.fake.subs.append(subscription(4)); billing.sync_customer("cus_1")
        self.assertEqual(auth.store.get_subscription(self.uid)["base_tier"], 2)

    def test_the_same_news_again_changes_nothing_and_logs_nothing_more(self):
        self.subscribe(self.uid, 3)
        before = list(auth.store.events)
        self.assertEqual(billing.sync_customer("cus_1"), "unchanged"); self.assertEqual(auth.store.events, before)

    def test_cancelling_at_the_end_of_the_period_keeps_the_plan_until_then(self):
        self.subscribe(self.uid, 3, cancel=True)
        row = auth.store.get_subscription(self.uid)
        self.assertEqual((self.tier_of(self.uid), row["cancel_at_period_end"], row["granted"]), (3, True, True))
        self.fake.subs[0]["cancel_at_period_end"] = False; self.fake.subs[0]["cancel_at"] = 1_950_000_000      # the newer way Stripe says it
        billing.sync_customer("cus_1")
        self.assertTrue(auth.store.get_subscription(self.uid)["cancel_at_period_end"])
        self.fake.subs[0]["cancel_at"] = None; billing.sync_customer("cus_1")                                # they changed their mind
        self.assertFalse(auth.store.get_subscription(self.uid)["cancel_at_period_end"])

    def test_the_period_end_is_read_from_the_item_or_from_an_older_subscription(self):
        self.subscribe(self.uid, 3)
        self.assertEqual(auth.store.get_subscription(self.uid)["current_period_end"], 1_900_000_000)
        old = subscription(3); old["items"]["data"][0].pop("current_period_end"); old["current_period_end"] = 1_700_000_000
        self.fake.subs[0] = old; billing.sync_customer("cus_1")
        self.assertEqual(auth.store.get_subscription(self.uid)["current_period_end"], 1_700_000_000)

    def test_two_live_subscriptions_count_as_the_higher_plan(self):
        auth.store.save_subscription(self.uid, {"stripe_customer_id": "cus_1", "granted": 0, "base_tier": 1}, 0)
        self.fake.subs[:] = [subscription(3, sid="sub_a"), subscription(5, sid="sub_b")]
        with self.assertLogs("billing", level="WARNING"):
            billing.sync_customer("cus_1")
        self.assertEqual(self.tier_of(self.uid), 5)

    def test_a_price_that_is_not_one_of_ours_never_grants_a_plan(self):
        self.subscribe(self.uid, 3, price={"id": "price_other", "lookup_key": "someone_elses", "metadata": {}})
        self.assertEqual((self.tier_of(self.uid), auth.store.get_subscription(self.uid)["granted"]), (1, False))

    def test_a_subscription_that_has_vanished_from_stripe_ends_the_plan(self):
        self.subscribe(self.uid, 3)
        self.fake.subs.clear()
        self.assertTrue(billing.sync_customer("cus_1").startswith("ended"))
        self.assertEqual(self.tier_of(self.uid), 1)

    def test_an_administrator_setting_a_plan_by_hand_is_overridden_only_while_someone_pays(self):
        self.subscribe(self.uid, 3)
        auth.store.users[self.uid]["tier"] = 6                                                      # set-plan on a paying account
        billing.sync_customer("cus_1")
        self.assertEqual(self.tier_of(self.uid), 3)
        self.fake.subs[0]["status"] = "canceled"; billing.sync_customer("cus_1")
        auth.store.users[self.uid]["tier"] = 6; billing.sync_customer("cus_1")                      # no longer paying: left alone
        self.assertEqual(self.tier_of(self.uid), 6)


class ACustomerThatIsGone(BillingCase):
    """Test mode and live mode are separate worlds, and a customer can be deleted in Stripe's dashboard. Either way the customer
    we saved no longer exists, and that must not lock the account out of paying (found by running against a real Stripe test account)."""

    def buy(self, client, plan):
        return client.post("/api/billing/checkout", json={"plan": plan}, headers=FETCH)

    def test_someone_who_never_paid_gets_a_new_customer_and_the_payment_page_instead_of_an_error(self):
        uid, c = self.person()
        self.buy(c, 3)
        self.fake.gone.add("cus_1")
        r = self.buy(c, 3)
        self.assertEqual((r.status_code, r.json()["status"]), (200, "success"))
        made = self.fake.asked("Customer.create")
        self.assertEqual(len(made), 2)
        self.assertNotEqual(made[0]["idempotency_key"], made[1]["idempotency_key"])            # the old key would hand back the customer that is gone
        self.assertEqual(self.fake.asked("checkout.Session.create")[-1]["customer"], "cus_2")
        row = auth.store.get_subscription(uid)
        self.assertEqual((row["stripe_customer_id"], row["granted"], row["base_tier"], self.tier_of(uid)), ("cus_2", False, 1, 1))

    def test_a_subscriber_whose_customer_is_gone_is_told_and_goes_back_to_their_old_plan_then_can_pay_again(self):
        uid, c = self.person()
        self.fake.customers.append({"id": "cus_1"})                                               # so the next one Stripe makes is cus_2
        self.subscribe(uid, 3)
        self.assertEqual(self.tier_of(uid), 3)
        self.fake.gone.add("cus_1")
        r = c.post("/api/billing/portal", json={}, headers=FETCH)
        self.assertEqual(r.status_code, 409); self.assertIn("couldn't find your subscription", r.json()["message"])
        self.assertEqual(self.tier_of(uid), 1); self.assertFalse(auth.store.get_subscription(uid)["granted"])
        self.assertIn("subscription_ended", self.kinds())
        again = self.buy(c, 3)                                                                    # and they are not stuck
        self.assertEqual(again.status_code, 200)
        self.assertEqual(auth.store.get_subscription(uid)["stripe_customer_id"], "cus_2")

    def test_a_message_about_a_customer_that_is_gone_ends_the_plan_instead_of_failing(self):
        uid, c = self.person()
        self.subscribe(uid, 3)
        self.fake.gone.add("cus_1")
        r = self.post_event(event("customer.subscription.deleted", {"id": "sub_1", "customer": "cus_1"}))
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.tier_of(uid), 1)

    def test_an_account_can_still_be_deleted_when_its_customer_is_gone(self):
        uid, c = self.person()
        auth.store.users[uid]["password_hash"] = PW_HASH
        self.subscribe(uid, 3)
        self.fake.gone.add("cus_1")
        gone = Exception("No such subscription"); gone.code = "resource_missing"
        self.fake.cancel_fails = gone
        self.assertEqual(c.post("/api/profile/delete", json={"password": PW}, headers=FETCH).status_code, 200)
        self.assertEqual(auth.store.users[uid]["status"], "deleted")

    def test_stripe_repeating_an_old_answer_for_a_key_that_names_a_deleted_customer_is_not_a_dead_end(self):
        """Found by the owner on their own computer: Stripe answers a key it saw in the last 24 hours with the first answer, even when that
        customer has been deleted. The dev server forgets its accounts when it restarts, so the same account asked with the same key again."""
        uid, c = self.person()
        self.buy(c, 3)                                            # cus_1, made with the account's key
        self.fake.gone.add("cus_1")
        self.buy(c, 3)                                            # cus_2 replaces it
        self.fake.gone.add("cus_2")
        auth.store.subscriptions.clear()                          # the server forgot this account's row: same account, same key
        r = self.buy(c, 3)
        self.assertEqual((r.status_code, r.json()["status"]), (200, "success"))
        self.assertEqual(auth.store.get_subscription(uid)["stripe_customer_id"], "cus_3")

    def test_a_replacement_customer_never_reuses_a_key(self):
        uid, c = self.person()
        self.buy(c, 3); self.fake.gone.add("cus_1")
        self.buy(c, 3); self.fake.gone.add("cus_2")
        self.buy(c, 3)
        keys = [k["idempotency_key"] for k in self.fake.asked("Customer.create")]
        self.assertEqual(len(keys), len(set(keys)))

    def test_two_requests_finding_the_customer_gone_make_only_one_new_one(self):
        uid, c = self.person()
        self.buy(c, 3); self.fake.gone.add("cus_1")
        user = auth.store.get(uid)
        first, second = billing._replace_customer(self.fake, user, "cus_1"), billing._replace_customer(self.fake, user, "cus_1")
        self.assertEqual((first, second), ("cus_2", "cus_2"))
        self.assertEqual(len(self.fake.asked("Customer.create")), 2)                 # the first one and one replacement, not a third

    def test_other_stripe_errors_are_still_errors(self):
        uid, c = self.person()
        self.buy(c, 3)
        err = Exception("rate limited"); err.code, err.param = "rate_limit", "customer"
        self.fake.fail_listing = err
        with self.assertRaises(Exception):
            billing.sync_customer("cus_1")
        odd = Exception("No such price"); odd.code, odd.param = "resource_missing", "price"      # a missing price is not a missing customer
        self.assertTrue(billing._missing(odd)); self.assertFalse(billing._missing(odd, "customer"))


class WhenPayingIsNotWorking(BillingCase):
    """On the live site the owner reported 'the payment page does not show up'. What went wrong has to be visible, to the person in words
    that are true and to the owner in the log and in `manage_stripe.py check`."""

    def buy(self, client, plan=3):
        return client.post("/api/billing/checkout", json={"plan": plan}, headers=FETCH)

    def test_a_database_that_refuses_is_reported_as_that_and_not_as_the_payment_provider(self):
        uid, c = self.person()
        refuse = auth.AuthError("Payments can't be saved just now. Please try again in a minute.", 503)
        with mock.patch.object(auth.store, "save_subscription", side_effect=refuse):
            r = self.buy(c)
        self.assertEqual((r.status_code, r.json()["message"]), (503, refuse.message))

    def test_missing_tables_are_named_in_the_log_and_not_blamed_on_stripe_to_the_person(self):
        uid, c = self.person()
        with mock.patch.object(auth.store, "save_subscription", side_effect=auth.AccountsNotSetUp("no table")), self.assertLogs("uvicorn.error", "ERROR") as logs:
            r = self.buy(c)
        self.assertEqual(r.status_code, 503); self.assertNotIn("provider", r.json()["message"])
        self.assertTrue(any("manage_users.py migrate" in line for line in logs.output), logs.output)

    def test_any_other_failure_is_still_logged_with_its_traceback(self):
        uid, c = self.person()
        with mock.patch.object(auth.store, "save_subscription", side_effect=RuntimeError("boom")), self.assertLogs("uvicorn.error", "ERROR") as logs:
            r = self.buy(c)
        self.assertEqual(r.status_code, 502)
        self.assertTrue(any("RuntimeError" in line for line in logs.output))

    def test_the_server_check_reports_a_working_setup_without_showing_a_secret(self):
        ran = []
        cur = SimpleNamespace(execute=lambda sql: ran.append(sql), fetchall=lambda: [])
        db = SimpleNamespace(_run=lambda work: work(SimpleNamespace(cursor=lambda: cur)))
        with mock.patch.object(auth, "store", db):
            text = "\n".join(billing.check_server())
        self.assertIn("Webhook secret: set", text); self.assertIn(SITE, text); self.assertIn("payment tables ready", text)
        self.assertEqual(ran, ["SELECT 1 FROM subscriptions LIMIT 1", "SELECT 1 FROM stripe_events LIMIT 1"])        # reads only
        self.assertNotIn(HOOK, text); self.assertNotIn(KEY, text)

    def test_the_server_check_names_each_thing_that_is_missing(self):
        def missing(work):
            raise auth.AccountsNotSetUp("no table")
        bare = {k: v for k, v in os.environ.items() if k not in ("APP_URL", "RENDER_EXTERNAL_URL", "STRIPE_WEBHOOK_SECRET")}
        with mock.patch.dict(os.environ, bare, clear=True), mock.patch.object(auth, "store", SimpleNamespace(_run=missing)):
            text = "\n".join(billing.check_server())
        self.assertIn("Webhook secret: NOT set", text); self.assertIn("NOT known", text); self.assertIn("manage_users.py migrate", text)

    def test_the_server_check_says_when_the_database_cannot_be_reached(self):
        def down(work):
            raise RuntimeError("Can't connect to MySQL server")
        with mock.patch.object(auth, "store", SimpleNamespace(_run=down)):
            text = "\n".join(billing.check_server())
        self.assertIn("can't be reached", text); self.assertIn("Can't connect", text)


@unittest.skipIf(stripe is None, "the stripe package is not installed here")
class WhenStripeRefusesTheRequest(BillingCase):
    """On the live site every purchase said 'We couldn't reach our payment provider', whatever had really gone wrong. A key Stripe refused looked
    exactly like a network failure. Now each kind of failure is told to the person in true, general words, and to the owner in the log with the fix."""

    def buy(self, client, plan=3):
        return client.post("/api/billing/checkout", json={"plan": plan}, headers=FETCH)

    def fails_with(self, error):
        uid, c = self.person()
        with mock.patch.object(self.fake.checkout.Session, "create", side_effect=error), self.assertLogs("uvicorn.error", "ERROR") as logs:
            r = self.buy(c)
        return r, "\n".join(logs.output)

    def test_a_key_stripe_refuses_is_not_blamed_on_the_network(self):
        r, log = self.fails_with(stripe.AuthenticationError("Invalid API Key provided: sk_test_********************0000", http_status=401))
        self.assertEqual(r.status_code, 503)
        self.assertIn("ask an administrator", r.json()["message"]); self.assertNotIn("reach", r.json()["message"]); self.assertNotIn("provider", r.json()["message"])
        self.assertIn("REJECTED", log); self.assertIn("STRIPE_SECRET_KEY", log); self.assertIn("Environment tab", log)
        self.assertIn("Invalid API Key provided", log)                                  # what Stripe itself said, so the owner can see it

    def test_the_log_says_what_is_wrong_with_the_key_without_showing_it(self):
        refused = stripe.AuthenticationError("Invalid API Key provided: pk_test_********************aaaa", http_status=401)
        for key, words in (("pk_test_" + "a" * 24, "PUBLISHABLE"), ("whsec_" + "a" * 24, "webhook signing secret"), ("sk_test_aaaa" + " " + "bbbb", "space or a quote"),
                           ("gibberish", "doesn't start with sk_test_")):
            with self.subTest(key=key[:8]), mock.patch.dict(os.environ, {"STRIPE_SECRET_KEY": key}):
                r, log = self.fails_with(refused)
                self.assertIn(words, log); self.assertEqual(r.status_code, 503)
                self.assertNotIn(key, r.text); self.assertNotIn(key, log.replace("Invalid API Key provided: pk_test_********************aaaa", ""))

    def test_a_key_that_looks_right_is_told_it_may_still_be_wrong(self):
        r, log = self.fails_with(stripe.AuthenticationError("Invalid API Key provided: sk_test_********************0000", http_status=401))
        self.assertIn("looks like a test key", log); self.assertIn("another Stripe account", log)

    def test_a_restricted_key_without_the_right_is_named(self):
        r, log = self.fails_with(stripe.PermissionError("The provided key does not have the required permissions", http_status=403))
        self.assertEqual(r.status_code, 503); self.assertNotIn("reach", r.json()["message"])
        self.assertIn("restricted key", log); self.assertIn("Checkout Sessions", log)

    def test_when_stripe_really_cannot_be_reached_that_is_what_the_person_is_told(self):
        r, log = self.fails_with(stripe.APIConnectionError("Unexpected error communicating with Stripe."))
        self.assertEqual(r.status_code, 502); self.assertIn("couldn't reach our payment provider", r.json()["message"])
        self.assertIn("could not connect to Stripe", log)

    def test_too_many_requests_to_stripe_ask_for_a_wait(self):
        r, log = self.fails_with(stripe.RateLimitError("Too many requests", http_status=429))
        self.assertEqual(r.status_code, 429); self.assertIn("minute", r.json()["message"])

    def test_a_request_stripe_finds_invalid_shows_its_reason_in_the_log_only(self):
        r, log = self.fails_with(stripe.InvalidRequestError("This price has been archived", "price"))
        self.assertEqual(r.status_code, 502); self.assertNotIn("archived", r.text); self.assertNotIn("reach", r.json()["message"])
        self.assertIn("This price has been archived", log); self.assertIn("InvalidRequestError", log)

    def test_a_server_without_the_stripe_library_says_so_in_the_log(self):
        r, log = self.fails_with(ModuleNotFoundError("No module named 'stripe'", name="stripe"))
        self.assertEqual(r.status_code, 503); self.assertNotIn("reach", r.json()["message"])
        self.assertIn("pip install -r requirements.txt", log)

    def test_a_database_that_fails_is_not_blamed_on_the_payment_provider(self):
        import mysql.connector
        uid, c = self.person()
        with mock.patch.object(auth.store, "save_subscription", side_effect=mysql.connector.errors.DatabaseError("Can't connect to MySQL server")), \
                self.assertLogs("uvicorn.error", "ERROR") as logs:
            r = self.buy(c)
        self.assertEqual(r.status_code, 503); self.assertNotIn("provider", r.json()["message"])
        self.assertTrue(any("database" in line and "DatabaseError" in line for line in logs.output), logs.output)

    def test_something_unexpected_is_not_called_a_connection_problem(self):
        r, log = self.fails_with(RuntimeError("boom"))
        self.assertEqual(r.status_code, 502); self.assertNotIn("reach", r.json()["message"]); self.assertNotIn("boom", r.text)
        self.assertIn("Traceback", log); self.assertIn("RuntimeError", log)

    def test_the_portal_buttons_get_the_same_honest_answers(self):
        uid, c = self.person()
        self.subscribe(uid, level=3)
        with mock.patch.object(self.fake.billing_portal.Session, "create", side_effect=stripe.AuthenticationError("Invalid API Key provided", http_status=401)), \
                self.assertLogs("uvicorn.error", "ERROR") as logs:
            r = c.post("/api/billing/portal", json={}, headers=FETCH)
        self.assertEqual(r.status_code, 503); self.assertNotIn("reach", r.json()["message"]); self.assertIn("REJECTED", "\n".join(logs.output))

    def test_quote_marks_and_spaces_pasted_around_the_keys_are_ignored(self):
        with mock.patch.dict(os.environ, {"STRIPE_SECRET_KEY": f'"{KEY}"', "STRIPE_WEBHOOK_SECRET": f" '{HOOK}' "}):
            self.assertEqual(billing.secret_key(), KEY); self.assertEqual(billing.webhook_secret(), HOOK); self.assertEqual(billing.mode(), "test")
            self.assertEqual(billing.key_problem(), "")
        with mock.patch.dict(os.environ, {"STRIPE_SECRET_KEY": '"' + KEY}):                      # one stray mark is not a pair: still wrong, and said so
            self.assertIn("quote mark", billing.key_problem())

    def test_an_empty_key_means_payments_are_simply_off(self):
        with mock.patch.dict(os.environ, {"STRIPE_SECRET_KEY": ""}):
            self.assertFalse(billing.enabled()); self.assertIn("empty", billing.key_problem())


class TheSubscriptionRowsInTheDatabase(unittest.TestCase):
    """The live database runs in MySQL's strict mode, which refuses an insert that leaves out a NOT NULL column with no default ("Field
    'stripe_customer_id' doesn't have a default value"), even when the row exists and only an update would have happened. The store saved
    every partial change that way, so on the live site the first purchase attempt worked and every attempt after it failed, and the step that
    switches a paid plan on (which also saves a partial change) would have failed too. The in-memory fake the other tests use can't show
    that, so these tests look at the SQL the real store sends."""

    def store(self, conn):
        @contextmanager
        def borrow():
            yield conn
        patcher = mock.patch("dbpool.borrow", borrow)
        patcher.start(); self.addCleanup(patcher.stop)
        store = auth.MySQLStore()
        store._schema_ok = True                          # skip the one-time schema step, so only this test's queries are seen
        return store

    @staticmethod
    def answers(changed=1, exists=True):
        def respond(sql, params):
            if sql.startswith("UPDATE"):
                return changed
            return [{"one": 1}] if exists and sql.startswith("SELECT 1 FROM subscriptions") else []
        return respond

    # what billing.py really saves, as partial changes (no customer id)
    PARTIAL = ({"base_tier": 2},
               {"stripe_subscription_id": "sub_1", "status": "active", "tier": 3, "base_tier": 1, "granted": 1, "current_period_end": 1_900_000_000, "cancel_at_period_end": 0},
               {"status": "canceled", "granted": 0, "tier": None, "cancel_at_period_end": 0, "current_period_end": None, "stripe_subscription_id": None})

    def test_a_partial_change_is_an_update_and_never_an_insert(self):
        for fields in self.PARTIAL:
            with self.subTest(fields=sorted(fields)):
                conn = FakeConn(self.answers())
                self.store(conn).save_subscription(7, fields, 1000)
                self.assertEqual(conn.statements("INSERT"), [])
                (sql, params), = conn.statements("UPDATE subscriptions")
                self.assertTrue(sql.endswith("WHERE user_id = %s")); self.assertEqual(params[-2:], (1000, 7)); self.assertEqual(len(params), len(fields) + 2)
                self.assertNotIn("stripe_customer_id", sql); self.assertEqual(conn.commits, 1)

    def test_the_first_purchase_attempt_changes_only_the_plan_to_go_back_to(self):
        conn = FakeConn(self.answers())
        self.store(conn).save_subscription(7, {"base_tier": 2}, 1000)
        self.assertEqual(conn.statements("UPDATE subscriptions"), [("UPDATE subscriptions SET base_tier = %s, updated_at = %s WHERE user_id = %s", (2, 1000, 7))])

    def test_a_whole_row_with_the_customer_is_added_or_updated_in_one_statement(self):
        conn = FakeConn(self.answers())
        self.store(conn).save_subscription(7, {"stripe_customer_id": "cus_1", "granted": 0, "base_tier": 1}, 1000)
        (sql, params), = conn.statements("INSERT INTO subscriptions")
        self.assertIn("stripe_customer_id", sql); self.assertIn("ON DUPLICATE KEY UPDATE", sql); self.assertIn("cus_1", params)
        self.assertEqual(conn.statements("UPDATE subscriptions"), []); self.assertEqual(conn.commits, 1)

    def test_no_insert_into_subscriptions_ever_leaves_out_the_customer(self):
        for fields in self.PARTIAL + ({"stripe_customer_id": "cus_1", "granted": 0}, {"stripe_customer_id": "cus_2", "stripe_subscription_id": None, "status": "none"}):
            conn = FakeConn(self.answers())
            self.store(conn).save_subscription(7, fields, 1000)
            for sql, _ in conn.statements("INSERT INTO subscriptions"):
                self.assertIn("stripe_customer_id", sql, fields)

    def test_values_that_were_already_there_are_not_an_error(self):
        conn = FakeConn(self.answers(changed=0, exists=True))                     # MySQL counts only rows whose values changed
        self.store(conn).save_subscription(7, {"base_tier": 2}, 1000)
        self.assertEqual(conn.commits, 1)

    def test_a_change_to_an_account_with_no_payment_record_is_refused_not_invented(self):
        conn = FakeConn(self.answers(changed=0, exists=False))
        with self.assertRaises(auth.AuthError):
            self.store(conn).save_subscription(7, {"status": "active"}, 1000)
        self.assertEqual(conn.statements("INSERT"), []); self.assertEqual(conn.commits, 0)


class DeletingAnAccount(BillingCase):
    def setUp(self):
        super().setUp()
        self.uid, self.c = self.person()
        auth.store.users[self.uid]["password_hash"] = PW_HASH

    def delete(self, password=PW):
        return self.c.post("/api/profile/delete", json={"password": password}, headers=FETCH)

    def test_deleting_an_account_stops_its_subscription_first(self):
        self.subscribe(self.uid, 3)
        r = self.delete()
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.fake.asked("Subscription.cancel"), [{"id": "sub_1"}])
        self.assertEqual(auth.store.users[self.uid]["status"], "deleted")
        self.assertEqual((auth.store.get_subscription(self.uid)["granted"], self.tier_of(self.uid)), (False, 1))

    def test_if_the_subscription_cant_be_stopped_the_account_is_not_deleted(self):
        self.subscribe(self.uid, 3)
        self.fake.cancel_fails = RuntimeError("Stripe is down")
        with self.assertLogs("billing", level="ERROR"):
            r = self.delete()
        self.assertEqual(r.status_code, 503); self.assertIn("your account was not deleted", r.json()["message"])
        self.assertEqual(auth.store.users[self.uid]["status"], "approved")

    def test_a_subscription_stripe_has_already_ended_is_not_a_problem(self):
        self.subscribe(self.uid, 3)
        gone = RuntimeError("no such subscription"); gone.code = "resource_missing"
        self.fake.cancel_fails = gone
        self.assertEqual(self.delete().status_code, 200)

    def test_a_wrong_password_stops_nothing(self):
        self.subscribe(self.uid, 3)
        self.assertEqual(self.delete("not the password").status_code, 403)
        self.assertEqual(self.fake.asked("Subscription.cancel"), [])

    def test_people_who_dont_pay_are_deleted_as_before_even_without_stripe_set_up(self):
        with mock.patch.dict(os.environ, {"STRIPE_SECRET_KEY": ""}):
            self.assertEqual(self.delete().status_code, 200)

    def test_paying_but_with_stripe_switched_off_refuses_rather_than_leave_a_charge_running(self):
        self.subscribe(self.uid, 3)
        with mock.patch.dict(os.environ, {"STRIPE_SECRET_KEY": ""}):
            self.assertEqual(self.delete().status_code, 503)
        self.assertEqual(auth.store.users[self.uid]["status"], "approved")

    def test_a_restored_account_starts_again_on_its_old_plan_and_can_subscribe_afresh(self):
        self.subscribe(self.uid, 3); self.delete()
        auth.restore_account(self.uid)
        self.assertEqual(self.tier_of(self.uid), 1)


class WhatThePageIsTold(BillingCase):
    def info(self, client):
        r = client.get("/api/profile")
        self.assertEqual(r.status_code, 200)
        return r.json()["billing"]

    def test_with_no_key_the_page_keeps_the_email_way(self):
        with mock.patch.dict(os.environ, {"STRIPE_SECRET_KEY": ""}):
            uid, c = self.person()
            self.assertEqual(self.info(c), {"enabled": False})

    def test_with_a_key_and_no_subscription_it_offers_to_pay(self):
        uid, c = self.person()
        self.assertEqual(self.info(c), {"enabled": True, "can_manage": False, "subscription": None})

    def test_a_subscriber_sees_the_plan_the_renewal_date_and_whether_it_ends(self):
        uid, c = self.person(); self.subscribe(uid, 4, cancel=True)
        info = self.info(c)
        self.assertEqual(info["can_manage"], True)
        self.assertEqual(info["subscription"], {"status": "active", "granted": True, "plan": NAMES[4], "renews_at": 1_900_000_000, "cancel_at_period_end": True, "past_due": False})

    def test_a_payment_that_failed_is_flagged(self):
        uid, c = self.person(); self.subscribe(uid, 4, "past_due")
        self.assertTrue(self.info(c)["subscription"]["past_due"])

    def test_someone_who_stopped_paying_can_still_reach_their_invoices(self):
        uid, c = self.person(); self.subscribe(uid, 4)
        self.fake.subs[0]["status"] = "canceled"; billing.sync_customer("cus_1")
        info = self.info(c)
        self.assertEqual((info["can_manage"], info["subscription"]["granted"], info["subscription"]["status"]), (True, False, "canceled"))

    def test_administrators_and_plan_previews_are_not_offered_a_purchase(self):
        self.assertEqual(self.info(signed_in_client(80, is_admin=True)), {"enabled": False})

    def test_a_problem_reading_the_subscription_never_stops_the_profile_loading(self):
        uid, c = self.person()
        with mock.patch.object(auth.store, "get_subscription", side_effect=RuntimeError("table missing")), self.assertLogs("uvicorn.error", level="ERROR"):
            self.assertEqual(self.info(c), {"enabled": True, "can_manage": False, "subscription": None})

    def test_the_key_and_the_webhook_secret_never_reach_the_page(self):
        uid, c = self.person(); self.subscribe(uid, 3)
        for text in (c.get("/api/profile").text, c.get("/settings").text):
            self.assertNotIn(KEY, text); self.assertNotIn(HOOK, text)


class TheAdministratorsList(BillingCase):
    def test_the_list_says_who_pays_and_still_loads_if_that_cant_be_read(self):
        uid, _ = self.person(); self.subscribe(uid, 3)
        other, _ = self.person("free@example.com")
        users = {u["id"]: u for u in auth.list_users()["users"]}
        self.assertEqual(users[uid]["subscription"], {"status": "active", "granted": True, "cancel_at_period_end": False})
        self.assertIsNone(users[other]["subscription"])
        with mock.patch.object(auth.store, "subscription_states", side_effect=RuntimeError("no table")):
            self.assertEqual(len(auth.list_users()["users"]), 2)

    def test_the_new_things_that_happen_have_words_in_the_activity_list(self):
        for kind in ("subscription_started", "subscription_changed", "subscription_ended", "payment_failed"):
            self.assertIn(kind, auth.EVENT_KINDS)
            self.assertNotEqual(auth.EVENT_KINDS[kind], kind)


class TellingTheOwnerAboutAPurchase(BillingCase):
    """When Stripe confirms that someone bought a plan, the purchase inbox (PURCHASE_EMAIL, else SUPPORT_EMAIL) gets an email saying who bought what.
    Once per purchase, nothing for a payment that hasn't gone through, and never a reason for the plan or the webhook to fail."""
    def setUp(self):
        super().setUp()
        self.uid, _ = self.person("buyer@example.com")

    def paid_by_webhook(self, kind="customer.subscription.created", eid="evt_1", level=3):
        auth.store.save_subscription(self.uid, {"stripe_customer_id": "cus_1", "granted": 0, "base_tier": 1}, 0) if not auth.store.get_subscription(self.uid) else None
        self.fake.subs[:] = [subscription(level)]
        return self.post_event(event(kind, subscription(level), eid))

    def test_a_first_purchase_emails_the_inbox_who_bought_which_plan(self):
        self.subscribe(self.uid, 3)
        self.assertEqual(len(self.mails), 1)
        mail = self.mails[0]
        self.assertEqual(mail["to"], OWNER)
        self.assertEqual(mail["subject"], "[TEST] Plan purchased: buyer@example.com bought the Pro plan")
        for wanted in ("buyer@example.com", f"account #{self.uid}", "Plan: Pro, $19.99 per month", "Stripe customer: cus_1", "When: ", " UTC",
                       "https://dashboard.stripe.com/test/customers/cus_1"):
            self.assertIn(wanted, mail["text"])
        self.assertIn("buyer@example.com", mail["html"]); self.assertIn("Pro", mail["html"])

    def test_every_paid_plan_is_named_with_its_own_price(self):
        for level in range(2, 7):
            uid, _ = self.person(f"plan{level}@example.com")
            before = len(self.mails)
            self.subscribe(uid, level, customer=f"cus_{level}")
            mail = self.mails[before]
            self.assertIn(f"bought the {NAMES[level]} plan", mail["subject"])
            self.assertIn(f"Plan: {NAMES[level]}, ${REAL[level].price:,.2f} per month", mail["text"])
            self.assertEqual(len(self.mails), before + 1)

    def test_it_goes_to_the_inbox_only_never_to_the_buyer(self):
        self.subscribe(self.uid, 3)
        self.assertEqual({m["to"] for m in self.mails}, {OWNER})
        self.assertNotIn("buyer@example.com", [m["to"] for m in self.mails])

    def test_stripe_repeating_itself_or_sending_several_messages_about_one_purchase_gives_one_email(self):
        self.assertEqual(self.paid_by_webhook("customer.subscription.created", "evt_1").status_code, 200)
        self.assertEqual(self.paid_by_webhook("checkout.session.completed", "evt_2").status_code, 200)
        self.assertEqual(self.paid_by_webhook("invoice.paid", "evt_3").status_code, 200)
        self.assertEqual(self.paid_by_webhook("customer.subscription.created", "evt_1").json()["message"], "already handled")
        self.assertEqual(self.tier_of(self.uid), 3)
        self.assertEqual(len(self.mails), 1)

    def test_nothing_is_sent_for_a_payment_that_has_not_gone_through(self):
        for status in ("incomplete", "incomplete_expired", "unpaid", "canceled", "paused"):
            auth.store.subscriptions.clear(); self.subscribe(self.uid, 3, status)
        self.assertEqual((self.mails, self.tier_of(self.uid)), ([], 1))

    def test_a_renewal_a_failed_payment_and_a_cancellation_send_nothing(self):
        self.subscribe(self.uid, 3); self.mails.clear()
        self.assertEqual(self.paid_by_webhook("invoice.paid", "evt_r").status_code, 200)
        self.fake.subs[0]["status"] = "past_due"; billing.sync_customer("cus_1")
        self.assertEqual(self.post_event(event("invoice.payment_failed", {"customer": "cus_1"}, "evt_f")).status_code, 200)
        self.fake.subs[0].update(status="active", cancel_at_period_end=True); billing.sync_customer("cus_1")
        self.fake.subs[0]["status"] = "canceled"; billing.sync_customer("cus_1")
        self.assertEqual((self.mails, self.tier_of(self.uid)), ([], 1))

    def test_moving_to_another_plan_emails_again_saying_from_which_to_which(self):
        self.subscribe(self.uid, 3); self.mails.clear()
        self.subscribe(self.uid, 5)
        self.assertEqual(len(self.mails), 1)
        self.assertEqual(self.mails[0]["subject"], "[TEST] Plan changed: buyer@example.com moved from Pro to Deluxe")
        self.assertIn("Previous plan: Pro", self.mails[0]["text"]); self.assertIn("Plan: Deluxe, $39.99 per month", self.mails[0]["text"])

    def test_buying_again_after_a_plan_ended_is_a_new_purchase_and_emails_again(self):
        self.subscribe(self.uid, 3)
        self.fake.subs[0]["status"] = "canceled"; billing.sync_customer("cus_1")
        self.assertEqual(len(self.mails), 1)
        self.fake.subs[:] = [subscription(4, sid="sub_2", created=1_850_000_000)]; billing.sync_customer("cus_1")
        self.assertEqual([m["subject"] for m in self.mails][1:], ["[TEST] Plan purchased: buyer@example.com bought the Pro Plus plan"])

    def test_a_trial_is_mentioned(self):
        self.subscribe(self.uid, 3, "trialing")
        self.assertIn("Subscription status: trialing", self.mails[0]["text"])
        auth.store.subscriptions.clear(); self.mails.clear(); self.subscribe(self.uid, 3, "active")
        self.assertNotIn("Subscription status", self.mails[0]["text"])

    def test_it_uses_the_support_inbox_when_there_is_no_separate_purchase_address(self):
        with mock.patch.dict(os.environ, {"PURCHASE_EMAIL": "", "SUPPORT_EMAIL": "help@example.com"}):
            self.subscribe(self.uid, 3)
        self.assertEqual([m["to"] for m in self.mails], ["help@example.com"])

    def test_with_no_address_at_all_nothing_is_sent_the_plan_still_goes_on_and_the_log_says_why(self):
        with mock.patch.dict(os.environ, {"PURCHASE_EMAIL": "", "SUPPORT_EMAIL": ""}), self.assertLogs("mailer", "WARNING") as logs:
            self.assertEqual(self.subscribe(self.uid, 3), f"now on {NAMES[3]}")
        self.assertEqual((self.mails, self.tier_of(self.uid)), ([], 3))
        self.assertTrue(any("PURCHASE_EMAIL" in line for line in logs.output))

    def test_a_failing_email_never_undoes_the_plan_or_makes_stripe_send_the_message_again(self):
        with mock.patch.object(mailer, "send", side_effect=RuntimeError("mail is down")), self.assertLogs("billing", "ERROR") as logs:
            r = self.paid_by_webhook()
        self.assertEqual((r.status_code, r.json()["message"]), (200, "ok"))
        self.assertEqual(self.tier_of(self.uid), 3)
        self.assertIn(("subscription_started", self.uid, self.uid, NAMES[3]), auth.store.events)
        self.assertTrue(any("mail is down" in line for line in logs.output))
        self.assertEqual(self.paid_by_webhook("invoice.paid", "evt_2").status_code, 200)           # the retry finds the plan already on: nothing to redo

    def test_a_sandbox_payment_is_marked_as_one_and_a_real_one_is_not(self):
        self.subscribe(self.uid, 3)
        test = self.mails[0]
        self.assertTrue(test["subject"].startswith("[TEST] ")); self.assertIn("No real money was charged", test["text"])
        uid, _ = self.person("real@example.com")
        with mock.patch.dict(os.environ, {"STRIPE_SECRET_KEY": "sk_live_" + "0" * 24}):
            self.subscribe(uid, 4, customer="cus_2")
        live = self.mails[1]
        self.assertEqual(live["subject"], "Plan purchased: real@example.com bought the Pro Plus plan")
        self.assertNotIn("TEST", live["text"]); self.assertNotIn("No real money", live["text"])
        self.assertIn("https://dashboard.stripe.com/customers/cus_2", live["text"]); self.assertNotIn("/test/", live["text"])

    def test_nothing_a_person_typed_can_break_the_subject_or_the_page(self):
        mailer.plan_purchased("a<b>x</b>@example.com\nBcc: evil@example.com", "7\n8", "Pro\r\nX", 19.99, customer='cus_1"><script>alert(1)</script>')
        mail = self.mails[0]
        self.assertNotIn("\n", mail["subject"]); self.assertNotIn("\r", mail["subject"])
        self.assertNotIn("<b>", mail["html"]); self.assertNotIn("<script", mail["html"]); self.assertIn("&lt;b&gt;", mail["html"])
        self.assertNotIn("dashboard.stripe.com", mail["html"] + mail["text"])                      # something that isn't a Stripe customer id is never linked

    def test_an_account_the_site_cannot_name_is_still_reported_by_its_number(self):
        auth.store.users[self.uid]["email"] = ""
        self.subscribe(self.uid, 3)
        self.assertIn(f"account #{self.uid} bought the Pro plan", self.mails[0]["subject"])

    def test_the_server_check_says_where_purchase_notices_go_and_whether_email_can_be_sent(self):
        db = SimpleNamespace(_run=lambda work: work(SimpleNamespace(cursor=lambda: SimpleNamespace(execute=lambda sql: None, fetchall=lambda: []))))
        with mock.patch.object(auth, "store", db):
            text = "\n".join(billing.check_server())
            self.assertIn(f"Purchase notices go to: {OWNER}", text); self.assertIn("Email sending: NOT set up", text)
            with mock.patch.dict(os.environ, {"PURCHASE_EMAIL": "", "SUPPORT_EMAIL": "", "MAIL_WEBHOOK_URL": "https://script.example/exec", "MAIL_WEBHOOK_SECRET": "s3cret-value"}):
                text = "\n".join(billing.check_server())
            self.assertIn("Purchase notices go to: NOT set", text); self.assertIn("Email sending: set up", text)
            self.assertNotIn("s3cret-value", text)


class TheRulesAroundIt(unittest.TestCase):
    def test_buying_and_managing_are_open_to_every_signed_in_account_whatever_its_plan(self):
        for path in ("/api/billing/checkout", "/api/billing/portal"):
            self.assertEqual(tiers.feature_for("POST", path), tiers.NO_FEATURE)

    def test_the_subscription_row_goes_with_the_account_when_it_is_removed_for_good(self):
        import account_data
        self.assertIn("subscriptions", account_data.OTHER_PERSONAL_TABLES)

    def test_both_new_tables_are_created_by_the_migration(self):
        self.assertIn("CREATE TABLE IF NOT EXISTS subscriptions", auth.EXTRA_TABLES["subscriptions"])
        self.assertIn("CREATE TABLE IF NOT EXISTS stripe_events", auth.EXTRA_TABLES["stripe_events"])
        self.assertRegex(auth.EXTRA_TABLES["subscriptions"], r"UNIQUE KEY uq_subscriptions_customer \(stripe_customer_id\)")

    def test_the_key_is_only_ever_read_from_the_environment(self):
        src = open(f"{_path.ROOT}/billing.py", encoding="utf-8").read()
        self.assertNotRegex(src, r"sk_(live|test)_[A-Za-z0-9]{10,}")
        self.assertEqual(re.findall(r'_setting\("(STRIPE_[A-Z_]+)"', src), ["STRIPE_SECRET_KEY", "STRIPE_WEBHOOK_SECRET"])    # the only two, read by one helper
        self.assertNotRegex(src, r'getenv\("STRIPE_')

    def test_the_site_without_a_key_loads_nothing_from_stripe(self):
        with mock.patch.dict(os.environ, {"STRIPE_SECRET_KEY": ""}):
            self.assertFalse(billing.enabled()); self.assertEqual(billing.mode(), "unknown")
            with self.assertRaises(billing.BillingError):
                billing._sdk()

    def test_test_and_live_keys_are_told_apart(self):
        for key, expected in (("sk_test_abc", "test"), ("rk_test_abc", "test"), ("sk_live_abc", "live"), ("rk_live_abc", "live"), ("nonsense", "unknown")):
            with mock.patch.dict(os.environ, {"STRIPE_SECRET_KEY": key}):
                self.assertEqual(billing.mode(), expected, key)


if __name__ == "__main__":
    unittest.main()
