"""Invite friends and points (referrals.py, rewards.py): every member's own /join link, a sign-up through it, 10% of a referred
person's FIRST plan purchase as points to both people (1 point = $1 off a plan), one balance with one "use by" date (3 months
from a person's first points, at least 1 month for later ones), using points on a plan, the rule an admin can change, and what
Settings and the Admin Center show. No database: accounts live in the in-memory store, referrals in referrals.MemoryStore,
points in rewards.SQLiteStore (the same SQL the server runs on MySQL)."""
import unittest
from datetime import datetime, timezone
from unittest import mock

from fastapi.testclient import TestClient

import _path  # noqa: F401
from _accounts import AccountsTestCase, SIGNUP_ANSWERS, add_user, signed_in_client
import api
import auth
import billing
import referrals
import rewards

GOOD = "correct-horse-9"
FETCH = {"X-Requested-With": "fetch"}


def day(text):
    return int(datetime.strptime(text, "%Y-%m-%d").replace(hour=12, tzinfo=timezone.utc).timestamp())


def bill(n, paid=999, reason="subscription_create"):
    """A paid Stripe bill: the first bill of a new plan (subscription_create) or a monthly one (subscription_cycle)."""
    return {"id": f"in_{n}", "amount_paid": paid, "billing_reason": reason}


class Base(AccountsTestCase, unittest.TestCase):
    def setUp(self):
        super().setUp()
        mock.patch.object(referrals, "store", referrals.MemoryStore()).start()
        mock.patch.object(rewards, "store", rewards.SQLiteStore()).start()
        self.aarya = add_user("aarya@example.com")
        auth.store.set_name(self.aarya, "Aarya Patil")
        self.code = referrals.code_for(self.aarya)

    def friend(self, email="sneha@example.com", name="Sneha Kapoor", status="approved"):
        uid = add_user(email, status)
        auth.store.set_name(uid, name)
        self.assertTrue(referrals.joined({"id": uid, "email": email}, self.code))
        return uid

    def buy(self, uid, paid=999, when="2026-12-03", plan="Basic", n=None, reason="subscription_create"):
        return referrals.bill_paid(uid, bill(n or f"{uid}_{when}_{paid}", paid, reason), plan, now=day(when))

    def balance(self, uid, when="2026-12-17"):
        acc, history = rewards.account(uid, day(when))
        return rewards.show(acc["balance"]), acc, history


class Links(Base):
    def test_every_member_gets_one_lasting_code_that_is_easy_to_read(self):
        self.assertEqual(len(self.code), 6)
        self.assertTrue(set(self.code) <= set(referrals.CODE_LETTERS))
        self.assertFalse(set("0O1IL") & set(referrals.CODE_LETTERS))
        self.assertEqual(referrals.code_for(self.aarya), self.code)                    # asked again: the same code
        other = add_user("b@example.com")
        self.assertNotEqual(referrals.code_for(other), self.code)

    def test_codes_are_read_forgivingly_but_never_trusted(self):
        self.assertEqual(referrals.clean_code(" " + self.code.lower() + " "), self.code)
        for bad in ("", None, "ABC", "ABCDEFGH", "ABC0EF", "<script>"):
            self.assertEqual(referrals.clean_code(bad), "")
        self.assertIsNone(referrals.inviter("ZZZZZZ"))                                 # nobody's code

    def test_only_an_open_account_can_invite(self):
        self.assertEqual(referrals.inviter(self.code)["first_name"], "Aarya")
        for status in ("pending", "blocked", "deleted"):
            auth.store.users[self.aarya]["status"] = status
            self.assertIsNone(referrals.inviter(self.code), status)

    def test_the_message_carries_the_link_and_the_points(self):
        mine = referrals.mine(self.aarya, "https://aymetrix.com/")
        self.assertEqual(mine["link"], f"https://aymetrix.com/join/{self.code}")
        self.assertIn(mine["link"], mine["message"])
        self.assertIn("10% back as points on your first plan", mine["message"])

    def test_nobody_counts_twice_or_invites_themselves(self):
        sneha = self.friend()
        self.assertFalse(referrals.joined({"id": sneha, "email": "sneha@example.com"}, self.code))             # same account
        again = add_user("other@example.com")
        self.assertFalse(referrals.joined({"id": again, "email": "SNEHA@example.com"}, self.code))             # same address, new account
        self.assertFalse(referrals.joined({"id": self.aarya, "email": "aarya@example.com"}, self.code))        # own link
        self.assertFalse(referrals.joined({"id": again, "email": "x@example.com"}, "ZZZZZZ"))                  # no such code


class Points(Base):
    def test_the_sheet_example_ten_percent_to_both_on_the_first_purchase(self):
        rahul, sneha = self.friend("rahul@example.com", "Rahul Mehta"), self.friend()
        p = self.buy(rahul, 999, "2026-12-03")
        self.assertEqual((p["friend_points"], p["inviter_points"], p["plan_name"]), (100, 100, "Basic"))   # 10% of $9.99 = 1.00 point
        self.buy(sneha, 4999, "2026-12-09", "Premier")
        self.assertEqual(self.balance(self.aarya)[0], "6.00")
        self.assertEqual((self.balance(rahul)[0], self.balance(sneha)[0]), ("1.00", "5.00"))

    def test_only_the_first_purchase_gives_points(self):
        sneha = self.friend()
        self.buy(sneha, 999, "2026-12-03")
        self.assertIsNone(self.buy(sneha, 999, "2027-01-03", reason="subscription_cycle"))     # the next monthly bill
        self.assertIsNone(self.buy(sneha, 4999, "2027-02-03", "Premier"))                       # even a new, bigger plan later
        self.assertEqual(self.balance(self.aarya)[0], "1.00")

    def test_the_same_bill_told_twice_counts_once_and_free_bills_count_never(self):
        sneha = self.friend()
        self.assertIsNone(self.buy(sneha, 0, n="zero"))                                 # nothing paid: still not their first purchase
        self.buy(sneha, 999, n="same")
        self.assertIsNone(self.buy(sneha, 999, n="same"))
        self.assertEqual(self.balance(sneha)[0], "1.00")

    def test_people_who_signed_up_themselves_get_nothing(self):
        loner = add_user("loner@example.com")
        self.assertIsNone(self.buy(loner, 4999))
        self.assertEqual(self.balance(loner)[0], "0.00")

    def test_one_use_by_date_three_months_from_the_first_points_later_ones_add_at_least_a_month(self):
        rahul, sneha, tom = self.friend("rahul@example.com", "Rahul Mehta"), self.friend(), self.friend("tom@example.com", "Tom Brown")
        self.buy(rahul, 999, "2026-12-03")
        self.buy(sneha, 4999, "2026-12-09", "Premier")
        self.buy(tom, 1999, "2026-12-14", "Pro")
        mine = referrals.mine(self.aarya, "https://x", now=day("2026-12-17"))
        self.assertEqual((mine["points"], mine["use_by"]), ("8.00", "3 Mar 2027"))     # one balance, one date
        late = self.friend("late@example.com", "Late Comer")
        self.buy(late, 999, "2027-02-20")                                               # 11 days before 3 Mar: at least 1 month
        self.assertEqual(referrals.mine(self.aarya, "https://x", now=day("2027-02-21"))["use_by"], "20 Mar 2027")

    def test_points_not_used_by_their_date_expire(self):
        sneha = self.friend()
        self.buy(sneha, 4999, "2026-12-09", "Premier")
        shown, acc, history = self.balance(sneha, "2027-03-10")                        # her first points: 9 Mar 2027
        self.assertEqual((shown, rewards.show(acc["expired"])), ("0.00", "5.00"))
        self.assertEqual((history[0]["kind"], history[0]["points"], history[0]["after_points"]), ("expired", -500, 0))

    def test_an_inviter_whose_account_is_closed_gets_nothing(self):
        sneha = self.friend()
        auth.store.users[self.aarya]["status"] = "deleted"
        p = self.buy(sneha, 4999)
        self.assertEqual((p["friend_given"], p["inviter_given"]), (1, 0))
        self.assertEqual(self.balance(self.aarya)[0], "0.00")


class UsingPoints(Base):
    def test_points_come_off_the_price_as_many_as_wanted(self):
        self.assertEqual(rewards.quote(800, 4999, "all"), {"points": 800, "off_cents": 800, "pay_cents": 4199})
        self.assertEqual(rewards.quote(800, 4999, "2.5"), {"points": 250, "off_cents": 250, "pay_cents": 4749})
        self.assertEqual(rewards.quote(800, 499, "all")["pay_cents"], 0)                # never below $0
        with self.assertRaises(rewards.RewardError):
            rewards.quote(800, 4999, "9")                                               # more than they have
        with self.assertRaises(rewards.RewardError):
            rewards.quote(800, 4999, "lots")

    def test_redeeming_takes_them_off_once_and_a_cancelled_payment_gives_them_back(self):
        sneha = self.friend()
        self.buy(sneha, 4999, "2026-12-09", "Premier")
        r = rewards.redeem(sneha, 500, "Premier", 4999, "pts_1", now=day("2026-12-20"))
        self.assertEqual((r["points"], r["paid_cents"]), (500, 4499))
        self.assertEqual(rewards.redeem(sneha, 500, "Premier", 4999, "pts_1", now=day("2026-12-20"))["id"], r["id"])   # told twice: once
        with self.assertRaises(rewards.RewardError):
            rewards.redeem(sneha, 100, "Pro", 1999, "pts_2", now=day("2026-12-21"))
        self.assertTrue(rewards.give_back("pts_1", now=day("2026-12-22")))
        self.assertFalse(rewards.give_back("pts_1", now=day("2026-12-22")))
        self.assertEqual(self.balance(sneha, "2026-12-23")[0], "5.00")


class TheRule(Base):
    def test_a_new_rule_applies_from_its_start_date(self):
        rewards.set_rule({"inviter_pct": 5, "friend_pct": 15, "first_months": 2, "later_months": 1}, day("2027-01-01"), self.aarya, now=day("2026-12-20"))
        a, b = self.friend(), self.friend("b@example.com", "Bea")
        self.assertEqual(self.buy(a, 1000, "2026-12-31")["friend_points"], 100)         # still the old rule
        p = self.buy(b, 1000, "2027-01-02")
        self.assertEqual((p["friend_points"], p["inviter_points"]), (150, 50))
        states = [(r["inviter_pct"], r["state"]) for r in rewards.rules(day("2027-01-02"))]
        self.assertEqual(states, [(5, "in use"), (10, "ended")])

    def test_rules_out_of_range_are_refused_in_plain_words(self):
        for bad, words in (({"inviter_pct": 80}, "inviter's share"), ({"friend_pct": -1}, "friend's share"),
                           ({"first_months": 0}, "first points"), ({"later_months": 1.5}, "later points")):
            with self.assertRaises(ValueError) as e:
                rewards.set_rule({"inviter_pct": 10, "friend_pct": 10, "first_months": 3, "later_months": 1, **bad}, 0, self.aarya)
            self.assertIn(words, str(e.exception))


class WhatPagesShow(Base):
    def test_the_inviters_settings(self):
        rahul, sneha = self.friend("rahul@example.com", "Rahul Mehta"), self.friend()
        self.friend("p@example.com", "Priya", status="pending")
        self.friend("tom@example.com", "Tom Brown")
        self.buy(rahul, 999, "2026-12-03")
        self.buy(sneha, 4999, "2026-12-09", "Premier")
        mine = referrals.mine(self.aarya, "https://x", now=day("2026-12-17"))
        rows = {f["name"]: f for f in mine["friends"]}
        self.assertEqual((rows["Sneha K."]["stage"], rows["Sneha K."]["points"]), ("Premier · $49.99 on 9 Dec 2026", "+5.00"))
        self.assertEqual(rows["Priya"]["stage"], "Waiting for approval")
        self.assertEqual(rows["Tom B."]["stage"], "No purchase yet")
        self.assertNotIn("@", str(rows))
        self.assertEqual((mine["joined"], mine["bought"], mine["earned"], mine["points"]), (4, 2, "6.00", "6.00"))
        self.assertEqual([h["what"] for h in mine["history"]], ["Sneha K. bought their first plan (Premier, $49.99)",
                                                                 "Rahul M. bought their first plan (Basic, $9.99)"])
        self.assertEqual(mine["rule"], {"inviter_pct": 10, "friend_pct": 10, "first_months": 3, "later_months": 1, "point_value": 1})
        self.assertIsNone(mine["invited"])

    def test_the_invited_persons_settings_before_and_after_buying(self):
        sneha = self.friend()
        before = referrals.mine(sneha, "https://x", now=day("2026-12-05"))
        self.assertEqual(before["invited"], {"by": "Aarya", "bought": False, "points": None, "plan": None, "paid": None})
        self.buy(sneha, 4999, "2026-12-09", "Premier")
        after = referrals.mine(sneha, "https://x", now=day("2026-12-17"))
        self.assertEqual((after["invited"]["points"], after["points"], after["use_by"]), ("5.00", "5.00", "9 Mar 2027"))
        self.assertEqual(after["history"][0]["what"], "Your first plan (Premier, $49.99)")

    def test_the_admin_page_totals(self):
        rahul, sneha = self.friend("rahul@example.com", "Rahul Mehta"), self.friend()
        self.buy(rahul, 999, "2026-12-03")
        self.buy(sneha, 4999, "2026-12-09", "Premier")
        rewards.redeem(rahul, 100, "Pro", 1999, "pts_r", now=day("2026-12-15"))
        out = referrals.admin_list(now=day("2026-12-17"))
        self.assertEqual(out["totals"], {"joined": 2, "bought": 2, "paid": 59.98, "given": "12.00", "to_inviters": "6.00", "to_friends": "6.00",
                                         "used": "1.00", "expired": "0.00", "open": "11.00"})
        self.assertEqual(out["used"][0]["paid"], 18.99)
        self.assertEqual({a["person"]["email"]: a["balance"] for a in out["accounts"]},
                         {"aarya@example.com": "6.00", "sneha@example.com": "5.00", "rahul@example.com": "0.00"})


class TheSite(Base):
    def test_the_link_opens_the_sign_up_page_with_the_inviter_named(self):
        client = TestClient(api.app)
        r = client.get(f"/join/{self.code.lower()}", follow_redirects=False)
        self.assertEqual((r.status_code, r.headers["location"]), (302, f"/register?ref={self.code}"))
        self.assertEqual(r.cookies.get(api.REF_COOKIE), self.code)
        page = client.get("/register").text                                          # the cookie alone is enough
        self.assertIn("<b>Aarya</b> invited you. Buy your first plan and get <b>10% back as points</b> to use on your next plan.", page)
        self.assertIn(f'name="ref" value="{self.code}"', page)
        self.assertNotIn("invited you", TestClient(api.app).get("/register").text)    # no link, no line
        self.assertNotIn("invited you", TestClient(api.app).get("/register?ref=ZZZZZZ").text)

    def test_signing_up_through_the_link_records_the_referral(self):
        client = TestClient(api.app)
        client.get(f"/join/{self.code}", follow_redirects=False)
        r = client.post("/register", data={"email": "new@example.com", "password": GOOD, "confirm": GOOD, **SIGNUP_ANSWERS})
        self.assertEqual(r.status_code, 200)
        new = auth.store.find_by_email("new@example.com")["id"]
        self.assertEqual(referrals.store.of_friend(new)["referrer_id"], self.aarya)
        self.assertIn(f"{api.REF_COOKIE}=\"\"", r.headers.get("set-cookie", ""))      # the invite is used up: the cookie is cleared

    def test_a_broken_referral_store_never_stops_a_sign_up(self):
        client = TestClient(api.app)
        with mock.patch.object(referrals, "joined", side_effect=RuntimeError("db down")):
            r = client.post("/register", data={"email": "new2@example.com", "password": GOOD, "confirm": GOOD, "ref": self.code, **SIGNUP_ANSWERS})
        self.assertEqual(r.status_code, 200)
        self.assertIsNotNone(auth.store.find_by_email("new2@example.com"))

    def test_every_plan_sees_its_invite_page_and_only_admins_the_rewards(self):
        free = signed_in_client(50, tier=1)
        d = free.get("/api/referrals").json()
        self.assertEqual(d["status"], "success")
        self.assertTrue(d["link"].endswith("/join/" + d["code"]))
        self.assertEqual(free.get("/api/admin/rewards").status_code, 403)
        admin = signed_in_client(60, is_admin=True)
        out = admin.get("/api/admin/rewards").json()
        self.assertEqual((out["status"], out["rules"][0]["state"]), ("success", "in use"))

    def test_an_admin_changes_the_rule(self):
        admin = signed_in_client(60, is_admin=True)
        r = admin.post("/api/admin/rewards/rule", json={"inviter_pct": 5, "friend_pct": 15, "first_months": 3, "later_months": 1}, headers=FETCH)
        self.assertEqual(r.json()["rules"][0]["friend_pct"], 15)
        self.assertEqual(admin.post("/api/admin/rewards/rule", json={"inviter_pct": 90, "friend_pct": 15, "first_months": 3, "later_months": 1},
                                    headers=FETCH).status_code, 400)
        self.assertEqual(admin.post("/api/admin/rewards/rule", json={"inviter_pct": 5, "friend_pct": 15, "first_months": 3, "later_months": 1,
                                                                     "starts": "15/01/2027"}, headers=FETCH).status_code, 400)
        member = signed_in_client(61)
        self.assertEqual(member.post("/api/admin/rewards/rule", json={"inviter_pct": 5, "friend_pct": 5, "first_months": 3, "later_months": 1},
                                     headers=FETCH).status_code, 403)

    def test_using_points_waits_for_the_stripe_part(self):
        sneha = self.friend()
        self.buy(sneha, 4999, when=datetime.now(timezone.utc).strftime("%Y-%m-%d"), plan="Premier")
        client = signed_in_client(sneha, create=False)
        r = client.post("/api/rewards/checkout", json={"plan": 2, "points": "5"}, headers=FETCH)
        self.assertEqual(r.status_code, 503)
        self.assertIn("kept for you", r.json()["message"])
        self.assertEqual(client.post("/api/rewards/checkout", json={"plan": 99, "points": "5"}, headers=FETCH).status_code, 400)
        self.assertEqual(client.post("/api/rewards/checkout", json={"plan": 2, "points": "50"}, headers=FETCH).status_code, 400)
        nobody = signed_in_client(70)
        self.assertEqual(nobody.post("/api/rewards/checkout", json={"plan": 2, "points": "1"}, headers=FETCH).status_code, 400)
        with mock.patch.object(billing, "start_points_checkout", return_value="https://checkout.stripe.com/x") as go:
            self.assertEqual(client.post("/api/rewards/checkout", json={"plan": 2, "points": "all"}, headers=FETCH).json()["url"], "https://checkout.stripe.com/x")
        self.assertEqual(go.call_args[0][:3], (sneha, 2, 500))

    def test_the_accounts_list_says_who_invited_each_account(self):
        sneha = self.friend(status="pending")
        users = signed_in_client(60, is_admin=True).get("/api/admin/users").json()["users"]
        self.assertEqual({u["id"]: u["invited_by"] for u in users}[sneha], "aarya@example.com")

    def test_a_first_paid_bill_from_stripe_gives_the_points(self):
        sneha = self.friend()
        auth.store.save_subscription(sneha, {"stripe_customer_id": "cus_1", "granted": 1, "tier": 3}, 1)
        with mock.patch.object(billing, "sync_customer", return_value="ok"):
            billing.process_event({"type": "invoice.paid", "data": {"object": {"customer": "cus_1", **bill(1, 1999)}}})
            billing.process_event({"type": "invoice.paid", "data": {"object": {"customer": "cus_1", **bill(2, 1999, "subscription_cycle")}}})
        p = rewards.purchase_of(sneha)
        self.assertEqual((p["plan_name"], p["friend_points"], p["inviter_points"]), ("Pro", 200, 200))
        self.assertEqual(len(rewards.purchases()), 1)


if __name__ == "__main__":
    unittest.main()
