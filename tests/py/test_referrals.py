"""Invite friends (referrals.py): every member's own /join link, a sign-up through it, the new member's $10 reward (used when they buy
at least 3 months of any plan in one go: $10 off), the inviter's $10 when that purchase is paid (for up to 10 friends, used the same
way), and what Settings and the Admin Center show. No database: accounts live in the in-memory store, referrals in
referrals.MemoryStore."""
import unittest
from unittest import mock

from fastapi.testclient import TestClient

import _path  # noqa: F401
from _accounts import AccountsTestCase, SIGNUP_ANSWERS, add_user, signed_in_client
import api
import auth
import billing
import referrals

GOOD = "correct-horse-9"
FETCH = {"X-Requested-With": "fetch"}
DAY = 86400


def bill(n, days=91, paid=1997):
    """A paid Stripe bill whose line covers `days` days (91: a 3-month purchase; 30: a monthly bill)."""
    return {"id": f"in_{n}", "amount_paid": paid, "lines": {"data": [{"period": {"start": 1_800_000_000, "end": 1_800_000_000 + days * DAY}}]}}


class Base(AccountsTestCase, unittest.TestCase):
    def setUp(self):
        super().setUp()
        mock.patch.object(referrals, "store", referrals.MemoryStore()).start()
        self.aarya = add_user("aarya@example.com")
        auth.store.set_name(self.aarya, "Aarya Patil")
        self.code = referrals.code_for(self.aarya)

    def friend(self, email="sneha@example.com", name="Sneha Kapoor", status="approved"):
        uid = add_user(email, status)
        auth.store.set_name(uid, name)
        self.assertTrue(referrals.joined({"id": uid, "email": email}, self.code))
        return uid

    def buy(self, uid, n=None, **kw):
        """`uid` pays for 3 months (or whatever `kw` says)."""
        return referrals.bill_paid(uid, bill(n or f"{uid}_{len(referrals.store.payments)}", **kw))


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

    def test_the_message_carries_the_link_and_the_reward(self):
        mine = referrals.mine(self.aarya, "https://aymetrix.com/")
        self.assertEqual(mine["link"], f"https://aymetrix.com/join/{self.code}")
        self.assertIn(mine["link"], mine["message"])
        self.assertIn("$10", mine["message"])


class Joining(Base):
    def test_a_new_account_through_the_link_has_a_ready_reward(self):
        sneha = self.friend()
        row = referrals.store.of_friend(sneha)
        self.assertEqual((row["referrer_id"], row["friend_reward"], row["referrer_reward"]), (self.aarya, "ready", "waiting"))
        self.assertEqual(referrals.ready_rewards(sneha), 1)
        self.assertEqual(referrals.ready_rewards(self.aarya), 0)                   # the inviter waits for the purchase

    def test_nobody_counts_twice_or_invites_themselves(self):
        sneha = self.friend()
        self.assertFalse(referrals.joined({"id": sneha, "email": "sneha@example.com"}, self.code))             # same account
        again = add_user("other@example.com")
        self.assertFalse(referrals.joined({"id": again, "email": "SNEHA@example.com"}, self.code))             # same address, new account
        self.assertFalse(referrals.joined({"id": self.aarya, "email": "aarya@example.com"}, self.code))        # own link
        self.assertFalse(referrals.joined({"id": again, "email": "x@example.com"}, "ZZZZZZ"))                  # no such code


class Rewards(Base):
    def test_a_reward_buys_three_months_of_any_plan_for_ten_dollars_less(self):
        basic = next(o for o in referrals.offers() if o["name"] == "Basic")
        self.assertEqual((basic["full"], basic["with_reward"]), (29.97, 19.97))
        self.assertTrue(all(round(o["full"] - o["with_reward"], 2) == 10 for o in referrals.offers()))

    def test_buying_three_months_uses_the_reward_and_readies_the_inviters(self):
        sneha = self.friend()
        who, row = self.buy(sneha)
        self.assertEqual((who, row["friend_reward"], row["referrer_reward"]), ("friend", "used", "ready"))
        self.assertEqual((referrals.ready_rewards(sneha), referrals.ready_rewards(self.aarya)), (0, 1))

    def test_monthly_bills_and_free_bills_use_nothing(self):
        sneha = self.friend()
        for n in range(4):
            self.assertIsNone(self.buy(sneha, days=30))                            # monthly bills, however many
        self.assertIsNone(self.buy(sneha, paid=0))                                 # nothing paid
        self.assertIsNone(referrals.bill_paid(sneha, {"id": "in_x", "amount_paid": 999}))   # no lines to tell the period
        self.assertEqual(referrals.store.of_friend(sneha)["friend_reward"], "ready")

    def test_the_same_bill_told_twice_counts_once(self):
        sneha = self.friend()
        self.friend("tom@example.com", "Tom")
        self.buy(sneha)                                                            # Aarya now has a ready reward
        self.assertIsNotNone(self.buy(self.aarya, n="same"))
        self.assertIsNone(self.buy(self.aarya, n="same"))

    def test_the_inviter_uses_their_reward_the_same_way_one_per_purchase(self):
        a, b = self.friend(), self.friend("rahul@example.com", "Rahul Mehta")
        self.buy(a); self.buy(b)
        self.assertEqual(referrals.ready_rewards(self.aarya), 2)
        self.assertIsNone(self.buy(self.aarya, days=30))                           # a monthly bill doesn't use one
        self.assertEqual(self.buy(self.aarya)[0], "referrer")
        self.assertEqual(referrals.ready_rewards(self.aarya), 1)
        self.buy(self.aarya)
        self.assertEqual(referrals.ready_rewards(self.aarya), 0)
        self.assertIsNone(self.buy(self.aarya))                                    # none left

    def test_bills_of_people_without_a_reward_change_nothing(self):
        loner = add_user("loner@example.com")
        self.assertIsNone(self.buy(loner))

    def test_the_inviter_is_rewarded_for_ten_friends_and_the_rest_still_show(self):
        friends = [self.friend(f"f{i}@example.com", f"Friend {i}") for i in range(12)]
        results = [self.buy(f)[1] for f in friends]
        self.assertEqual([r["referrer_reward"] for r in results], ["ready"] * 10 + ["over_limit"] * 2)
        self.assertTrue(all(r["friend_reward"] == "used" for r in results))       # every friend still used theirs
        mine = referrals.mine(self.aarya, "https://x")
        self.assertEqual((mine["signed_up"], mine["rewarded"], mine["ready"], mine["ready_dollars"]), (12, 10, 10, 100))

    def test_a_closed_account_earns_its_inviter_nothing(self):
        sneha = self.friend()
        auth.store.users[self.aarya]["status"] = "deleted"
        _, row = self.buy(sneha)
        self.assertEqual((row["friend_reward"], row["referrer_reward"]), ("used", "cancelled"))

    def test_an_admin_marks_a_reward_used_only_when_it_is_ready(self):
        sneha = self.friend()
        rid = referrals.store.of_friend(sneha)["id"]
        self.assertFalse(referrals.mark_used(rid, "referrer", self.aarya))         # the inviter's is still waiting
        self.assertTrue(referrals.mark_used(rid, "friend", self.aarya))
        self.assertFalse(referrals.mark_used(rid, "friend", self.aarya))           # already used
        self.assertEqual(referrals.store.get(rid)["referrer_reward"], "ready")     # as a purchase would
        self.assertTrue(referrals.mark_used(rid, "referrer", self.aarya))
        with self.assertRaises(ValueError):
            referrals.mark_used(rid, "someone", self.aarya)

    def test_an_account_waiting_for_approval_cant_be_marked_as_having_bought(self):
        priya = self.friend("p@example.com", "Priya", status="pending")
        rid = referrals.store.of_friend(priya)["id"]
        self.assertFalse(referrals.mark_used(rid, "friend", self.aarya))
        row = referrals.store.get(rid)
        self.assertEqual((row["friend_reward"], row["referrer_reward"]), ("ready", "waiting"))     # Aarya earns nothing from it
        auth.store.users[priya]["status"] = "approved"
        self.assertTrue(referrals.mark_used(rid, "friend", self.aarya))


class WhatPagesShow(Base):
    def test_settings_shows_friends_by_short_name_never_email(self):
        sneha = self.friend()
        self.friend("p@example.com", "Priya", status="pending")
        self.friend("r@example.com", "Rahul Mehta")
        self.buy(sneha)
        rows = {f["name"]: f for f in referrals.mine(self.aarya, "https://x")["friends"]}
        self.assertEqual(rows["Sneha K."]["stage"], "Bought 3 months · your reward is ready")
        self.assertEqual(rows["Priya"]["stage"], "Waiting for approval")
        self.assertEqual(rows["Rahul M."]["stage"], "Joined · not bought 3 months yet")
        self.assertNotIn("@", str(rows))

    def test_the_new_member_sees_their_reward_and_the_plans_it_buys(self):
        sneha = self.friend()
        mine = referrals.mine(sneha, "https://x")
        self.assertEqual((mine["my_reward"], mine["ready"]), ({"from": "Aarya", "status": "ready"}, 1))
        self.assertEqual(mine["offers"][0]["with_reward"], 19.97)
        self.assertFalse(mine["can_buy"])                                          # the Stripe purchase isn't set up yet
        self.buy(sneha)
        mine = referrals.mine(sneha, "https://x")
        self.assertEqual((mine["my_reward"]["status"], mine["ready"], mine["offers"]), ("used", 0, []))

    def test_the_admin_list_counts_purchases_and_ready_rewards(self):
        sneha = self.friend()
        self.friend("r@example.com", "Rahul")
        self.buy(sneha)
        out = referrals.admin_list()
        self.assertEqual((out["bought"], out["ready"]), (1, 2))                    # Aarya's reward, and Rahul's own
        row = next(r for r in out["referrals"] if r["friend"]["email"] == "sneha@example.com")
        self.assertEqual(row["referrer"]["email"], "aarya@example.com")


class TheSite(Base):
    def test_the_link_opens_the_sign_up_page_with_the_inviter_named(self):
        client = TestClient(api.app)
        r = client.get(f"/join/{self.code.lower()}", follow_redirects=False)
        self.assertEqual((r.status_code, r.headers["location"]), (302, f"/register?ref={self.code}"))
        self.assertEqual(r.cookies.get(api.REF_COOKIE), self.code)
        page = client.get("/register").text                                          # the cookie alone is enough
        self.assertIn("<b>Aarya</b> invited you. You get a <b>$10 reward</b>. Unlock it when you buy at least 3 months of any plan.", page)
        self.assertNotIn("next bill", page)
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

    def test_every_plan_can_open_its_invite_link_and_only_admins_the_list(self):
        free = signed_in_client(50, tier=1)
        d = free.get("/api/referrals").json()
        self.assertEqual(d["status"], "success")
        self.assertTrue(d["link"].endswith("/join/" + d["code"]))
        self.assertEqual(free.get("/api/admin/referrals").status_code, 403)
        admin = signed_in_client(60, is_admin=True)
        self.assertEqual(admin.get("/api/admin/referrals").json()["status"], "success")

    def test_an_admin_marks_a_reward_used(self):
        sneha = self.friend()
        rid = referrals.store.of_friend(sneha)["id"]
        admin = signed_in_client(60, is_admin=True)
        self.assertEqual(admin.post(f"/api/admin/referrals/{rid}/used", json={"who": "referrer"}, headers=FETCH).status_code, 409)
        d = admin.post(f"/api/admin/referrals/{rid}/used", json={"who": "friend"}, headers=FETCH).json()
        self.assertEqual((d["status"], d["referrals"][0]["friend_reward"], d["ready"]), ("success", "used", 1))
        self.assertEqual(admin.post(f"/api/admin/referrals/{rid}/used", json={"who": "x"}, headers=FETCH).status_code, 400)

    def test_using_a_reward_waits_for_the_stripe_purchase_to_be_set_up(self):
        sneha = self.friend()
        client = signed_in_client(sneha, create=False)
        r = client.post("/api/referrals/use", json={"plan": 2}, headers=FETCH)
        self.assertEqual(r.status_code, 503)
        self.assertIn("kept for you", r.json()["message"])
        self.assertEqual(client.post("/api/referrals/use", json={"plan": 99}, headers=FETCH).status_code, 400)
        nobody = signed_in_client(70)
        self.assertEqual(nobody.post("/api/referrals/use", json={"plan": 2}, headers=FETCH).status_code, 409)
        with mock.patch.object(billing, "start_reward_checkout", return_value="https://checkout.stripe.com/x"):
            self.assertEqual(client.post("/api/referrals/use", json={"plan": 2}, headers=FETCH).json()["url"], "https://checkout.stripe.com/x")

    def test_the_accounts_list_says_who_invited_each_account(self):
        sneha = self.friend(status="pending")
        users = signed_in_client(60, is_admin=True).get("/api/admin/users").json()["users"]
        self.assertEqual({u["id"]: u["invited_by"] for u in users}[sneha], "aarya@example.com")

    def test_a_paid_bill_from_stripe_reaches_the_count(self):
        sneha = self.friend()
        auth.store.save_subscription(sneha, {"stripe_customer_id": "cus_1", "granted": 0}, 1)
        with mock.patch.object(billing, "sync_customer", return_value="ok"):
            billing.process_event({"type": "invoice.paid", "data": {"object": {"customer": "cus_1", **bill(1, days=30)}}})
            self.assertEqual(referrals.store.of_friend(sneha)["friend_reward"], "ready")       # a monthly bill
            billing.process_event({"type": "invoice.paid", "data": {"object": {"customer": "cus_1", **bill(2)}}})
        self.assertEqual(referrals.store.of_friend(sneha)["friend_reward"], "used")


if __name__ == "__main__":
    unittest.main()
